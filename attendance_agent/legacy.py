"""Host-only inventory and deliberate legacy cleanup. No face recognition."""
from contextlib import closing
from pathlib import Path
import sqlite3

from cryptography.fernet import InvalidToken

from .access import cipher, timestamp


def legacy(path, *, confirmation=None):
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        raise ValueError("Select an existing registry.")
    key = cipher()
    apply = confirmation is not None
    if apply and confirmation != "REMOVE LEGACY":
        raise ValueError("Explicit legacy removal confirmation required.")
    with closing(sqlite3.connect(path.resolve().as_uri() + ("?mode=rw" if apply else "?mode=ro"),
                                 uri=True)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        has_consent = db.execute("SELECT 1 FROM sqlite_master WHERE name='consent'").fetchone()
        if apply:
            db.execute("CREATE TABLE IF NOT EXISTS legacy_cleanup(at TEXT, photos INTEGER, templates INTEGER)")
        photos = templates = 0
        for sid, photo, template in db.execute("SELECT id,length(photo),face_template FROM students"):
            scope = db.execute("SELECT scope FROM consent WHERE student_id=? ORDER BY rowid DESC LIMIT 1",
                               (sid,)).fetchone() if has_consent else None
            keep = scope == ("face_attendance",) and bool(template)
            if keep:
                try:
                    key.decrypt(template)
                except InvalidToken:
                    raise ValueError("Cannot validate current enrollment key. No changes applied.") from None
            photos += int(bool(photo))
            templates += int(bool(template) and not keep)
            if apply and (photo or (template and not keep)):
                db.execute("UPDATE students SET photo=X'', face_template=CASE WHEN ? THEN face_template ELSE X'' END WHERE id=?",
                           (keep, sid))
        if apply:
            db.execute("INSERT INTO legacy_cleanup VALUES (?,?,?)", (timestamp(), photos, templates))
        return {"photos": photos, "quarantined_templates": templates, "applied": apply}
