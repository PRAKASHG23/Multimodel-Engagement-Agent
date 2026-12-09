from pathlib import Path

import numpy as np
from streamlit.testing.v1 import AppTest

from attendance_agent import registry as registry_module
from attendance_agent.registry import StudentRegistry

_APP_PATH = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"


def _prepare_app(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("ATTENDANCE_DATA_DIR", str(data_dir))
    monkeypatch.setattr(
        registry_module, "_prepare_face", lambda photo, cfg: np.full((160, 160), 127, np.uint8)
    )
    return StudentRegistry(data_dir / "student_registry.sqlite3")


def test_dashboard_opens_without_student_or_instructor_authentication(tmp_path, monkeypatch):
    _prepare_app(tmp_path, monkeypatch)

    app = AppTest.from_file(_APP_PATH).run()

    assert not app.exception
    assert [tab.label for tab in app.tabs] == [
        "Attendance",
        "Engagement",
        "Instructor notes",
    ]
    assert not app.session_state.get("account_type")
    assert not any(
        "password" in item.label.casefold()
        or "username" in item.label.casefold()
        or "enrollment number" in item.label.casefold()
        for item in app.text_input
    )
    assert "Attendance & Engagement" in [item.value for item in app.title]
    assert any(button.key == "open_feature_registration" for button in app.button)
    assert not any(button.label == "Sign out" for button in app.button)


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


def test_dashboard_features_are_open_without_login(tmp_path, monkeypatch):
    _prepare_app(tmp_path, monkeypatch)
    app = AppTest.from_file(_APP_PATH).run()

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
    app = AppTest.from_file(_APP_PATH).run()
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
    app = AppTest.from_file(_APP_PATH).run()

    app.selectbox(key="attendance_filter").select("Present").run()
    assert app.session_state["attendance_filter"] == "Present"

    app.button(key="reset_dashboard_filters").click().run()

    assert app.session_state["selected_session"] == "(synthetic demo)"
    assert app.session_state["attendance_filter"] == "Everyone"


def test_existing_student_accounts_do_not_gate_dashboard(tmp_path, monkeypatch):
    registry = _prepare_app(tmp_path, monkeypatch)
    student_id = registry.register_student("Student One", "Example College", "ENR-001", b"photo")
    registry.create_student_account("ENR-001", "a-strong-test-password")

    app = AppTest.from_file(_APP_PATH).run()

    assert not app.exception
    assert app.session_state.get("student_id") != student_id
    assert "Attendance & Engagement" in [item.value for item in app.title]
