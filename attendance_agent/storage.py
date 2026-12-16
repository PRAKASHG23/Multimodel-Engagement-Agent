"""Atomic anonymous report publication and host-only encrypted backups."""
from contextlib import closing
from hashlib import sha256
import io
import json
import time
from uuid import uuid4
from zipfile import ZipFile
from cryptography.fernet import InvalidToken
import os
from pathlib import Path
import sqlite3
import tempfile
from uuid import UUID

from .access import cipher


def publish(files, destination):
    destination = Path(destination)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if destination.is_symlink() or any(Path(k).name != k or k in ("", ".", "..") for k in files):
        raise ValueError("Invalid report destination")
    if destination.exists():
        if all(not (destination / k).is_symlink() and (destination / k).is_file() and (destination / k).read_bytes() == v.encode()
               for k, v in files.items()):
            return destination
        raise FileExistsError("Report destination already exists with different content.")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".publishing-") as tmp:
        for name, data in files.items():
            if Path(name).name != name or name in ("", ".", ".."):
                raise ValueError("Invalid report filename")
            file = Path(tmp) / name
            file.write_bytes(data.encode())
            file.chmod(0o600)
        Path(tmp).rename(destination)
    return destination


def recover(registry, root):
    registry.require()
    with registry._connection() as db:
        for row in db.execute("SELECT session_key FROM reports"):
            key = UUID(row[0]).hex
            target = Path(root) / ("session_" + key)
            files = json.loads(db.execute("SELECT files FROM reports WHERE session_key=?", (key,)).fetchone()[0])
            try:
                publish(files, target)
            except FileExistsError:
                # Never discard a user's files. Keep the damaged version outside discovery.
                quarantine = target.with_name(".damaged-" + uuid4().hex)
                target.rename(quarantine)
                try:
                    publish(files, target)
                except BaseException:
                    if not target.exists():
                        quarantine.rename(target)
                    raise


def _validate(db):
    if (db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or db.execute("PRAGMA foreign_key_check").fetchone()
            or not db.execute("SELECT 1 FROM sqlite_master WHERE name='students'").fetchone()):
        raise ValueError("Invalid registry backup.")


def backup(source, target):
    source = Path(source)
    if not source.is_file() or source.is_symlink():
        raise ValueError("Registry not found")
    key = cipher()
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / "snapshot"
        with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(snapshot)) as dst:
            src.backup(dst)
            _validate(dst)
        entries = {"registry": snapshot.read_bytes()}
        for folder in source.parent.glob("session_*"):
            if folder.is_symlink() or not folder.is_dir():
                continue
            for item in folder.iterdir():
                if item.name in ARTIFACTS and item.is_file() and not item.is_symlink():
                    entries[folder.name + "/" + item.name] = item.read_bytes()
        manifest = {"version": 2, "created": time.time(),
                    "hashes": {k: sha256(v).hexdigest() for k, v in entries.items()}}
        buf = io.BytesIO()
        with ZipFile(buf, "w") as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
            archive.writestr("manifest", json.dumps(manifest))
        payload = key.encrypt(buf.getvalue())
        with tempfile.TemporaryDirectory(dir=Path(target).parent) as stage:
            path = Path(stage) / "backup"
            path.write_bytes(payload)
            path.chmod(0o600)
            os.link(path, target)


ARTIFACTS = {"manifest.json", "summary.json", "attendance.csv", "participant_engagement.csv",
             "class_timeline.csv", "audio_metrics.csv", "suggestions.json", "student_analytics.json",
             "config_used.json"}


def read_archive(source):
    try:
        raw = cipher().decrypt(Path(source).read_bytes())
    except InvalidToken:
        raise ValueError("Backup authentication failed. Check key and file integrity.") from None
    if raw.startswith(b"SQLite format 3"):
        return {"version": 1}, {"registry": raw}
    with ZipFile(io.BytesIO(raw)) as archive:
        manifest = json.loads(archive.read("manifest"))
        entries = {name: archive.read(name) for name in manifest["hashes"]}
        if manifest["version"] != 2 or any(sha256(data).hexdigest() != manifest["hashes"][name]
                                           for name, data in entries.items()):
            raise ValueError("Backup integrity check failed.")
        return manifest, entries


def retire_backup(path, confirmation=None):
    path = Path(path)
    days = int(os.environ.get("ATTENDANCE_BACKUP_DAYS", "0"))
    info, _ = read_archive(path)
    if (days < 1 or "created" not in info or path.is_symlink()
            or time.time() - info["created"] < days * 86400):
        raise ValueError("Backup not eligible for retirement.")
    if confirmation is None:
        return "Eligible; no changes made."
    if confirmation != "DELETE " + path.name:
        raise ValueError("Confirmation does not match archive.")
    path.unlink()
    return "Expired backup deleted."


def restore(source, target):
    _, entries = read_archive(source)
    target = Path(target)
    if target.exists():
        raise FileExistsError("Choose an unused database destination.")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        snapshot = Path(tmp) / "snapshot"
        snapshot.write_bytes(entries.pop("registry"))
        snapshot.chmod(0o600)
        with closing(sqlite3.connect(snapshot)) as db, db:
            _validate(db)
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            db.execute("PRAGMA secure_delete=ON")
            # A backup cannot establish current consent. Require fresh enrollment.
            if "consent" in tables:
                db.execute("""INSERT INTO consent SELECT id, 'restore_hold', datetime('now'), 'host', 0
                              FROM students WHERE length(photo)+length(face_template)>0""")
            db.execute("CREATE TABLE IF NOT EXISTS restore_review(pending INTEGER)")
            db.execute("DELETE FROM restore_review")
            db.execute("INSERT INTO restore_review VALUES (1)")
            db.execute("UPDATE students SET photo=X'',face_template=X''")
            if "student_accounts" in tables:
                db.execute("DELETE FROM student_accounts")
            live = {r[0] for r in db.execute("SELECT session_key FROM reports")} if "reports" in tables else set()
        folders = {}
        for name, data in entries.items():
            folder, file = name.split("/")
            if not folder.startswith("session_") or Path(folder).name != folder or file not in ARTIFACTS:
                raise ValueError("Invalid archive entry.")
            if folder[8:] not in live:
                folders.setdefault(folder, {})[file] = data.decode()
        for folder, files in folders.items():
            publish(files, target.parent / folder)
        os.link(snapshot, target)


def restore_pending(registry):
    with registry._connection() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='restore_review'").fetchone():
            return False
        return bool(db.execute("SELECT 1 FROM restore_review WHERE pending=1").fetchone())


def approve_restore(registry, confirmation):
    if confirmation != "RECONCILED":
        raise ValueError("Check historical deletion requests and access before releasing the restored registry.")
    with registry._connection() as db:
        db.execute("UPDATE restore_review SET pending=0")
