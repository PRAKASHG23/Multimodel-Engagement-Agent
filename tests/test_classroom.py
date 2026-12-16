from unittest.mock import Mock
import numpy as np
import pytest

from attendance_agent.classroom import Classroom
from attendance_agent.config import Config
from attendance_agent.registry import StudentRegistry
from attendance_agent.vision.detector import Detection


@pytest.fixture
def reg(tmp_path, monkeypatch):
    r = StudentRegistry(tmp_path / "test.db", Config(window_seconds=1, min_track_hits=1))
    r.create_first_instructor_account("Test Host", "host", "test-password-1")
    assert r.login("instructor", "host", "test-password-1")
    for key in ("A", "B"):
        r.register_student(key, "Lab", key, None)
    monkeypatch.setattr(r, "train_recognizer", lambda: Mock())
    monkeypatch.setattr(r, "recognize", lambda *a: [(1, None), (2, None), (1, None)])
    return r


@pytest.mark.parametrize("mode", ["audio", "disabled", "unavailable", "empty", "disconnect", "stop"])
def test_classroom(reg, tmp_path, monkeypatch, mode):
    import threading
    stop = threading.Event()
    detector = Mock()
    detector.detect.return_value = [] if mode == "empty" else [Detection((5,5,40,40), "frontal")]
    c = Classroom(reg, tmp_path, mode in ("audio", "unavailable"), detector=detector)
    cam = Mock()
    factory = Mock(return_value=cam)
    monkeypatch.setattr("cv2.VideoCapture", factory)
    clock = [100.]
    monkeypatch.setattr("attendance_agent.registry.time", Mock(monotonic=lambda: clock[0]))
    monkeypatch.setattr("attendance_agent.classroom.time", Mock(monotonic=lambda: clock[0]))
    if c.mic:
        c.mic.start = Mock(return_value=mode == "audio")
        c.mic.stop = Mock()

    def read():
        clock[0] += .25
        if mode == "audio":
            c.mic.sink(np.zeros(4000), clock[0], False)
        if mode == "stop" and clock[0] >= 101:
            stop.set()
        return mode != "disconnect", np.zeros((80,80,3), np.uint8)

    cam.read.side_effect = read
    if mode == "disconnect":
        with pytest.raises(RuntimeError):
            c.run(duration_seconds=2, required_presence_seconds=.5)
        assert not reg.recent_attendance()
    else:
        rows = c.run(duration_seconds=2, required_presence_seconds=.5, stop_event=stop,
                     verified_ids_callback=lambda: {1})
        import json
        folder = tmp_path / ("session_" + c.id)
        assert json.loads((folder / "manifest.json").read_text())["session_id"] == c.id
        assert len(reg.recent_attendance(session_key=c.id)) == 2
        assert [r["status"] for r in rows] == ["present","absent"]
        assert rows[0]["presence_seconds"] <= (1 if mode == "stop" else 2)
        assert c.result.summary["audio_available"] == (mode == "audio")
        assert bool(c.result.attendance) == (mode != "empty")
        if mode == "audio":
            assert list(c.result.audio_windows.t_start) == [0,1]
            assert len(c.result.suggestions)
        if c.mic:
            c.mic.stop.assert_called_once()
    factory.assert_called_once_with(0)
    cam.release.assert_called_once()



def test_recovery_rollback_and_backup(reg, tmp_path):
    import sqlite3
    from datetime import datetime
    from attendance_agent.storage import recover, backup, restore
    from attendance_agent.pipeline import SessionPipeline
    pipe = SessionPipeline()
    result = pipe.analyse([], .2, 1)
    files = pipe.bundle(result)
    key = result.summary["session_id"]
    now = datetime.now()
    args = (now, now, 1, {}, {}, {})
    with pytest.raises(ValueError):
        reg.save_attendance_session(*args, session_key="bad", files=files)
    assert not reg.recent_attendance()
    for _ in range(2):
        reg.save_attendance_session(*args, session_key=key, files=files)
    assert len(reg.recent_attendance()) == 2
    reg.correct(1, 1, "present", "manual check")
    with reg._connection() as db:
        assert db.execute("SELECT count(*) FROM corrections").fetchone()[0] == 1
    archive = tmp_path / "encrypted"
    backup(reg.database_path, archive)
    destination = tmp_path / "restored"
    restore(archive, destination)
    with pytest.raises(FileExistsError):
        restore(archive, destination)
    reopened = StudentRegistry(destination)
    assert reopened.login("instructor", "host", "test-password-1")
    assert reopened.recent_attendance()[0]["status"] == "present"
    recover(reopened, tmp_path)
    assert (tmp_path / ("session_" + key) / "summary.json").exists()


def test_legacy_migration(tmp_path):
    import sqlite3
    db = tmp_path / "legacy"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE attendance_sessions(id INTEGER PRIMARY KEY, started_at TEXT, ended_at TEXT, required_presence_seconds REAL)")
        con.execute("INSERT INTO attendance_sessions VALUES(9,'start','end',30)")
    for _ in range(2):
        reg = StudentRegistry(db)
        with reg._connection() as con:
            assert con.execute("SELECT id, length(session_key) FROM attendance_sessions").fetchone()[:] == (9,32)


def test_storage_collisions(tmp_path):
    from attendance_agent.storage import publish
    target = tmp_path / "session"
    for _ in range(2):
        assert publish({"summary.json": "{}"}, target) == target
    with pytest.raises(FileExistsError):
        publish({"summary.json": "different"}, target)
    with pytest.raises(ValueError):
        publish({"../bad": "data"}, tmp_path / "invalid")


def test_camera_errors(reg, monkeypatch):
    from attendance_agent.registry import run_camera_attendance
    cam = Mock()
    monkeypatch.setattr("cv2.VideoCapture", lambda _: cam)
    cam.isOpened.return_value = False
    with pytest.raises(RuntimeError):
        run_camera_attendance(reg)
    cam.release.assert_called_once()
    for setting in [dict(confidence_threshold=101), dict(duration_seconds=0),
                    dict(required_presence_seconds=-1)]:
        with pytest.raises(ValueError):
            run_camera_attendance(reg, **setting)


def test_concurrent_replay(reg):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime
    now = datetime.now()
    def save(_):
        return reg.save_attendance_session(now, now, 1, {}, {}, {}, session_key="same")
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(save, range(2))
    assert first == second
    assert len(reg.recent_attendance()) == 2


def test_database_failure_during_finish(reg, tmp_path):
    import sqlite3
    from datetime import datetime
    with reg._connection() as db:
        db.execute("CREATE TRIGGER fail BEFORE INSERT ON reports BEGIN SELECT RAISE(ABORT,'simulated'); END")
    c = Classroom(reg, tmp_path)
    c.begin()
    now = datetime.now()
    with pytest.raises(sqlite3.IntegrityError):
        c.finish(now, now, 1, {}, {}, {}, set())
    assert not reg.recent_attendance() and not list(tmp_path.glob("session_*"))


def test_recover_publication_failure(reg, tmp_path, monkeypatch):
    from datetime import datetime
    from attendance_agent.storage import recover
    monkeypatch.setattr("attendance_agent.classroom.publish", Mock(side_effect=OSError()))
    update = Mock()
    c = Classroom(reg, tmp_path, update=update)
    c.begin()
    now = datetime.now()
    c.finish(now, now, 1, {}, {}, {}, set())
    update.assert_any_call(publication_pending=True)
    recover(reg, tmp_path)
    assert (tmp_path / ("session_" + c.id) / "manifest.json").exists()


def test_window_alignment_and_gap(reg, tmp_path):
    update = Mock()
    detector = Mock()
    detector.detect.return_value = [Detection((10,10,40,40), "frontal")]
    c = Classroom(reg, tmp_path, True, update=update, detector=detector)
    c.mic.start = Mock(return_value=True)
    c.begin()
    c._audio(np.zeros(16000), c.start + 1, False)
    c._audio(np.ones(16000), c.start + 2, True)
    for i in range(11):
        c.observe(i * .2, None)
    assert [m["window"] for m in c.metrics] == [0]
    assert update.call_args.kwargs["audio_activity"] == "no_audio"
    assert len(update.call_args.kwargs["trend"]) == 2
    c.close()
