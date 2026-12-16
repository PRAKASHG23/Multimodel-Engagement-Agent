"""Opt-in local student registration and face-based attendance."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import hashlib
import math
import hmac
from pathlib import Path
import re
import secrets
import sqlite3
from threading import Event
import time
from typing import Callable, Iterator

import numpy as np

import os
import json
from uuid import uuid4
from .access import Access, cipher, timestamp
from .config import Config

_FACE_SIZE = (160, 160)
_DEFAULT_CONFIDENCE = 60.0
_PASSWORD_SALT_BYTES = 16
_PASSWORD_HASH_BYTES = 64
_PASSWORD_SCRYPT_N = 2**14
_PASSWORD_SCRYPT_R = 8
_PASSWORD_SCRYPT_P = 1
_MIN_PASSWORD_LENGTH = 12
_MAX_PASSWORD_LENGTH = 1024
_MAX_ENROLLMENT_LENGTH = 128
_INSTRUCTOR_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")


def _load_cv2():
    """Load OpenCV only when a face or camera operation is requested."""
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError(
            "OpenCV is required for face registration and live attendance. "
            "Install the project dependencies with: pip install -r requirements.txt"
        ) from exc
    return cv2


def _validate_enrollment_number(enrollment_number: str) -> str:
    if not enrollment_number.isprintable() and enrollment_number.strip():
        raise ValueError("Enrollment number contains unsupported characters.")
    normalized = enrollment_number.strip()
    if not normalized:
        raise ValueError("A registered enrollment number is required.")
    if len(normalized) > _MAX_ENROLLMENT_LENGTH:
        raise ValueError(f"Enrollment number must be at most {_MAX_ENROLLMENT_LENGTH} characters.")
    if not normalized.isprintable():
        raise ValueError("Enrollment number contains unsupported characters.")
    return normalized


def _hash_password(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_PASSWORD_SCRYPT_N,
        r=_PASSWORD_SCRYPT_R,
        p=_PASSWORD_SCRYPT_P,
        dklen=_PASSWORD_HASH_BYTES,
    )


def _prepare_face(photo: bytes, cfg: Config) -> np.ndarray:
    cv2 = _load_cv2()
    if not photo:
        raise ValueError("Provide a readable image.")
    image = cv2.imdecode(np.frombuffer(photo, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("The uploaded file is not a readable image.")
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    cascade = cv2.CascadeClassifier(
        cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    )
    if cascade.empty():
        raise RuntimeError("Could not load OpenCV frontal-face cascade.")
    faces = cascade.detectMultiScale(
        gray, scaleFactor=1.1, minNeighbors=5, minSize=(cfg.min_face_size, cfg.min_face_size)
    )
    if len(faces) != 1:
        raise ValueError("Use a clear, front-facing photo containing exactly one detectable face.")
    x, y, width, height = faces[0]
    face = cv2.equalizeHist(gray[y:y + height, x:x + width])
    return cv2.resize(face, _FACE_SIZE, interpolation=cv2.INTER_AREA)


class StudentRegistry(Access):
    """Session-scoped registry. Legacy biometrics are quarantined until re-enrollment."""

    def __init__(self, database_path: str | Path, cfg: Config | None = None):
        self.demo_mode = os.environ.get("ATTENDANCE_DEMO_MODE") == "1"
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.database_path.is_symlink():
            raise ValueError("Choose a registry file, not a symbolic link.")
        if not self.database_path.exists():
            self.database_path.touch(mode=0o600, exist_ok=True)
        os.chmod(self.database_path, 0o600)
        self.cfg = cfg or Config()
        self._frontal = None
        with self._connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS privacy_requests(
                    student_id INTEGER PRIMARY KEY REFERENCES students(id),
                    requested_at TEXT NOT NULL, requester_role TEXT, requester_id INTEGER,
                    completed_at TEXT, reviewer INTEGER, disposition TEXT, policy TEXT);
                CREATE TABLE IF NOT EXISTS review_events(
                    session_id INTEGER REFERENCES attendance_sessions(id), elapsed REAL, issue TEXT);
                CREATE TABLE IF NOT EXISTS reports(
                    session_key TEXT PRIMARY KEY, session_id INTEGER UNIQUE REFERENCES attendance_sessions(id),
                    files TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS login_attempts(bucket TEXT, at REAL);
                CREATE TABLE IF NOT EXISTS consent(
                    student_id INTEGER REFERENCES students(id), scope TEXT, recorded_at TEXT,
                    actor_role TEXT, actor_id INTEGER);
                CREATE TABLE IF NOT EXISTS corrections(
                    session_id INTEGER, student_id INTEGER, previous TEXT, verification TEXT,
                    decision TEXT, reason TEXT, instructor_id INTEGER REFERENCES instructor_accounts(id),
                    recorded_at TEXT, FOREIGN KEY(session_id,student_id)
                    REFERENCES attendance_records(session_id,student_id));
                CREATE TABLE IF NOT EXISTS students (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    institution TEXT NOT NULL,
                    enrollment_number TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    photo BLOB NOT NULL,
                    face_template BLOB NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attendance_sessions (
                    id INTEGER PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL,
                    required_presence_seconds REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attendance_records (
                    session_id INTEGER NOT NULL REFERENCES attendance_sessions(id),
                    student_id INTEGER NOT NULL REFERENCES students(id),
                    presence_seconds REAL NOT NULL,
                    first_seen TEXT,
                    last_seen TEXT,
                    status TEXT NOT NULL CHECK(status IN ('present', 'absent')),
                    verification_status TEXT NOT NULL DEFAULT 'unverified'
                        CHECK(verification_status IN ('verified', 'unverified')),
                    PRIMARY KEY (session_id, student_id)
                );
                CREATE TABLE IF NOT EXISTS student_accounts (
                    student_id INTEGER PRIMARY KEY REFERENCES students(id) ON DELETE CASCADE,
                    password_salt BLOB NOT NULL,
                    password_hash BLOB NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS instructor_accounts (
                    id INTEGER PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    password_salt BLOB NOT NULL,
                    password_hash BLOB NOT NULL,
                    created_at TEXT NOT NULL
                );
            """)
            connection.execute("BEGIN IMMEDIATE")
            columns = {
                row["name"] for row in connection.execute(
                    "PRAGMA table_info(attendance_records)"
                ).fetchall()
            }
            if "session_key" not in {r[1] for r in connection.execute("PRAGMA table_info(attendance_sessions)")}:
                connection.execute("ALTER TABLE attendance_sessions ADD COLUMN session_key TEXT")
            connection.execute("UPDATE attendance_sessions SET session_key=lower(hex(randomblob(16))) WHERE session_key IS NULL")
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS session_identity ON attendance_sessions(session_key)")
            if "verification_status" not in columns:
                connection.execute(
                    "ALTER TABLE attendance_records ADD COLUMN "
                    "verification_status TEXT NOT NULL DEFAULT 'unverified'"
                )

    def _frontal_cascade(self):
        if self._frontal is None:
            cv2 = _load_cv2()
            self._frontal = cv2.CascadeClassifier(
                cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
            )
            if self._frontal.empty():
                raise RuntimeError("Could not load OpenCV frontal-face cascade.")
        return self._frontal

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA secure_delete = ON")
            with connection:
                yield connection

    def register_student(self, name: str, institution: str, enrollment_number: str,
                         photo: bytes | None, *, consent=False) -> int:
        actor = self.require()
        name, institution = name.strip(), institution.strip()
        if not name or not institution:
            raise ValueError("Name and school/college are required.")
        if len(name) > 200 or len(institution) > 200:
            raise ValueError("Name and school/college must be at most 200 characters.")
        enrollment_number = _validate_enrollment_number(enrollment_number)
        if photo is not None and consent is not True:
            raise ValueError("Explicit face attendance consent is required.")
        template = b"" if photo is None else cipher().encrypt(_prepare_face(photo, self.cfg).tobytes())
        with self._connection() as connection:
            cursor = connection.execute(
                """INSERT INTO students
                   (name, institution, enrollment_number, photo, face_template, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (name, institution, enrollment_number, b"", template,
                 datetime.now().isoformat(timespec="seconds")),
            )
            db_id = int(cursor.lastrowid)
            connection.execute("INSERT INTO consent VALUES (?,?,?,?,?)",
                               (db_id, "face_attendance" if template else "manual", timestamp(), *actor))
            return db_id

    def list_students(self) -> list[dict]:
        self.require()
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT id, name, institution, enrollment_number, created_at
                   FROM students WHERE id NOT IN (SELECT student_id FROM privacy_requests WHERE completed_at IS NOT NULL) ORDER BY name COLLATE NOCASE"""
            ).fetchall()
        return [dict(row) for row in rows]

    def create_student_account(self, enrollment_number: str, password: str) -> int:
        self.require()
        enrollment_number = _validate_enrollment_number(enrollment_number)
        if len(password) < _MIN_PASSWORD_LENGTH:
            raise ValueError(f"Use a password with at least {_MIN_PASSWORD_LENGTH} characters.")
        if len(password) > _MAX_PASSWORD_LENGTH:
            raise ValueError(f"Use a password with at most {_MAX_PASSWORD_LENGTH} characters.")
        if not password.strip():
            raise ValueError("Password cannot contain only whitespace.")
        with self._connection() as connection:
            student = connection.execute(
                "SELECT id FROM students WHERE enrollment_number = ? COLLATE NOCASE AND id NOT IN (SELECT student_id FROM privacy_requests WHERE completed_at IS NOT NULL)",
                (enrollment_number,),
            ).fetchone()
            if student is None:
                raise ValueError(
                    "We couldn't create an account with those details. Check your enrollment "
                    "number or contact your instructor."
                )
            student_id = int(student["id"])
            if connection.execute(
                "SELECT 1 FROM student_accounts WHERE student_id = ?", (student_id,)
            ).fetchone():
                raise ValueError(
                    "We couldn't create an account with those details. Check your enrollment "
                    "number or contact your instructor."
                )
            salt = secrets.token_bytes(_PASSWORD_SALT_BYTES)
            connection.execute(
                """INSERT INTO student_accounts (student_id, password_salt, password_hash, created_at)
                   VALUES (?, ?, ?, ?)""",
                (student_id, salt, _hash_password(password, salt),
                 datetime.now().isoformat(timespec="seconds")),
            )
        return student_id

    def authenticate_student(self, enrollment_number: str, password: str) -> int | None:
        if not enrollment_number.isprintable():
            return None
        enrollment_number = enrollment_number.strip()
        if not enrollment_number or len(enrollment_number) > _MAX_ENROLLMENT_LENGTH:
            return None
        if len(password) > _MAX_PASSWORD_LENGTH:
            return None
        with self._connection() as connection:
            row = connection.execute(
                """SELECT a.student_id, a.password_salt, a.password_hash
                   FROM student_accounts a
                   JOIN students s ON s.id = a.student_id
                   WHERE s.enrollment_number = ? COLLATE NOCASE""",
                (enrollment_number,),
            ).fetchone()
        if row is None:
            salt = bytes(_PASSWORD_SALT_BYTES)
            expected = _hash_password(password, salt)
            hmac.compare_digest(expected, bytes(_PASSWORD_HASH_BYTES))
            return None
        actual = _hash_password(password, bytes(row["password_salt"]))
        if not hmac.compare_digest(actual, bytes(row["password_hash"])):
            return None
        return int(row["student_id"])

    def get_student_profile(self, student_id: int) -> dict | None:
        self.require(student_id)
        with self._connection() as connection:
            row = connection.execute(
                """SELECT id, name, institution, enrollment_number
                   FROM students WHERE id = ?""",
                (student_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def student_attendance(self, student_id: int, limit: int = 100) -> list[dict]:
        self.require(student_id)
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT r.presence_seconds, r.first_seen, r.last_seen, r.status,
                          r.verification_status,
                          a.started_at AS session_started_at, a.ended_at AS session_ended_at
                   FROM attendance_records r
                   JOIN attendance_sessions a ON a.id = r.session_id
                   WHERE r.student_id = ?
                   ORDER BY a.id DESC LIMIT ?""",
                (student_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def has_instructor_accounts(self) -> bool:
        with self._connection() as connection:
            return connection.execute(
                "SELECT EXISTS(SELECT 1 FROM instructor_accounts)"
            ).fetchone()[0] == 1

    @staticmethod
    def _validate_instructor_account(full_name: str, username: str, password: str):
        full_name, username = full_name.strip(), username.strip()
        if not full_name or len(full_name) < 2 or len(full_name) > 100:
            raise ValueError("Enter a name between 2 and 100 characters.")
        if not _INSTRUCTOR_USERNAME_PATTERN.fullmatch(username):
            raise ValueError(
                "Username must be 3–32 characters and use only letters, numbers, '.', '_' or '-'."
            )
        if len(password) < _MIN_PASSWORD_LENGTH:
            raise ValueError(f"Use a password with at least {_MIN_PASSWORD_LENGTH} characters.")
        if len(password) > _MAX_PASSWORD_LENGTH:
            raise ValueError(f"Use a password with at most {_MAX_PASSWORD_LENGTH} characters.")
        if not password.strip():
            raise ValueError("Password cannot contain only whitespace.")
        return full_name, username

    def _insert_instructor_account(self, connection, full_name: str, username: str,
                                   password: str) -> int:
        salt = secrets.token_bytes(_PASSWORD_SALT_BYTES)
        cursor = connection.execute(
            """INSERT INTO instructor_accounts
               (full_name, username, password_salt, password_hash, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (full_name, username, salt, _hash_password(password, salt),
             datetime.now().isoformat(timespec="seconds")),
        )
        return int(cursor.lastrowid)

    def create_first_instructor_account(self, full_name: str, username: str,
                                        password: str) -> int:
        full_name, username = self._validate_instructor_account(full_name, username, password)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT EXISTS(SELECT 1 FROM instructor_accounts)"
            ).fetchone()[0]:
                raise ValueError("Initial instructor setup has already been completed.")
            return self._insert_instructor_account(connection, full_name, username, password)

    def create_instructor_account(self, full_name: str, username: str, password: str) -> int:
        self.require()
        full_name, username = self._validate_instructor_account(full_name, username, password)
        with self._connection() as connection:
            return self._insert_instructor_account(connection, full_name, username, password)

    def authenticate_instructor(self, username: str, password: str) -> dict | None:
        username = username.strip()
        if not username or len(username) > 32 or len(password) > _MAX_PASSWORD_LENGTH:
            return None
        with self._connection() as connection:
            row = connection.execute(
                """SELECT id, full_name, username, password_salt, password_hash
                   FROM instructor_accounts WHERE username = ? COLLATE NOCASE""",
                (username,),
            ).fetchone()
        if row is None:
            salt = bytes(_PASSWORD_SALT_BYTES)
            hmac.compare_digest(_hash_password(password, salt), bytes(_PASSWORD_HASH_BYTES))
            return None
        actual = _hash_password(password, bytes(row["password_salt"]))
        if not hmac.compare_digest(actual, bytes(row["password_hash"])):
            return None
        return {
            "id": int(row["id"]),
            "full_name": row["full_name"],
            "username": row["username"],
        }

    def list_instructor_accounts(self) -> list[dict]:
        self.require()
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT id, full_name, username, created_at
                   FROM instructor_accounts ORDER BY full_name COLLATE NOCASE"""
            ).fetchall()
        return [dict(row) for row in rows]

    def renew_face(self, student_id, photo, *, consent=False):
        actor = self.require()
        if consent is not True:
            raise ValueError("Explicit face attendance consent is required.")
        template = cipher().encrypt(_prepare_face(photo, self.cfg).tobytes())
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM privacy_requests WHERE student_id=?", (student_id,)).fetchone():
                raise ValueError("Privacy request prevents enrollment.")
            db.execute("UPDATE students SET photo=X'', face_template=? WHERE id=?", (template, student_id))
            db.execute("INSERT INTO consent VALUES (?,?,?,?,?)",
                       (student_id, "face_attendance", timestamp(), *actor))

    def expire_templates(self):
        """Optional local policy; do not auto-delete pre-migration biometrics."""
        self.require()
        days = int(os.environ.get("ATTENDANCE_TEMPLATE_DAYS", "0"))
        if days < 0:
            raise ValueError("Invalid template retention interval")
        if days:
            with self._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                ids = db.execute("""
                    SELECT student_id FROM consent c WHERE scope='face_attendance'
                    AND rowid=(SELECT max(rowid) FROM consent WHERE student_id=c.student_id)
                    AND julianday('now')-julianday(recorded_at)>=?
                """, (days,)).fetchall()
                for row in ids:
                    db.execute("UPDATE students SET photo=X'',face_template=X'' WHERE id=?", (row[0],))
                    db.execute("INSERT INTO consent VALUES (?,?,?,?,?)",
                               (row[0], "expired", timestamp(), "policy", 0))

    def train_recognizer(self):
        self.require()
        cv2 = _load_cv2()
        self.expire_templates()
        self._consent_version = self.consent_version()
        if not hasattr(cv2, "face") or not hasattr(cv2.face, "LBPHFaceRecognizer_create"):
            raise RuntimeError(
                "Face recognition requires opencv-contrib-python-headless. "
                "Install the project dependencies with: pip install -r requirements.txt"
            )
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT id, face_template FROM students WHERE length(face_template)>0 AND (SELECT scope FROM consent WHERE student_id=students.id ORDER BY rowid DESC LIMIT 1)='face_attendance' ORDER BY id"
            ).fetchall()
        if not rows:
            raise ValueError("Register at least one student before starting attendance.")
        faces = [
            np.frombuffer(cipher().decrypt(row["face_template"]), dtype=np.uint8).reshape(_FACE_SIZE[::-1])
            for row in rows
        ]
        recognizer = cv2.face.LBPHFaceRecognizer_create()
        recognizer.train(faces, np.asarray([int(row["id"]) for row in rows], dtype=np.int32))
        return recognizer

    def consent_version(self):
        self.require()
        with self._connection() as db:
            return db.execute("SELECT max(rowid) FROM consent").fetchone()[0]

    def recognize(self, frame: np.ndarray, recognizer, confidence_threshold: float,
                  detection_callback: Callable[[int], None] | None = None):
        self.require()
        cv2 = _load_cv2()
        if self.consent_version() != self._consent_version:
            raise RuntimeError("Enrollment changed. Restart capture before processing more faces.")
        if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] != 3 or not frame.size:
            raise ValueError("Invalid camera image.")
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gray = cv2.equalizeHist(gray)
        faces = self._frontal_cascade().detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=5,
            minSize=(self.cfg.min_face_size, self.cfg.min_face_size),
        )
        if detection_callback is not None:
            detection_callback(len(faces))
        matches = []
        for x, y, width, height in faces:
            face = cv2.resize(
                cv2.equalizeHist(gray[y:y + height, x:x + width]), _FACE_SIZE,
                interpolation=cv2.INTER_AREA,
            )
            label, confidence = recognizer.predict(face)
            if confidence <= confidence_threshold:
                matches.append((int(label), (int(x), int(y), int(width), int(height))))
        with self._connection() as db:
            allowed = {r[0] for r in db.execute("SELECT id FROM students WHERE length(face_template)>0")}
        return [match for match in matches if match[0] in allowed]

    def save_attendance_session(
        self,
        started_at: datetime,
        ended_at: datetime,
        required_presence_seconds: float,
        presence: dict[int, float],
        first_seen: dict[int, float],
        last_seen: dict[int, float],
        verified_student_ids: set[int] | None = None,
        *, session_key=None, files=None, roster=None, events=(),
    ) -> list[dict]:
        self.require()
        if not math.isfinite(required_presence_seconds) or required_presence_seconds <= 0:
            raise ValueError("Required attendance duration must be greater than zero.")
        verified_student_ids = set(verified_student_ids or ())
        if ended_at < started_at:
            raise ValueError("Attendance session end time cannot be before its start time.")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            session_key = session_key or uuid4().hex
            existing = connection.execute("SELECT id FROM attendance_sessions WHERE session_key=?", (session_key,)).fetchone()
            if existing:
                return [dict(row) for row in connection.execute(
                    "SELECT * FROM attendance_records WHERE session_id=? ORDER BY student_id", (existing[0],))]
            cursor = connection.execute(
                """INSERT INTO attendance_sessions
                   (started_at, ended_at, required_presence_seconds, session_key) VALUES (?, ?, ?, ?)""",
                (started_at.isoformat(timespec="seconds"), ended_at.isoformat(timespec="seconds"),
                 required_presence_seconds, session_key),
            )
            session_id = int(cursor.lastrowid)
            students = connection.execute("SELECT id FROM students WHERE id NOT IN (SELECT student_id FROM privacy_requests WHERE completed_at IS NOT NULL) ORDER BY id").fetchall()
            records = []
            for row in students:
                student_id = int(row["id"])
                if roster is not None and student_id not in roster:
                    continue
                seconds = presence.get(student_id, 0.0)
                if not math.isfinite(seconds) or seconds < 0:
                    raise ValueError("Invalid presence duration.")
                seconds = min(seconds, (ended_at - started_at).total_seconds())
                first = first_seen.get(student_id)
                last = last_seen.get(student_id)
                record = {
                    "session_id": session_id,
                    "student_id": student_id,
                    "presence_seconds": seconds,
                    "first_seen": (started_at + timedelta(seconds=first)).isoformat(timespec="seconds")
                    if first is not None else None,
                    "last_seen": (started_at + timedelta(seconds=last)).isoformat(timespec="seconds")
                    if last is not None else None,
                    "verification_status": (
                        "verified" if student_id in verified_student_ids else "unverified"
                    ),
                    "status": (
                        "present"
                        if student_id in verified_student_ids
                        and seconds >= required_presence_seconds else "absent"
                    ),
                }
                records.append(record)
                connection.execute(
                    """INSERT INTO attendance_records
                       (session_id, student_id, presence_seconds, first_seen, last_seen,
                        status, verification_status)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (session_id, student_id, seconds, record["first_seen"], record["last_seen"],
                     record["status"], record["verification_status"]),
                )
            connection.executemany("INSERT INTO review_events VALUES (?,?,?)",
                                   [(session_id, t, reason) for t, reason in events])
            if files is not None:
                if json.loads(files["manifest.json"])["session_id"] != session_key:
                    raise ValueError("Report identity mismatch")
                connection.execute("INSERT INTO reports VALUES (?,?,?)", (session_key, session_id, json.dumps(files)))
        return records

    def recent_attendance(self, limit: int = 100, session_key=None) -> list[dict]:
        self.require()
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT a.session_key, r.session_id, r.student_id, s.name, s.institution, s.enrollment_number, r.presence_seconds,
                          r.first_seen, r.last_seen, r.status, r.verification_status,
                          a.started_at AS session_started_at
                   FROM attendance_records r
                   JOIN students s ON s.id = r.student_id
                   JOIN attendance_sessions a ON a.id = r.session_id
                   WHERE (? IS NULL OR a.session_key=?)
                   ORDER BY a.id DESC, s.name COLLATE NOCASE LIMIT ?""",
                (session_key, session_key, limit),
            ).fetchall()
        return [dict(row) for row in rows]


def run_camera_attendance(
    registry: StudentRegistry,
    camera_index: int = 0,
    duration_seconds: float = 2700,
    required_presence_seconds: float = 30,
    confidence_threshold: float = _DEFAULT_CONFIDENCE,
    progress_callback: Callable[[float, float], None] | None = None,
    frame_callback: Callable[[np.ndarray], None] | None = None,
    stop_event: Event | None = None,
    recognition_callback: Callable[[set[int]], None] | None = None,
    identity_resolver: Callable[[set[int]], set[int]] | None = None,
    attendance_callback: Callable[[dict[int, float]], None] | None = None,
    detection_callback: Callable[[int], None] | None = None,
    coordinator=None,
    review_callback=None,
    verified_ids_callback: Callable[[], set[int]] | None = None,
) -> list[dict]:
    """Run timed recognition using the system default camera.

    Opening the camera here lets the operating system show its camera-access
    permission prompt when access has not yet been granted.
    """
    registry.require()
    registry.cfg.validate()
    if not math.isfinite(duration_seconds) or not 0 < duration_seconds <= 14400 or required_presence_seconds > duration_seconds:
        raise ValueError("Session duration must be greater than zero.")
    if not math.isfinite(required_presence_seconds) or required_presence_seconds <= 0:
        raise ValueError("Required attendance duration must be greater than zero.")
    if not 0 <= confidence_threshold <= 100:
        raise ValueError("Recognition threshold must be between 0 and 100.")
    cv2 = _load_cv2()
    camera = cv2.VideoCapture(camera_index)
    try:
        if not camera.isOpened():
            raise RuntimeError("Could not open the system camera. Check local camera permissions.")
        recognizer = registry.train_recognizer()
        if coordinator:
            coordinator.begin()
    except BaseException:
        camera.release()
        raise

    started_at = datetime.now()
    start = coordinator.start if coordinator else time.monotonic()
    next_sample = start
    previous_sample = start
    previous_ids = set()
    previous_boxes = {}
    events = []
    period = 1.0 / registry.cfg.process_fps
    presence: dict[int, float] = {}
    first_seen: dict[int, float] = {}
    last_seen: dict[int, float] = {}
    try:
        while True:
            elapsed = time.monotonic() - start
            if elapsed >= duration_seconds or (stop_event is not None and stop_event.is_set()):
                break
            ok, frame = camera.read()
            if not ok:
                raise RuntimeError("Camera stopped returning frames; attendance was not saved.")
            if stop_event is not None and stop_event.is_set():
                break
            now = time.monotonic()
            if now < next_sample:
                continue
            if now - start >= duration_seconds:
                break
            delayed = now - previous_sample > max(1., period * 3)
            interval = 0 if delayed else min(now - previous_sample, period * 2)
            previous_sample = now
            next_sample = now + period
            elapsed = now - start
            if frame_callback is not None:
                frame_callback(frame)
            if coordinator:
                coordinator.observe(elapsed, frame)
            boxes, conflicts = {}, set()
            for sid, box in registry.recognize(frame, recognizer, confidence_threshold, detection_callback):
                if sid in boxes and boxes[sid] != box:
                    conflicts.add(sid)
                boxes[sid] = box
            from .vision.detector import _iou
            for sid, box in boxes.items():
                if box and any(other != sid and b and _iou(box, b) > .5 for other, b in boxes.items()):
                    conflicts.add(sid)
            candidate_ids = set(boxes) - conflicts
            changed = {sid for sid in candidate_ids & previous_boxes.keys()
                       if boxes[sid] and previous_boxes[sid] and _iou(boxes[sid], previous_boxes[sid]) < .1}
            interrupted = (previous_boxes.keys() - candidate_ids) | changed | conflicts
            if delayed:
                interrupted.update(previous_boxes)
            if interrupted or delayed:
                issue = "delayed frame" if delayed else "ambiguous candidate" if conflicts else "track interrupted"
                if not events or events[-1][1] != issue or elapsed-events[-1][0] >= 1:
                    events.append((elapsed, issue))
                if review_callback:
                    review_callback(interrupted, issue)
                previous_ids.clear()
            previous_boxes = {sid: boxes[sid] for sid in candidate_ids}
            if recognition_callback is not None and candidate_ids:
                recognition_callback(candidate_ids)
            seen_this_frame = (
                identity_resolver(candidate_ids)
                if identity_resolver is not None
                else candidate_ids
            )
            for student_id in previous_ids & seen_this_frame:
                presence[student_id] = presence.get(student_id, 0.0) + interval
            previous_ids = set(seen_this_frame)
            for student_id in seen_this_frame:
                first_seen.setdefault(student_id, elapsed)
                last_seen[student_id] = elapsed
            if attendance_callback is not None:
                attendance_callback(dict(presence))
            if progress_callback is not None:
                progress_callback(min(elapsed / duration_seconds, 1.0), elapsed)
    finally:
        duration = min(duration_seconds, time.monotonic() - start)
        try:
            camera.release()
        finally:
            if coordinator:
                coordinator.close()

    ended_at = started_at + timedelta(seconds=duration)
    verified_student_ids = (
        verified_ids_callback() if verified_ids_callback is not None else None
    )
    save = coordinator.finish if coordinator else registry.save_attendance_session
    return save(
        started_at, ended_at, required_presence_seconds, presence, first_seen, last_seen,
        verified_student_ids=verified_student_ids, events=events,
    )
