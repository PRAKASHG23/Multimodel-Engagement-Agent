import sqlite3
from datetime import datetime, timedelta

import numpy as np
import pytest

from attendance_agent import registry as registry_module
from attendance_agent.registry import StudentRegistry


@pytest.fixture
def registry(tmp_path, monkeypatch, request):
    monkeypatch.setattr(
        registry_module, "_prepare_face", lambda photo, cfg: np.full((160, 160), 127, np.uint8)
    )
    reg = StudentRegistry(tmp_path / "attendance.sqlite3")
    if not request.node.name.startswith("test_instructor"):
        reg.create_first_instructor_account("Test Admin", "admin", "test-only-secret")
        assert reg.login("instructor", "admin", "test-only-secret")
    return reg


def add_student(registry, enrollment_number, name="A Student"):
    return registry.register_student(name, "Example College", enrollment_number, b"photo", consent=True)


def test_registration_persists_student_details_and_unique_enrollment(registry):
    student_id = add_student(registry, "ENR-001", "  A Student  ")

    students = registry.list_students()
    assert len(students) == 1
    assert {key: students[0][key] for key in ("id", "name", "institution", "enrollment_number")} == {
        "id": student_id,
        "name": "A Student",
        "institution": "Example College",
        "enrollment_number": "ENR-001",
    }
    datetime.fromisoformat(students[0]["created_at"])
    with pytest.raises(sqlite3.IntegrityError):
        add_student(registry, "enr-001", "Another Student")


def test_face_recognizer_trains_from_registered_templates(registry):
    add_student(registry, "ENR-001")

    assert not registry.train_recognizer().empty()


def test_attendance_session_saves_present_and_absent_students(registry):
    present_id = add_student(registry, "ENR-001", "Present Student")
    absent_id = add_student(registry, "ENR-002", "Absent Student")
    started = datetime(2026, 10, 19, 10, 0)

    records = registry.save_attendance_session(
        started,
        started + timedelta(minutes=1),
        required_presence_seconds=30,
        presence={present_id: 32.6},
        first_seen={present_id: 1.2},
        last_seen={present_id: 59.8}, verified_student_ids={present_id},
    )

    assert [record["status"] for record in records] == ["present", "absent"]
    assert records[0]["presence_seconds"] == 32.6
    history = registry.recent_attendance()
    assert [record["status"] for record in history] == ["absent", "present"]
    assert history[1]["enrollment_number"] == "ENR-001"
    assert history[1]["first_seen"] == "2026-10-19T10:00:01"


def test_unverified_student_cannot_be_marked_present(registry):
    verified_id = add_student(registry, "ENR-001", "Verified Student")
    unverified_id = add_student(registry, "ENR-002", "Unverified Student")
    started = datetime(2026, 10, 19, 10, 0)

    records = registry.save_attendance_session(
        started,
        started + timedelta(minutes=1),
        required_presence_seconds=30,
        presence={verified_id: 45, unverified_id: 45},
        first_seen={verified_id: 1, unverified_id: 1},
        last_seen={verified_id: 45, unverified_id: 45},
        verified_student_ids={verified_id},
    )

    by_id = {record["student_id"]: record for record in records}
    assert by_id[verified_id]["status"] == "present"
    assert by_id[verified_id]["verification_status"] == "verified"
    assert by_id[unverified_id]["status"] == "absent"
    assert by_id[unverified_id]["verification_status"] == "unverified"


def test_registration_rejects_incomplete_details(registry):
    with pytest.raises(ValueError, match="required"):
        registry.register_student("", "Example College", "ENR-001", b"photo")


def test_student_signup_requires_registered_enrollment_and_unique_account(registry):
    student_id = add_student(registry, "ENR-001")

    with pytest.raises(ValueError, match="enrollment"):
        registry.create_student_account("UNKNOWN", "a-strong-password")

    assert registry.create_student_account("enr-001", "a-strong-password") == student_id
    assert registry.authenticate_student("ENR-001", "a-strong-password") == student_id
    assert registry.authenticate_student("ENR-001", "wrong-password") is None
    assert registry.authenticate_student("UNKNOWN", "a-strong-password") is None
    with registry._connection() as connection:
        account = connection.execute(
            "SELECT password_salt, password_hash FROM student_accounts WHERE student_id = ?",
            (student_id,),
        ).fetchone()
    assert len(account["password_salt"]) == 16
    assert len(account["password_hash"]) == 64
    assert account["password_hash"] != b"a-strong-password"
    with pytest.raises(ValueError, match="account"):
        registry.create_student_account("ENR-001", "another-strong-password")


def test_student_account_rejects_invalid_enrollment_numbers(registry):
    with pytest.raises(ValueError, match="required"):
        registry.create_student_account("   ", "a-strong-password")
    with pytest.raises(ValueError, match="128 characters"):
        registry.create_student_account("E" * 129, "a-strong-password")
    with pytest.raises(ValueError, match="unsupported characters"):
        registry.create_student_account("ENR-001\n", "a-strong-password")
    assert registry.authenticate_student("   ", "a-strong-password") is None


def test_student_password_minimum_and_attendance_history_isolation(registry):
    first_id = add_student(registry, "ENR-001", "First Student")
    second_id = add_student(registry, "ENR-002", "Second Student")
    with pytest.raises(ValueError, match="12 characters"):
        registry.create_student_account("ENR-001", "short")
    with pytest.raises(ValueError, match="only whitespace"):
        registry.create_student_account("ENR-001", " " * 12)
    with pytest.raises(ValueError, match="1024 characters"):
        registry.create_student_account("ENR-001", "x" * 1025)
    assert registry.authenticate_student("ENR-001", "x" * 1025) is None

    started = datetime(2026, 10, 19, 10, 0)
    registry.save_attendance_session(
        started,
        started + timedelta(minutes=1),
        30,
        presence={first_id: 35, second_id: 5},
        first_seen={first_id: 1, second_id: 2},
        last_seen={first_id: 50, second_id: 20}, verified_student_ids={first_id},
    )

    assert registry.get_student_profile(first_id)["name"] == "First Student"
    first_history = registry.student_attendance(first_id)
    second_history = registry.student_attendance(second_id)
    assert len(first_history) == len(second_history) == 1
    assert first_history[0]["status"] == "present"
    assert second_history[0]["status"] == "absent"
    assert "enrollment_number" not in first_history[0]


def test_instructor_first_account_bootstrap_and_authentication(registry):
    assert not registry.has_instructor_accounts()

    instructor_id = registry.create_first_instructor_account(
        "  Ada Instructor  ", "  Ada.Admin  ", "a-strong-instructor-password"
    )

    assert registry.has_instructor_accounts()
    assert registry.authenticate_instructor("ada.admin", "a-strong-instructor-password") == {
        "id": instructor_id,
        "full_name": "Ada Instructor",
        "username": "Ada.Admin",
    }
    assert registry.authenticate_instructor("ada.admin", "incorrect-password") is None
    assert registry.authenticate_instructor("unknown", "a-strong-instructor-password") is None
    assert registry.login("instructor", "ada.admin", "a-strong-instructor-password")
    assert registry.list_instructor_accounts()[0]["id"] == instructor_id
    with pytest.raises(ValueError, match="already been completed"):
        registry.create_first_instructor_account(
            "Another Instructor", "another.user", "another-strong-password"
        )

    with registry._connection() as connection:
        account = connection.execute(
            "SELECT password_salt, password_hash FROM instructor_accounts WHERE id = ?",
            (instructor_id,),
        ).fetchone()
    assert len(account["password_salt"]) == 16
    assert len(account["password_hash"]) == 64
    assert account["password_hash"] != b"a-strong-instructor-password"


def test_instructor_account_validation_and_username_uniqueness(registry):
    registry.create_first_instructor_account(
        "First Instructor", "first.user", "a-strong-instructor-password"
    )
    assert registry.login("instructor", "first.user", "a-strong-instructor-password")
    with pytest.raises(sqlite3.IntegrityError):
        registry.create_instructor_account(
            "Another Instructor", "FIRST.USER", "another-strong-password"
        )
    with pytest.raises(ValueError, match="name between"):
        registry.create_instructor_account("", "second.user", "another-strong-password")
    with pytest.raises(ValueError, match="Username"):
        registry.create_instructor_account(
            "Another Instructor", "bad username", "another-strong-password"
        )
    with pytest.raises(ValueError, match="12 characters"):
        registry.create_instructor_account("Another Instructor", "second.user", "short")
    with pytest.raises(ValueError, match="only whitespace"):
        registry.create_instructor_account("Another Instructor", "second.user", " " * 12)
    with pytest.raises(ValueError, match="1024 characters"):
        registry.create_instructor_account("Another Instructor", "second.user", "x" * 1025)
    assert registry.authenticate_instructor(" ", "password") is None

@pytest.mark.parametrize("seconds,verified,expected", [
    (29.96, True, "absent"), (30, True, "present"), (31, False, "absent")
])
def test_strict_boundary(registry, seconds, verified, expected):
    sid = add_student(registry, "B1")
    now = datetime.now()
    row = registry.save_attendance_session(now, now + timedelta(seconds=32), 30,
        {sid: seconds}, {}, {}, {sid} if verified else None)[0]
    assert row["status"] == expected
    assert row["verification_status"] == ("verified" if verified else "unverified")
    assert registry.save_attendance_session(now, now + timedelta(seconds=.45), .4,
        {sid: .6}, {}, {}, {sid})[0]["presence_seconds"] <= .45

def test_access_and_withdrawal(registry):
    with pytest.raises(ValueError):
        registry.register_student("Test", "Lab", "F1", b"test")
    sid = add_student(registry, "F1")
    other = registry.register_student("Manual", "Lab", "F2", None)
    registry.create_student_account("F1", "test-only-secret")
    with registry._connection() as db:
        photo, template = db.execute("SELECT photo, face_template FROM students WHERE id=?", (sid,)).fetchone()
        assert not photo and template.startswith(b"gAAAA")
    registry.logout()
    with pytest.raises(PermissionError):
        registry.list_students()
    assert registry.login("student", "F1", "test-only-secret")
    assert registry.student_attendance(sid) == []
    for action in (registry.student_attendance, registry.get_student_profile, registry.withdraw):
        with pytest.raises(PermissionError):
            action(other)
    with pytest.raises(PermissionError):
        registry.recent_attendance()
    registry.withdraw(sid)
    with registry._connection() as db:
        assert not db.execute("SELECT face_template FROM students WHERE id=?", (sid,)).fetchone()[0]
    assert registry.database_path.stat().st_mode & 0o077 == 0


def test_throttle(registry):
    for _ in range(5):
        assert not registry.login("instructor", "ADMIN", "bad")
    assert not registry.login("instructor", "admin", "test-only-secret")


def test_renew_expire_and_revoke_loaded_model(registry, monkeypatch):
    sid = registry.register_student("Manual", "Lab", "N1", None)
    with pytest.raises(ValueError):
        registry.renew_face(sid, b"photo")
    registry.renew_face(sid, b"photo", consent=True)
    recognizer = registry.train_recognizer()
    frame = np.zeros((120,120,3), np.uint8)
    assert registry.recognize(frame, recognizer, 60) == []
    with registry._connection() as db:
        db.execute("UPDATE consent SET recorded_at='2001-01-01'")
    monkeypatch.setenv("ATTENDANCE_TEMPLATE_DAYS", "1")
    registry.expire_templates()
    with pytest.raises(RuntimeError):
        registry.recognize(frame, recognizer, 60)
    with pytest.raises(ValueError):
        registry.train_recognizer()


def test_reject_unknown_distance(registry, monkeypatch):
    from unittest.mock import Mock
    add_student(registry, "T1")
    model = registry.train_recognizer()
    cascade = Mock()
    cascade.detectMultiScale.return_value = [(0,0,100,100)]
    monkeypatch.setattr(registry, "_frontal_cascade", lambda: cascade)
    frame = np.full((160,160,3), 127, np.uint8)
    assert registry.recognize(frame, model, 60)[0][0] == 1
    unknown = Mock()
    unknown.predict.return_value = (1, 61)
    assert not registry.recognize(frame, unknown, 60)
    with pytest.raises(ValueError):
        registry.recognize(np.empty((0,0,3)), model, 60)
