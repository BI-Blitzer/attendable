"""Backup / restore API routes."""
from __future__ import annotations

import asyncio
import io
import logging
import os
import sqlite3
import tempfile
import zipfile
import zlib
from contextlib import closing
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, UploadFile
from fastapi.responses import StreamingResponse

from event_agent.config.settings import get_settings
from event_agent.db.engine import get_engine
from event_agent.db.schema import DatabaseNotReady, upgrade_database

router = APIRouter(prefix="/backup", tags=["backup"])

logger = logging.getLogger(__name__)

_DB_FILE = "event_agent.db"
_SAFE_FILES = {".env", "config.json", _DB_FILE}
_BACKUP_DIR = Path("backups")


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


def _swap_in(new: Path) -> None:
    """Make `new` the database and keep the previous one in backups/. If that fails, undo it."""
    kept = _BACKUP_DIR / f"event_agent_before_restore_{datetime.now():%Y%m%d_%H%M%S}.db"
    # SQLite's side files belong to the previous database and would damage the new one
    moves = [(Path(f"{_DB_FILE}{s}"), Path(f"{kept}{s}")) for s in ("", "-journal", "-wal", "-shm")]
    done = []
    try:
        for src, dst in [*moves, (new, Path(_DB_FILE))]:
            if src.exists():
                os.replace(src, dst)
                done.append((src, dst))
    except OSError:
        for src, dst in reversed(done):
            os.replace(dst, src)
        raise
    if kept.exists():
        logger.info("The previous database was kept as %s", kept)


async def _restore_database(content: bytes) -> None:
    """Replace the database only once a copy of the new one is known to work."""
    _BACKUP_DIR.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=_BACKUP_DIR, ignore_cleanup_errors=True) as tmp:
        new = _BACKUP_DIR / Path(tmp).name / _DB_FILE
        new.write_bytes(content)
        try:
            await asyncio.to_thread(_check_and_upgrade, new)
        except DatabaseNotReady as exc:
            raise HTTPException(400, f"Nothing was restored: the events in this backup cannot be used. {exc}")
        # Open connections still point at the previous file
        await get_engine().dispose()
        try:
            _swap_in(new)
        except OSError as exc:
            raise HTTPException(500, f"Nothing was restored: the current database could not be replaced. {exc}")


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

    # First, because it is the one that can be refused
    if _DB_FILE in contents:
        await _restore_database(contents.pop(_DB_FILE))
    for fname, content in contents.items():
        Path(fname).write_bytes(content)

    # Settings come from .env and config.json, so re-read them
    get_settings.cache_clear()

    # The restored settings may name another database
    await get_engine().dispose()
    try:
        await asyncio.to_thread(upgrade_database)
    except DatabaseNotReady as exc:
        raise HTTPException(500, f"The files were restored, but the events cannot be used. {exc}")

    return {"ok": True, "restored": sorted(to_restore)}
