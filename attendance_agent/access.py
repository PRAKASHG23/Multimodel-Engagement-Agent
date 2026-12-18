"""Local authentication and consent. A registry belongs to one browser session."""
import hashlib
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet


def cipher():
    key = os.environ.get("ATTENDANCE_TEMPLATE_KEY")
    if key is None and os.environ.get("ATTENDANCE_DEMO_MODE") == "1":
        data_dir = Path(os.environ.get("ATTENDANCE_DATA_DIR", ".local-demo-data"))
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        key_path = data_dir / ".demo-template-key"
        if key_path.is_symlink():
            raise ValueError("Demo template key must not be a symbolic link.")
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            flags |= getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(key_path, flags, 0o600)
        except FileExistsError:
            key = key_path.read_text(encoding="ascii").strip()
        else:
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                key = Fernet.generate_key().decode("ascii")
                handle.write(key)
                handle.write("\n")
            os.chmod(key_path, 0o600)
    try:
        if key is None:
            raise KeyError("ATTENDANCE_TEMPLATE_KEY")
        return Fernet(key.encode())
    except (KeyError, ValueError) as exc:
        raise ValueError("Set a valid ATTENDANCE_TEMPLATE_KEY or use manual attendance.") from exc


def timestamp():
    return datetime.now(timezone.utc).isoformat()


class Access:
    _identity = None

    @property
    def identity(self):
        # Demo access is deliberately an instructor-scoped local role. It is
        # enabled only by the loopback launcher and uses a separate data root.
        if getattr(self, "demo_mode", False):
            return ("instructor", None)
        if self._identity and time.monotonic() < self._identity[2]:
            role, uid = self._identity[:2]
            if role == "student":
                with self._connection() as db:
                    if not db.execute("SELECT 1 FROM student_accounts WHERE student_id=?", (uid,)).fetchone():
                        self.logout()
                        return None
            return role, uid
        return None

    def logout(self):
        self._identity = None

    def require(self, student_id=None):
        if getattr(self, "demo_mode", False):
            return ("instructor", None)
        actor = self.identity
        if not actor or (actor[0] != "instructor" and actor != ("student", student_id)):
            raise PermissionError("Sign in with an authorized account.")
        return actor

    def login(self, role, username, password):
        self.logout()
        if role not in ("student", "instructor"):
            return False
        bucket = hashlib.sha256((role + ":" + username.strip().casefold()).encode()).hexdigest()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            db.execute("DELETE FROM login_attempts WHERE at < ?", (now - 300,))
            if db.execute("SELECT count(*) FROM login_attempts WHERE bucket=?", (bucket,)).fetchone()[0] >= 5:
                return False
            if role == "student":
                uid = self.authenticate_student(username, password)
            else:
                result = self.authenticate_instructor(username, password)
                uid = result and result["id"]
            if not uid:
                db.execute("INSERT INTO login_attempts VALUES (?,?)", (bucket, now))
                return False
            db.execute("DELETE FROM login_attempts WHERE bucket=?", (bucket,))
        self._identity = (role, uid, time.monotonic() + 8 * 3600)
        return True

    def withdraw(self, student_id):
        actor = self.require(student_id)
        with self._connection() as db:
            db.execute("UPDATE students SET photo=X'', face_template=X'' WHERE id=?", (student_id,))
            db.execute("INSERT INTO consent VALUES (?, ?, ?, ?, ?)",
                       (student_id, "withdrawn", timestamp(), actor[0], actor[1]))

    def request_deletion(self, student_id):
        actor = self.require(student_id)
        with self._connection() as db:
            db.execute("INSERT INTO privacy_requests(student_id,requested_at,requester_role,requester_id) "
                       "VALUES (?,?,?,?) ON CONFLICT(student_id) DO NOTHING",
                       (student_id, timestamp(), *actor))

    def pending_requests(self):
        self.require()
        with self._connection() as db:
            return [r[0] for r in db.execute("SELECT student_id FROM privacy_requests WHERE completed_at IS NULL")]

    def complete_deletion(self, student_id, disposition, policy, confirmation):
        actor = self.require()
        if (disposition not in ("retain", "erase") or not policy.strip()
                or confirmation != f"ERASE {student_id}"):
            raise ValueError("Approval reference and exact confirmation required.")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute("UPDATE privacy_requests SET completed_at=?, reviewer=?, disposition=?, policy=? "
                                 "WHERE student_id=? AND completed_at IS NULL",
                                 (timestamp(), actor[1], disposition, policy.strip(), student_id))
            if not updated.rowcount:
                raise ValueError("No pending request.")
            db.execute("DELETE FROM student_accounts WHERE student_id=?", (student_id,))
            db.execute("UPDATE students SET name='Removed', institution='', enrollment_number=lower(hex(randomblob(16))), "
                       "photo=X'', face_template=X'', created_at='' WHERE id=?", (student_id,))
            db.execute("INSERT INTO consent VALUES (?,?,?,?,?)", (student_id, "withdrawn", timestamp(), *actor))
            if disposition == "erase":
                db.execute("DELETE FROM corrections WHERE student_id=?", (student_id,))
                db.execute("DELETE FROM attendance_records WHERE student_id=?", (student_id,))
            else:
                db.execute("UPDATE corrections SET reason='Redacted by privacy request' WHERE student_id=?", (student_id,))

    def review_events(self, session_id):
        self.require()
        with self._connection() as db:
            return [dict(row) for row in db.execute("SELECT elapsed,issue FROM review_events WHERE session_id=?", (session_id,))]

    def correct(self, session_id, student_id, status, reason):
        actor = self.require()
        if status not in ("present", "absent") or not reason.strip():
            raise ValueError("Select a valid decision and provide a reason.")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT status, verification_status FROM attendance_records WHERE session_id=? AND student_id=?",
                             (session_id, student_id)).fetchone()
            if not old:
                raise ValueError("Attendance row not found.")
            db.execute("INSERT INTO corrections VALUES (?,?,?,?,?,?,?,?)",
                       (session_id, student_id, *old, status, reason.strip(), actor[1], timestamp()))
            db.execute("UPDATE attendance_records SET status=?, verification_status='verified' WHERE session_id=? AND student_id=?",
                       (status, session_id, student_id))
