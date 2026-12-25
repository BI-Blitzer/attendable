"""Keep the database at the version this code expects.

An older database holds event times in another form, so using it would show and save wrong times.
"""
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

REVISION = "0003"  # the newest file in alembic/versions
_ALEMBIC_INI = Path(__file__).parents[2] / "alembic.ini"


class DatabaseNotReady(RuntimeError):
    """The database could not be brought to REVISION, so nothing may read or write it."""


def upgrade_database(url: str | None = None) -> None:
    """Create or update the tables, by default in the app's database. Raises DatabaseNotReady if that fails."""
    # Not "python -m alembic": the alembic/ folder of this project would be found first
    exe = shutil.which("alembic", path=str(Path(sys.executable).parent)) or "alembic"
    try:
        result = subprocess.run(
            [exe, "-c", str(_ALEMBIC_INI), "upgrade", "head"],
            capture_output=True, text=True, errors="replace", timeout=600,
            env={**os.environ, "DATABASE_URL": url} if url else None,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DatabaseNotReady(f"The database could not be updated, and was left as it was: {exc}") from exc
    if result.returncode != 0:
        raise DatabaseNotReady(
            f"The database could not be updated, and was left as it was:\n{result.stderr.strip()}"
        )
    for line in result.stderr.splitlines():
        if line.startswith("WARN"):
            logger.warning("Database update: %s", line.partition("] ")[2] or line)
    logger.info("DB schema up to date")


def check_revision(dbapi_connection, _record) -> None:
    """SQLAlchemy "connect" hook: refuse a database that was not updated."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("SELECT version_num FROM alembic_version")
        found = [row[0] for row in cursor.fetchall()]
    except Exception:  # each driver has its own error for a missing table
        found = []
    finally:
        cursor.close()
        dbapi_connection.rollback()
    if found != [REVISION]:
        dbapi_connection.close()
        raise DatabaseNotReady(
            f"The database is at version {', '.join(found) or 'none'}, but this version of Attendable"
            f" needs {REVISION}. Run: uv run python main.py db init"
        )
