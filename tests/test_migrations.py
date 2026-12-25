"""Run the real Alembic migrations on a temporary SQLite file."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent


@pytest.fixture
def alembic(tmp_path):
    db = tmp_path / "old.db"
    exe = shutil.which("alembic", path=str(Path(sys.executable).parent)) or "alembic"
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{db.as_posix()}", "TZ": "America/New_York"}

    def run(*args):
        result = subprocess.run([exe, *args], cwd=REPO, env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return db
    return run


def _insert(db, source_id, start, end=None, zone=None, raw=None):
    with sqlite3.connect(db) as con:
        con.execute(
            "INSERT INTO events (id, source, source_id, title, event_url, start_datetime, end_datetime,"
            " timezone, raw_data) VALUES (?, 'luma', ?, 'T', 'u', ?, ?, ?, ?)",
            (source_id.ljust(32, "0"), source_id, start, end, zone, json.dumps(raw)),
        )
    con.close()


def test_existing_event_times_become_utc(alembic):
    db = alembic("upgrade", "0002")
    six_pm, eight_pm = "2027-02-10 18:00:00.000000", "2027-02-10 20:00:00.000000"
    eleven_pm, one_am = "2027-02-10 23:00:00.000000", "2027-02-11 01:00:00.000000"
    eastern = "2027-02-10T18:00:00-05:00"
    rows = {
        # source id: (stored start, stored end, time zone column, raw scraper data)
        "a1": (six_pm, eight_pm, None, {"startDate": eastern}),                             # Eventbrite
        "a2": (eleven_pm, one_am, None, {"event": {"start_at": "2027-02-10T23:00:00.000Z"}}),  # Luma, already UTC
        "a3": (six_pm, eight_pm, None, {"startDt": eastern + "[US/Eastern]"}),              # Meetup
        "a4": ("2027-02-10 15:00:00.000000", None, "America/Los_Angeles", {}),              # zone known
        "a5": (six_pm, eight_pm, None, None),                                               # local time
        # rows copied by scripts/migrate_pg_to_sqlite.py carry an offset
        "a8": ("2027-02-10T23:00:00+00:00", "2027-02-10T20:00:00-05:00", None, None),
        "a6": (None, None, None, {"start_date": None}),
        "a7": (six_pm, None, "Not/AZone", {"start_date": "soon"}),
    }
    for source_id, (start, end, zone, raw) in rows.items():
        _insert(db, source_id, start, end, zone, raw)

    alembic("upgrade", "head")

    with sqlite3.connect(db) as con:
        got = {r[0]: r[1:] for r in con.execute("SELECT source_id, start_datetime, end_datetime FROM events")}
    con.close()
    for source_id in ("a1", "a2", "a3", "a5", "a8"):
        assert got[source_id] == (eleven_pm, one_am), source_id
    assert got["a4"] == (eleven_pm, None)
    assert got["a6"] == (None, None)
    assert got["a7"] == (eleven_pm, None)

