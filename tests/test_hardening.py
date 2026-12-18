"""Synthetic phase 9 security, lifecycle and operational checks."""
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import time
from unittest.mock import Mock

import numpy as np
import pytest
from cryptography.fernet import Fernet

from attendance_agent.access import cipher
from attendance_agent.legacy import legacy
from attendance_agent.registry import StudentRegistry, run_camera_attendance
from attendance_agent.storage import backup, read_archive, restore, retire_backup, recover
from attendance_agent.pipeline import SessionPipeline
from attendance_agent.classroom import Classroom
from attendance_agent.config import Config


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setattr("attendance_agent.registry._prepare_face",
                        lambda *args: np.zeros((160,160),np.uint8))
    reg = StudentRegistry(tmp_path / "data" / "registry.db", Config(window_seconds=1, min_track_hits=1))
    reg.create_first_instructor_account("Test Owner", "owner", "fixture-only-pass")
    assert reg.login("instructor", "owner", "fixture-only-pass")
    reg.register_student("Fixture", "Lab", "U1", b"synthetic", consent=True)
    reg.create_student_account("U1", "synthetic-password")
    return reg


@pytest.mark.parametrize("policy", ["erase", "retain"])
def test_deletion_policy(owner, policy):
    now = datetime.now()
    owner.save_attendance_session(now, now, 1, {}, {}, {})
    owner.correct(1, 1, "present", "Manual roll")
    student = StudentRegistry(owner.database_path)
    assert student.login("student", "U1", "synthetic-password")
    with pytest.raises(PermissionError):
        student.request_deletion(2)
    student.request_deletion(1)
    student.request_deletion(1)
    assert owner.pending_requests() == [1]
    with pytest.raises(PermissionError):
        student.complete_deletion(1, policy, "P1", "ERASE 1")
    with pytest.raises(ValueError):
        owner.complete_deletion(1, policy, "P1", "ERASE 2")
    with pytest.raises(ValueError):
        owner.renew_face(1, b"test", consent=True)
    owner.complete_deletion(1, policy, "P1", "ERASE 1")
    assert not student.identity and not owner.list_students()
    assert not owner.authenticate_student("U1", "synthetic-password")
    assert len(owner.recent_attendance()) == int(policy=="retain")
    with owner._connection() as db:
        assert db.execute("SELECT name,photo,face_template FROM students").fetchone()[:] == ("Removed",b"",b"")
        assert db.execute("SELECT reviewer,policy,disposition FROM privacy_requests").fetchone()[:] == (1,"P1",policy)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    with pytest.raises(ValueError):
        owner.complete_deletion(1, policy, "P1", "ERASE 1")


def test_legacy_inventory_and_rollback(owner, monkeypatch):
    owner.register_student("Legacy", "Lab", "U2", None)
    with owner._connection() as db:
        db.execute("UPDATE students SET photo=X'01',face_template=X'02' WHERE id=2")
        db.execute("CREATE TRIGGER abort_legacy BEFORE UPDATE ON students BEGIN SELECT RAISE(ABORT,'fixture'); END")
    path = owner.database_path
    assert legacy(path) == dict(photos=1, quarantined_templates=1, applied=False)
    with pytest.raises(ValueError):
        legacy(path, confirmation="wrong")
    with pytest.raises(sqlite3.IntegrityError):
        legacy(path, confirmation="REMOVE LEGACY")
    assert legacy(path)["photos"] == 1
    with owner._connection() as db:
        db.execute("DROP TRIGGER abort_legacy")
    with monkeypatch.context() as m:
        m.setenv("ATTENDANCE_TEMPLATE_KEY", Fernet.generate_key().decode())
        with pytest.raises(ValueError):
            legacy(path, confirmation="REMOVE LEGACY")
    assert legacy(path, confirmation="REMOVE LEGACY")["photos"] == 1
    assert not legacy(path)["quarantined_templates"]
    assert not owner.train_recognizer().empty()


def test_restore_hold_and_retention(owner, tmp_path, monkeypatch):
    p = SessionPipeline()
    result = p.analyse([], .2, 1)
    folder = p.save(result, owner.database_path.parent / "session_example")
    archive = tmp_path / "private.enc"
    backup(owner.database_path, archive)
    assert read_archive(archive)[0]["version"] == 2
    owner.withdraw(1)
    dest = tmp_path / "recovered" / "db"
    restore(archive, dest)
    assert (dest.parent / folder.name / "manifest.json").exists()
    reg = StudentRegistry(dest)
    assert not reg.login("student", "U1", "synthetic-password")
    assert reg.login("instructor", "owner", "fixture-only-pass")
    with pytest.raises(ValueError):
        reg.train_recognizer()
    corrupt = tmp_path / "bad"
    corrupt.write_bytes(archive.read_bytes()[:-5])
    with pytest.raises(ValueError):
        restore(corrupt, tmp_path / "bad.db")
    monkeypatch.setenv("ATTENDANCE_BACKUP_DAYS", "1")
    with pytest.raises(ValueError):
        retire_backup(archive, "DELETE private.enc")
    when = time.time()+90000
    monkeypatch.setattr("attendance_agent.storage.time.time", lambda: when)
    assert "Eligible" in retire_backup(archive)
    with pytest.raises(ValueError):
        retire_backup(archive, "DELETE wrong")
    retire_backup(archive, "DELETE private.enc")
    assert not archive.exists()


def test_corrupt_report_recovery(owner, tmp_path):
    c = Classroom(owner, tmp_path)
    c.begin()
    now = datetime.now()
    c.finish(now, now, 1, {}, {}, {}, set())
    folder = tmp_path / ("session_" + c.id)
    file = folder / "summary.json"
    expected = file.read_bytes()
    file.write_bytes(b"damaged")
    recover(owner, tmp_path)
    assert file.read_bytes() == expected
    assert len(list(tmp_path.glob(".damaged-*"))) == 1
    assert not (folder.stat().st_mode & 0o077) and not (file.stat().st_mode & 0o077)
    owner.logout()
    with pytest.raises(PermissionError):
        recover(owner, tmp_path)


def test_expiry_and_key(owner, monkeypatch):
    monkeypatch.setattr("attendance_agent.access.time", Mock(monotonic=lambda: 1e20))
    with pytest.raises(PermissionError):
        owner.list_students()
    monkeypatch.setenv("ATTENDANCE_TEMPLATE_KEY", "wrong")
    with pytest.raises(ValueError):
        cipher()


def test_diagnostics(tmp_path):
    from launch import interpreter
    from attendance_agent.doctor import check, main
    assert interpreter(tmp_path, True).parts[-2:] == ("Scripts","python.exe")
    assert interpreter(tmp_path, False).parts[-2:] == ("bin","python")
    with pytest.raises(SystemExit):
        check(["opencv-python","opencv-contrib-python-headless"], (3,12))
    with pytest.raises(SystemExit):
        check(["opencv-contrib-python-headless"], (3,13))
    main()


def test_conflict_interrupt_and_delay(owner, monkeypatch):
    clock = [100.]
    monkeypatch.setattr("attendance_agent.registry.time", Mock(monotonic=lambda: clock[0]))
    cam = Mock()
    def read():
        clock[0] += 1.5 if clock[0] == 101 else .25
        return True, None
    cam.read.side_effect = read
    monkeypatch.setattr("cv2.VideoCapture", lambda _: cam)
    monkeypatch.setattr(owner, "train_recognizer", Mock())
    a, b = (1,(0,0,40,40)), (1,(150,50,40,40))
    monkeypatch.setattr(owner, "recognize", Mock(side_effect=[[a],[a,b],[b],[],[a],[b],[b]]))
    confirmed = {1}
    def interrupt(ids, issue):
        confirmed.difference_update(ids)
    rows = run_camera_attendance(owner, duration_seconds=3.1, required_presence_seconds=.2,
        review_callback=interrupt, identity_resolver=lambda ids: confirmed & ids,
        verified_ids_callback=lambda:confirmed)
    assert rows[0]["verification_status"] == "unverified"
    assert {r["issue"] for r in owner.review_events(1)} >= {"ambiguous candidate","track interrupted","delayed frame"}
    cam.release.assert_called_once()


def test_audio_gap_offset_and_partial(owner, tmp_path):
    c = Classroom(owner,tmp_path,True,detector=Mock(detect=lambda _: []))
    c.mic.start = Mock(return_value=True)
    c.begin()
    c._audio(np.zeros(16000),c.start+1,False)
    c.observe(1,None)
    c._audio(np.zeros(200),c.start+.9,False)
    c._audio(np.zeros(100),c.start+1.1,True)
    c._audio(np.zeros(8000),c.start+2,False)
    c.observe(2.2,None)
    c.close()
    now = datetime.now()
    c.finish(now,now+timedelta(seconds=2.25),1,{}, {}, {},set())
    timing = c.result.summary["timing"]
    assert timing["missing_audio_blocks"] == timing["discontinuities"] == timing["late_blocks"] == 1
    assert timing["video_gaps"] == 1 and timing["missing_audio_windows"] == 2
    assert c.result.class_timeline.iloc[-1].partial_window
    with pytest.raises(RuntimeError):
        c.begin()
    with pytest.raises(ValueError):
        c.observe(14401,None)


def test_audio_timestamp_source():
    from attendance_agent.audio import LiveAudioRecorder
    from types import SimpleNamespace
    mic = LiveAudioRecorder()
    mic.sink = Mock()
    times = SimpleNamespace(inputBufferAdcTime=100, currentTime=100.25)
    mic._cb(np.zeros((1600,1)),1600,times,None)
    assert not mic.sink.call_args.args[2]
    times.currentTime = 103
    mic._cb(np.zeros((1600,1)),1600,times,None)
    assert mic.sink.call_args.args[2] and mic.timing_errors == 1


def test_long_audio_chunks():
    from attendance_agent.audio import AudioAnalyzer
    analyzer = AudioAnalyzer(Config())
    assert len(analyzer.analyze(np.zeros(61*16000),61)) == 7
    with pytest.raises(ValueError):
        analyzer.analyze(np.zeros(16000),14401)


@pytest.mark.parametrize("seconds", [2700,14400])
def test_accelerated_session(seconds, tmp_path):
    from scripts.stress_classroom import run
    stats = run(seconds,tmp_path)
    assert stats["missing_audio_blocks"] and stats["video_gaps"]
    assert stats["windows"] == seconds//10


def test_deny_python_network(tmp_path, monkeypatch):
    import socket
    from attendance_agent.demo import build_demo
    calls = []
    def refuse(*args, **kwargs):
        calls.append(True)
        raise OSError("Network disabled")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    cfg = Config()
    pipe = SessionPipeline(cfg)
    pipe.save(pipe.analyse(*build_demo(cfg, duration=60)), tmp_path/"demo")
    assert not calls


def test_restored_dashboard_hold(owner, tmp_path):
    from attendance_agent.storage import restore_pending, approve_restore
    archive = tmp_path / "private.enc"
    backup(owner.database_path, archive)
    assert not restore_pending(owner)
    dest = tmp_path / "new/db"
    restore(archive, dest)
    r = StudentRegistry(dest)
    assert restore_pending(r)
    with pytest.raises(ValueError):
        approve_restore(r, "no")
    approve_restore(r, "RECONCILED")
    assert not restore_pending(r)


def test_file_report_corruption(tmp_path):
    from dashboard.workflows import load_saved
    pipe = SessionPipeline()
    folder = pipe.save(pipe.analyse([], .2, 1), tmp_path/"session_new")
    load_saved(folder)
    (folder/"suggestions.json").write_text("[{}]")
    with pytest.raises(ValueError):
        load_saved(folder)


def test_pending_label():
    import pandas as pd
    from dashboard.workflows import review_labels
    rows = pd.DataFrame({"verification_status":["verified","unverified"], "status":["absent","absent"]})
    assert list(review_labels(rows).status) == ["absent","Pending review"]


def test_legacy_cli_and_retirement(owner, tmp_path, monkeypatch):
    from attendance_agent import admin
    monkeypatch.setenv("ATTENDANCE_DATA_DIR", str(tmp_path))
    registry = StudentRegistry(tmp_path/"student_registry.sqlite3")
    monkeypatch.setattr("sys.argv", ["admin","legacy"])
    admin.main()
    monkeypatch.setattr("sys.argv", ["admin","legacy","--apply"])
    monkeypatch.setattr("builtins.input", lambda _: "REMOVE LEGACY")
    admin.main()
    archive = tmp_path/"file.enc"
    backup(registry.database_path, archive)
    monkeypatch.setattr("sys.argv", ["admin","retire",str(archive)])
    with pytest.raises(ValueError):
        admin.main()
    monkeypatch.setattr("sys.argv", ["admin","release-restore"])
    with pytest.raises(ValueError):
        admin.main()


def test_doctor_optional_dependencies(monkeypatch, capsys):
    import sys
    from attendance_agent import doctor
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)
    doctor.main()
    output = capsys.readouterr().out
    assert "visual-only" in output and "separate WAV" in output


def test_doctor_headless_audio_import(monkeypatch, capsys):
    import builtins
    from attendance_agent import doctor

    class PortAudioError(Exception):
        pass

    original = builtins.__import__

    def headless(name, *args, **kwargs):
        if name == "sounddevice":
            raise PortAudioError("PulseAudio unavailable")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", headless)
    doctor.main()
    output = capsys.readouterr().out
    assert "visual-only" in output and "FFmpeg:" in output
