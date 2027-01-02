"""Backup / restore API routes."""
from __future__ import annotations

import asyncio
import errno
import io
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import zipfile
import zlib
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, HTTPException, UploadFile
from fastapi.responses import StreamingResponse

from event_agent.api.routes.events import run_in_progress
from event_agent.config.settings import get_settings
from event_agent.db.engine import get_engine
from event_agent.db.schema import DatabaseNotReady, upgrade_database

router = APIRouter(prefix="/backup", tags=["backup"])

logger = logging.getLogger(__name__)

_DB_FILE = "event_agent.db"
_SAFE_FILES = {".env", "config.json", _DB_FILE}
_BACKUP_DIR = Path("backups")
_restoring = threading.Lock()  # one restore at a time


@router.post("")
async def create_backup():
    """Download a zip archive of user data files."""
    buf = io.BytesIO()
    included = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for fname in _SAFE_FILES:
            p = Path(fname)
            if p.exists():
                zf.write(p, fname)
                included.append(fname)

    if not included:
        raise HTTPException(404, "No data files found to back up")

    buf.seek(0)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"attendable_backup_{ts}.zip"
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def _check_and_upgrade(db: Path) -> None:
    """Raise DatabaseNotReady unless this copy is a sound event database that can be updated."""
    try:
        with closing(sqlite3.connect(db)) as con:
            sound = con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            # An empty file is a valid SQLite database, but not a backup of events
            sound = sound and con.execute("SELECT 1 FROM sqlite_master WHERE name = 'events'").fetchone()
    except sqlite3.Error:
        sound = False
    if not sound:
        raise DatabaseNotReady("Its database is damaged or is not from Attendable.")
    upgrade_database(f"sqlite+aiosqlite:///{db.as_posix()}")


def _swap_in(new_files: list[Path], keep_in: Path) -> None:
    """Move the new files into place and keep the previous database. If that fails, undo it all."""
    # The random part keeps two restores in the same second apart
    kept = keep_in / f"event_agent_before_restore_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex[:8]}.db"
    moves = []
    for new in new_files:
        if new.name == _DB_FILE:
            # SQLite's side files belong to the previous database and would damage the new one
            moves += [(Path(f"{_DB_FILE}{s}"), Path(f"{kept}{s}")) for s in ("", "-journal", "-wal", "-shm")]
        else:
            moves.append((Path(new.name), new.with_name(f"{new.name}.old")))
        moves.append((new, Path(new.name)))
    done = []
    try:
        for src, dst in moves:
            if src.exists():
                os.replace(src, dst)
                done.append((src, dst))
    except OSError:
        for src, dst in reversed(done):
            os.replace(dst, src)
        raise
    if kept.exists():
        logger.info("The previous database was kept as %s", kept)


def _refusal(reason: str, *, disk_full: bool = False, in_use: bool = False) -> HTTPException:
    hint = ""
    if disk_full:
        hint = " The disk is full: free some space, then try again."
    elif in_use:
        hint = " If a pipeline run is in progress, wait until it has finished, then try again."
    return HTTPException(500, f"Nothing was restored.{hint} {reason}")


async def _restore_files(contents: dict[str, bytes]) -> None:
    """Replace the files only once all of them are on disk and the database is known to work."""
    try:
        _BACKUP_DIR.mkdir(exist_ok=True)
        # In this folder, not in backups/: that one can be on another drive, where a move fails
        with tempfile.TemporaryDirectory(prefix=".restore_", dir=".", ignore_cleanup_errors=True) as tmp:
            new_files = []
            for name, content in contents.items():
                new = Path(Path(tmp).name) / name
                new.write_bytes(content)
                if Path(name).exists():
                    shutil.copymode(name, new)
                new_files.append(new)
                if name == _DB_FILE:
                    await asyncio.to_thread(_check_and_upgrade, new)
            # Open connections still point at the previous file
            await get_engine().dispose()
            # A run has the previous file open: Windows refuses to move it, and elsewhere SQLite
            # refuses the run's next saves. Checked last, as a run may have just begun.
            if run_in_progress():
                raise HTTPException(
                    409, "Nothing was restored: a pipeline run is in progress."
                    " Wait until it has finished, then try again.")
            try:
                _swap_in(new_files, _BACKUP_DIR)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                _swap_in(new_files, Path("."))
    except DatabaseNotReady as exc:
        if "disk is full" in str(exc):
            raise _refusal(str(exc), disk_full=True)
        raise HTTPException(400, f"Nothing was restored: the events in this backup cannot be used. {exc}")
    except OSError as exc:
        raise _refusal(str(exc), disk_full=exc.errno == errno.ENOSPC, in_use=isinstance(exc, PermissionError))


@router.post("/restore")
async def restore_backup(file: UploadFile):
    """Restore from a previously downloaded backup zip."""
    if not file.filename or not file.filename.endswith(".zip"):
        raise HTTPException(400, "Upload must be a .zip file")

    data = await file.read()
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise HTTPException(400, "Invalid zip file")

    names_in_zip = set(zf.namelist())
    to_restore = names_in_zip & _SAFE_FILES
    if not to_restore:
        raise HTTPException(400, "Zip does not contain any recognised data files (.env, config.json, event_agent.db)")

    try:
        contents = {fname: zf.read(fname) for fname in to_restore}
    except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
        raise HTTPException(400, f"Nothing was restored: the zip file is damaged. {exc}")
    except RuntimeError as exc:  # a password, or a compression method Python does not know
        raise HTTPException(
            400, "Nothing was restored: the zip file has a password or an unusual format."
            f" Unpack it, zip the files again without a password, and restore that. {exc}")

    if not _restoring.acquire(blocking=False):
        raise HTTPException(409, "Nothing was restored: another restore is still running. Wait until it has finished.")
    try:
        await _restore_files(contents)

        # Settings come from .env and config.json, so re-read them
        get_settings.cache_clear()

        # The restored settings may name another database
        await get_engine().dispose()
        try:
            await asyncio.to_thread(upgrade_database)
        except DatabaseNotReady as exc:
            raise HTTPException(500, f"The files were restored, but the events cannot be used. {exc}")
    finally:
        _restoring.release()

    return {"ok": True, "restored": sorted(to_restore)}
