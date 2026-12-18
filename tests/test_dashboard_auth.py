from pathlib import Path

import numpy as np
import pytest
from streamlit.testing.v1 import AppTest

from attendance_agent import registry as registry_module
from attendance_agent.registry import StudentRegistry

_APP_PATH = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"


def _prepare_app(tmp_path, monkeypatch, *, demo=True):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("ATTENDANCE_DATA_DIR", str(data_dir))
    if demo:
        monkeypatch.setenv("ATTENDANCE_DEMO_MODE", "1")
    else:
        monkeypatch.delenv("ATTENDANCE_DEMO_MODE", raising=False)
    monkeypatch.setattr(
        registry_module, "_prepare_face", lambda photo, cfg: np.full((160, 160), 127, np.uint8)
    )
    reg = StudentRegistry(data_dir / "student_registry.sqlite3")
    if not demo:
        reg.create_first_instructor_account("Test Admin", "admin", "test-only-secret")
        assert reg.login("instructor", "admin", "test-only-secret")
    return reg


def signed_in():
    app = AppTest.from_file(_APP_PATH, default_timeout=15).run()
    assert not app.exception
    return app


def protected_signed_in():
    app = AppTest.from_file(_APP_PATH, default_timeout=15).run()
    app.text_input[0].set_value("admin")
    app.text_input[1].set_value("test-only-secret")
    app.button[0].click().run()
    assert not app.exception
    return app


def test_dashboard_demo_opens_without_authentication(tmp_path, monkeypatch):
    _prepare_app(tmp_path, monkeypatch)
    app = AppTest.from_file(_APP_PATH, default_timeout=15).run()
    assert not app.exception and app.title[0].value == "Attendance & Engagement"
    assert len(app.tabs) == 3
    assert not any("Sign in" in b.label or "Sign out" in b.label for b in app.button)
    assert any("Trusted local demonstration" in x.value for x in app.info)
    assert not app.get("text_input")


def test_protected_mode_still_requires_instructor_sign_in(tmp_path, monkeypatch):
    _prepare_app(tmp_path, monkeypatch, demo=False)
    app = AppTest.from_file(_APP_PATH, default_timeout=15).run()
    assert not app.exception and app.title[0].value == "Sign in"
    app.text_input[0].set_value("admin")
    app.text_input[1].set_value("test-only-secret")
    app.button[0].click().run()
    assert not app.exception and len(app.tabs) == 3
    next(b for b in app.button if b.label == "Sign out").click().run()
    assert app.title[0].value == "Sign in"


def test_dashboard_theme_uses_master_palette():
    config = (Path(__file__).resolve().parents[1] / ".streamlit" / "config.toml").read_text()

    for token in (
        'primaryColor = "#7C3AED"',
        'backgroundColor = "#FAF5FF"',
        'secondaryBackgroundColor = "#ECEEF9"',
        'textColor = "#1E1B4B"',
        'font = "DM Sans"',
    ):
        assert token in config


def test_dashboard_features_for_instructor(tmp_path, monkeypatch):
    _prepare_app(tmp_path, monkeypatch)
    app = signed_in()

    pages = [
        ("chat", "Chat with your agent"),
        ("attendance", "Presence-based attendance"),
        ("registration", "Student registry"),
        ("live_attendance", "Live camera sessions"),
        ("engagement", "Engagement trends"),
        ("instructor_notes", "Instructor notes"),
        ("learner_view", "Individual learner summaries"),
    ]
    for page, heading in pages:
        app.query_params["feature"] = page
        app.run()

        assert not app.exception, [str(item.value) for item in app.exception]
        assert heading in [item.value for item in app.title]
        if page in {"attendance", "engagement", "learner_view"}:
            assert app.tabs
        else:
            assert not app.tabs
        if page == "engagement":
            assert len(app.get("vega_lite_chart")) == 1
        if page == "registration":
            assert app.session_state["student_photo_source"] == "Take a photo"
            assert len(app.get("camera_input")) == 1
            assert any(
                "Select **Take Photo** in the camera control" in item.value
                for item in app.caption
            )


def test_chat_feature_has_multimodal_composer_and_streamed_preview(tmp_path, monkeypatch):
    _prepare_app(tmp_path, monkeypatch)
    app = signed_in()
    app.query_params["feature"] = "chat"
    app.run()

    assert not app.exception, [str(item.value) for item in app.exception]
    assert any(item.placeholder == "Ask about this session…" for item in app.chat_input)
    assert len(app.file_uploader) == 1
    assert len(app.audio_input) == 1

    app.button(key="chat_suggestion_0").click().run()

    assert not app.exception, [str(item.value) for item in app.exception]
    assert any(
        "mean class engagement" in item.value
        for item in app.markdown
        if isinstance(item.value, str)
    )


def test_dashboard_filters_reset_to_sensible_defaults(tmp_path, monkeypatch):
    _prepare_app(tmp_path, monkeypatch)
    app = signed_in()

    app.selectbox(key="attendance_filter").select("Present").run()
    assert app.session_state["attendance_filter"] == "Present"

    app.button(key="reset_dashboard_filters").click().run()

    assert app.session_state["selected_session"] == "(synthetic demo)"
    assert app.session_state["attendance_filter"] == "Everyone"


def test_student_cannot_navigate_to_registry(tmp_path, monkeypatch):
    registry = _prepare_app(tmp_path, monkeypatch, demo=False)
    assert registry.login("instructor", "admin", "test-only-secret")
    student_id = registry.register_student("Student One", "Example College", "ENR-001", b"photo", consent=True)
    registry.create_student_account("ENR-001", "a-strong-test-password")

    app = AppTest.from_file(_APP_PATH, default_timeout=15).run()
    app.radio[0].set_value("Student")
    app.text_input[0].set_value("ENR-001")
    app.text_input[1].set_value("a-strong-test-password")
    app.button[0].click().run()
    app.query_params["feature"] = "registration"
    app.run()
    assert not app.exception and app.title[0].value == "My attendance"
    assert not app.get("camera_input")
    click(app, "Request deletion of my student data")
    assert registry.pending_requests() == [student_id]
    click(app, "Withdraw face consent and erase my photo and template")
    assert "Face data erased" in app.success[0].value


def click(app, label):
    next(b for b in app.button if b.label == label).click().run()
    assert not app.exception, [x.message for x in app.exception]


def test_manual_workflow(tmp_path, monkeypatch):
    reg = _prepare_app(tmp_path, monkeypatch)
    app = signed_in()
    app.button(key="open_feature_registration").click().run()
    app.radio[0].set_value("Manual only").run()
    for widget, value in zip(app.text_input, ["Sample", "Lab", "E1"]):
        widget.set_value(value)
    click(app, "Register student")
    assert len(reg.list_students()) == 1
    app.query_params["feature"] = "attendance"
    app.run()
    click(app, "Create manual register")
    assert reg.recent_attendance()[0]["verification_status"] == "unverified"
    next(w for w in app.text_input if "Reason" in w.label).set_value("Roll call")
    click(app, "Save reviewed decision")
    assert reg.recent_attendance()[0]["status"] == "present"
    assert any("filtered named" in b.label for b in app.get("download_button"))


def test_recorded_empty_reload(tmp_path, monkeypatch):
    from tests.test_pipeline import _make_video
    _prepare_app(tmp_path, monkeypatch)
    app = signed_in()
    app.button(key="open_feature_recorded").click().run()
    click(app, "Analyze recording")
    assert app.error
    video = _make_video(tmp_path / "blank.mp4", secs=2, with_audio=False)
    app.file_uploader[0].set_value(("fixture.avi", video.read_bytes(), "video/avi"))
    app.checkbox[0].check()
    click(app, "Analyze recording")
    assert app.session_state["selected_session"].startswith("session_")
    assert any("Source: recorded" in v.value for v in app.caption)
    app.button(key="open_feature_attendance").click().run()
    assert not app.exception and any("No attendance" in v.value for v in app.info)


@pytest.mark.parametrize("microphone", [False, True])
def test_dashboard_worker_and_refresh(tmp_path, monkeypatch, microphone):
    import time
    import json
    from unittest.mock import Mock
    from attendance_agent.vision import FaceDetector
    from attendance_agent.vision.detector import Detection
    reg = _prepare_app(tmp_path, monkeypatch)
    reg.register_student("Fixture", "Lab", "A1", b"photo", consent=True)
    app = signed_in()
    app.button(key="open_feature_live_attendance").click().run()
    click(app, "Start camera attendance")
    assert app.error
    cam = Mock()
    from attendance_agent.audio import LiveAudioRecorder
    audio = []
    def start(recorder):
        audio.append(recorder)
        return True
    monkeypatch.setattr(LiveAudioRecorder, "start", start)
    def read():
        time.sleep(.03)
        if audio:
            audio[0]._cb(np.zeros((560, 1), np.float32), 560, None, None)
        return True, np.zeros((90,90,3), np.uint8)
    cam.read.side_effect = read
    monkeypatch.setattr("cv2.VideoCapture", lambda _: cam)
    monkeypatch.setattr(StudentRegistry, "recognize", lambda *a: [(1, None)])
    monkeypatch.setattr(FaceDetector, "detect", lambda *a: [Detection((5,5,40,40),"frontal")])
    app.checkbox[0].check()
    if microphone:
        app.checkbox[1].check()
    app.number_input[1].set_value(1)
    click(app, "Start camera attendance")
    state = app.session_state["live_attendance_state"]
    try:
        worker = state["worker"]
        for _ in range(3):
            app.run()
            assert app.session_state["live_attendance_state"]["worker"] is worker
        for _ in range(50):
            if state["candidate_ids"]:
                break
            time.sleep(.05)
        app.run()
        app.selectbox(key="identity_correction_1").select(1).run()
        app.button(key="confirm_identity_1").click().run()
        time.sleep(1.6)
        click(app, "Stop Attendance")
    finally:
        state["stop_event"].set()
        state["worker"].join(5)
    app.run()
    assert not app.exception and state["done"] and not state["error"]
    assert state["records"][0]["status"] == "present"
    selected = app.session_state["selected_session"]
    assert selected == "session_" + reg.recent_attendance()[0]["session_key"]
    folder = tmp_path / "data" / selected
    assert json.loads((folder / "summary.json").read_text())["source"] == "live"
    assert any("Source: live" in v.value for v in app.caption)
    assert json.loads((folder / "suggestions.json").read_text())
    assert (folder / "audio_metrics.csv").exists() == microphone
    cam.release.assert_called_once()
    click(app, "Start another attendance session")
    app.query_params["feature"] = "engagement"
    app.run()
    assert not app.exception and app.get("vega_lite_chart")


def test_chat_context_reset(tmp_path, monkeypatch):
    from attendance_agent.pipeline import SessionPipeline
    _prepare_app(tmp_path, monkeypatch)
    p = SessionPipeline()
    p.save(p.analyse([], .2, 4), tmp_path / "data/session_empty")
    app = signed_in()
    app.button(key="open_feature_chat").click().run()
    app.chat_input[0].set_value("attendance").run()
    assert len(app.session_state["chat_messages"]) == 2
    app.selectbox(key="selected_session").select("session_empty").run()
    assert not app.exception and not app.session_state["chat_messages"]


def test_launch_wrapper_and_invalid_upload(tmp_path, monkeypatch):
    _prepare_app(tmp_path, monkeypatch)
    app = AppTest.from_file(_APP_PATH.parents[1] / "streamlit_app.py").run()
    assert app.title[0].value == "Attendance & Engagement"
    app = signed_in()
    app.button(key="open_feature_recorded").click().run()
    app.file_uploader[0].set_value(("bad.mp4", b"bad", "video/mp4"))
    app.checkbox[0].check()
    click(app, "Analyze recording")
    assert app.error


def test_filtered_export_and_student_isolation(tmp_path, monkeypatch):
    from streamlit.delta_generator import DeltaGenerator
    original = DeltaGenerator.download_button
    downloads = {}
    def capture(self, label, *args, **kwargs):
        downloads[label] = args[0] if args else kwargs["data"]
        return original(self, label, *args, **kwargs)
    monkeypatch.setattr(DeltaGenerator, "download_button", capture)
    import streamlit as st
    monkeypatch.setattr(st, "download_button", lambda label, *a, **kw: capture(st._main, label, *a, **kw))
    reg = _prepare_app(tmp_path, monkeypatch, demo=False)
    assert reg.login("instructor", "admin", "test-only-secret")
    reg.register_student("One", "Lab", "U1", None)
    reg.register_student("Two", "Lab", "U2", None)
    app = protected_signed_in()
    assert "Download aggregate classroom report" in downloads
    app.button(key="open_feature_attendance").click().run()
    click(app, "Create manual register")
    app.selectbox(key="attendance_filter").select("Absent").run()
    next(w for w in app.text_input if "Search" in w.label).set_value("U1").run()
    assert not app.exception
    named = downloads["Export filtered named attendance"]
    assert b"U1" in named and b"U2" not in named
    assert len(downloads["Download attendance CSV"].splitlines()) == 2
    reg.create_student_account("U1", "student-secret1")
    assert reg.login("student", "U1", "student-secret1")
    with pytest.raises(PermissionError):
        reg.recent_attendance()


@pytest.mark.parametrize("source", ["Take a photo", "Upload a photo"])
def test_registration_widgets(tmp_path, monkeypatch, source):
    import cv2
    reg = _prepare_app(tmp_path, monkeypatch)
    app = signed_in()
    app.button(key="open_feature_registration").click().run()
    app.radio[0].set_value(source).run()
    click(app, "Register student")
    assert app.error
    for widget, value in zip(app.text_input, ["Test", "Lab", "E2"]):
        widget.set_value(value)
    app.checkbox[0].check()
    jpeg = cv2.imencode(".jpg", np.full((100,100,3), 90, np.uint8))[1].tobytes()
    widget = app.camera_input[0] if source == "Take a photo" else app.file_uploader[0]
    widget.set_value(("sample.jpg", jpeg, "image/jpeg"))
    click(app, "Register student")
    assert len(reg.list_students()) == 1
    app.run()
    next(x for x in app.text_input if "Student password" in x.label).set_value("temporary-test-password")
    click(app, "Create student account")
    assert reg.authenticate_student("E2", "temporary-test-password")
    click(app, "Withdraw consent and erase selected face data")
    with pytest.raises(ValueError):
        reg.train_recognizer()


def test_chat_file_and_audio_preview(tmp_path, monkeypatch):
    import io
    import cv2
    import soundfile
    _prepare_app(tmp_path, monkeypatch)
    app = signed_in()
    app.button(key="open_feature_chat").click().run()
    data = cv2.imencode(".png", np.zeros((64,64,3), np.uint8))[1].tobytes()
    app.file_uploader[0].set_value([("a.txt", b"fixture", "text/plain"), ("a.png", data, "image/png")])
    app.chat_input[0].set_value("Read this").run()
    buf = io.BytesIO()
    soundfile.write(buf, np.zeros(16000), 16000, format="WAV")
    app.audio_input[0].set_value(("sample.wav", buf.getvalue(), "audio/wav")).run()
    app.run()
    assert not app.exception
    assert len(app.session_state["chat_messages"]) == 4
    assert "speech-to-text" in app.session_state["chat_messages"][-1]["text"]


def test_legacy_empty_and_missing_optional_files(tmp_path):
    from dashboard.workflows import load_saved
    (tmp_path / "attendance.csv").write_text("\n")
    (tmp_path / "class_timeline.csv").write_text("unexpected\n1")
    a,t,s,notes,learners,summary = load_saved(tmp_path)
    assert a.empty and t.empty and s.empty and not notes and not learners
    assert "incomplete" in summary["status"]


def test_instructor_deletion_confirmation(tmp_path, monkeypatch):
    reg = _prepare_app(tmp_path, monkeypatch)
    reg.register_student("Fixture", "Lab", "U1", None)
    app = signed_in()
    app.button(key="open_feature_registration").click().run()
    click(app, "Log verified deletion request")
    assert reg.pending_requests() == [1]
    click(app, "Approve irreversible deletion")
    assert reg.pending_requests() == [1] and app.error
    next(w for w in app.text_input if w.label.startswith("Approved policy")).set_value("POL-42")
    next(w for w in app.text_input if w.label.startswith("Type ERASE")).set_value("ERASE 1")
    click(app, "Approve irreversible deletion")
    assert not reg.pending_requests()
    assert not any(b.label == "Log verified deletion request" for b in app.button)


def _deny_network(monkeypatch, calls):
    import socket
    import sys
    original = socket.socket.connect
    fallback = getattr(socket, "_fallback_socketpair", None)

    def deny(*args, **kwargs):
        calls.append(True)
        raise OSError("Offline")

    def guarded_connect(sock, address):
        # Windows asyncio uses CPython's loopback socketpair for wakeups.
        # Do not exempt arbitrary application traffic, even to localhost.
        if (fallback and sys._getframe(1).f_code is fallback.__code__
                and address[0] in ("127.0.0.1", "::1")):
            return original(sock, address)
        deny()

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", deny)


def test_offline_guard_blocks_application_connections(monkeypatch):
    import socket
    calls = []
    _deny_network(monkeypatch, calls)
    left, right = getattr(socket, "_fallback_socketpair", socket.socketpair)()
    with left, right:
        left.sendall(b"x")
        assert right.recv(1) == b"x"
    with socket.socket() as client:
        for host in ("127.0.0.1", "192.0.2.1"):
            with pytest.raises(OSError, match="Offline"):
                client.connect((host, 443))
    with pytest.raises(OSError, match="Offline"):
        socket.getaddrinfo("example.invalid", 443)
    assert len(calls) == 3


def test_offline_student_summary_and_signout(tmp_path, monkeypatch, caplog, capsys):
    import os
    from datetime import datetime

    calls = []
    _deny_network(monkeypatch, calls)
    reg = _prepare_app(tmp_path, monkeypatch, demo=False)
    assert reg.login("instructor", "admin", "test-only-secret")
    first = reg.register_student("Fixture A", "Lab", "A100", None)
    other = reg.register_student("Fixture B", "Lab", "B200", None)
    secret = "synthetic-secret-102"
    reg.create_student_account("A100", secret)
    now = datetime.now()
    reg.save_attendance_session(now, now, 1, {other: 3}, {other: 0}, {other: 3}, {other})
    reg.logout()
    app = AppTest.from_file(_APP_PATH).run()
    app.radio[0].set_value("Student")
    app.text_input[0].set_value("A100")
    app.text_input[1].set_value(secret)
    click(app, "Sign in")
    assert app.session_state.registry.identity == ("student", first)
    with pytest.raises(PermissionError):
        app.session_state.registry.student_attendance(other)
    assert app.dataframe[0].value.status.tolist() == ["Pending review"]
    app.checkbox[0].check().run()
    assert any("Present in 0 of 1" in m.value for m in app.markdown)
    assert not app.get("download_button")
    click(app, "Sign out")
    assert not app.dataframe and app.title[0].value == "Sign in"
    app.text_input[0].set_value("invalid-fixture-user")
    app.text_input[1].set_value(secret)
    click(app, "Sign in")
    assert app.error and not calls
    out, err = capsys.readouterr()
    visible = out + err + caplog.text + app.error[0].value
    for marker in (secret, os.environ["ATTENDANCE_TEMPLATE_KEY"], "invalid-fixture-user"):
        assert marker not in visible


def test_restore_gate_and_private_backup(tmp_path, monkeypatch):
    import os
    from attendance_agent.storage import backup, restore, approve_restore

    reg = _prepare_app(tmp_path, monkeypatch)
    app = signed_in()
    assert any("Source: synthetic" in v.value for v in app.caption)
    archive = tmp_path / "archive.enc"
    backup(reg.database_path, archive)
    payload = archive.read_bytes()
    assert b"SQLite format" not in payload and os.environ["ATTENDANCE_TEMPLATE_KEY"].encode() not in payload
    if os.name == "posix":
        assert archive.stat().st_mode & 0o077 == 0
    dest = tmp_path / "isolated" / "student_registry.sqlite3"
    restore(archive, dest)
    monkeypatch.setenv("ATTENDANCE_DATA_DIR", str(dest.parent))
    locked = AppTest.from_file(_APP_PATH).run()
    assert not locked.exception and "locked" in locked.warning[0].value
    assert not locked.text_input and not locked.dataframe
    approve_restore(StudentRegistry(dest), "RECONCILED")
    assert not signed_in().exception


def test_recorded_failure_removes_staged_upload(tmp_path, monkeypatch):
    from attendance_agent.pipeline import SessionPipeline

    staged = []

    def fail(self, source, **kwargs):
        staged.append(Path(source))
        assert staged[-1].exists()
        raise ValueError("private-fixture-detail")

    monkeypatch.setattr(SessionPipeline, "run_video", fail)
    _prepare_app(tmp_path, monkeypatch)
    app = signed_in()
    app.button(key="open_feature_recorded").click().run()
    app.file_uploader[0].set_value(("sample.avi", b"fixture", "video/avi"))
    app.checkbox[0].check()
    click(app, "Analyze recording")
    assert staged and not staged[0].parent.exists()
    assert app.error and "private-fixture-detail" not in app.error[0].value
