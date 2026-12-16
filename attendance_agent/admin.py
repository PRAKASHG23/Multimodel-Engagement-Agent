"""Host-only account bootstrap."""
import os
import sys
from getpass import getpass
from pathlib import Path

from .registry import StudentRegistry


def main():
    db = Path(os.environ.get("ATTENDANCE_DATA_DIR", "output")) / "student_registry.sqlite3"
    if sys.argv[1:] == ["release-restore"]:
        from .storage import approve_restore, restore_pending
        if not db.is_file():
            raise ValueError("Registry not found.")
        registry = StudentRegistry(db)
        if not restore_pending(registry):
            raise ValueError("No pending restore.")
        approve_restore(registry, input("Type RECONCILED after reviewing deletion records and account access: "))
    elif sys.argv[1:] in (["legacy"], ["legacy", "--apply"]):
        from .legacy import legacy
        confirmation = input("Type REMOVE LEGACY to permanently erase quarantined data: ") if "--apply" in sys.argv else None
        print(legacy(db, confirmation=confirmation))
    elif len(sys.argv) in (3, 4) and sys.argv[1] == "retire":
        from .storage import retire_backup
        confirmation = input("Type DELETE followed by the archive filename: ") if sys.argv[3:] == ["--apply"] else None
        print(retire_backup(sys.argv[2], confirmation))
    elif len(sys.argv) == 3 and sys.argv[1] in ("backup", "restore"):
        from .storage import backup, restore
        if sys.argv[1] == "backup":
            backup(db, sys.argv[2])
        else:
            restore(sys.argv[2], db)
            print("Restored offline. Reconcile deletions and access before use; student logins and face data cleared.")
    elif sys.argv[1:] == ["init"]:
        registry = StudentRegistry(db)
        name, username = input("Instructor name: "), input("Username: ")
        password = getpass("Password (12+ characters): ")
        if password != getpass("Repeat password: "):
            raise SystemExit("Passwords differ.")
        registry.create_first_instructor_account(name, username, password)
    else:
        raise SystemExit("Usage: python -m attendance_agent.admin init")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc) if isinstance(exc, ValueError) else "Check paths, permissions and free space.") from None
