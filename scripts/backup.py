"""Backup script — zips .env, config.json, and event_agent.db into backups/.

Settings → Schedule → Restore from Backup can read these files. The app may be running.

Usage:
    python scripts/backup.py             # creates backups/attendable_TIMESTAMP.zip
    python scripts/backup.py --auto      # creates backups/auto_update_TIMESTAMP.zip, keeps the newest 5 of those
"""
import os
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

# Resolve paths relative to repo root (script may be run from any CWD)
REPO_ROOT = Path(__file__).parent.parent
BACKUP_DIR = REPO_ROOT / "backups"
DATABASE = "event_agent.db"
FILES = [".env", "config.json", DATABASE]
KEEP_AUTO = 5
LOCK_SECONDS = 30


def _copy_database(src: Path, dst: Path) -> None:
    """Copy with SQLite itself: a plain copy can miss or tear what the running app is writing."""
    def stop_if_locked(status, _remaining, _total):  # without this, backup() retries for ever
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise sqlite3.OperationalError("the database is in use; wait until the pipeline run has finished")

    with closing(sqlite3.connect(src, timeout=LOCK_SECONDS)) as con, closing(sqlite3.connect(dst)) as copy:
        con.backup(copy, progress=stop_if_locked)


def _create(prefix: str) -> None:
    found = [name for name in FILES if (REPO_ROOT / name).exists()]
    if not found:
        print("Nothing to back up (no .env, config.json, or event_agent.db found)")
        return

    BACKUP_DIR.mkdir(exist_ok=True)
    name = f"{prefix}{datetime.now():%Y%m%d_%H%M%S_%f}.zip"
    # Built in a temporary folder, so a failure leaves no half-written backup behind
    with tempfile.TemporaryDirectory(prefix=".new_", dir=BACKUP_DIR, ignore_cleanup_errors=True) as tmp:
        with zipfile.ZipFile(Path(tmp) / name, "w", zipfile.ZIP_DEFLATED) as zf:
            for fname in found:
                src = REPO_ROOT / fname
                if fname == DATABASE:
                    src = Path(tmp) / fname
                    _copy_database(REPO_ROOT / fname, src)
                zf.write(src, fname)
        os.replace(Path(tmp) / name, BACKUP_DIR / name)
    print(f"Backup created: backups/{name}")
    print(f"  Included: {', '.join(found)}")


def _remove_old(prefix: str) -> None:
    for old in sorted(BACKUP_DIR.glob(f"{prefix}*.zip"))[:-KEEP_AUTO]:
        try:
            old.unlink()
        except OSError as exc:  # the new backup is fine, so this is no reason to fail
            print(f"Could not remove the old backup {old.name}: {exc.strerror}")


def main(auto: bool) -> None:
    prefix = "auto_update_" if auto else "attendable_"
    try:
        _create(prefix)
    except (OSError, sqlite3.Error) as exc:
        sys.exit(f"Backup failed: {exc}")
    if auto:
        _remove_old(prefix)


if __name__ == "__main__":
    main(auto="--auto" in sys.argv)
