"""Nothing may read or write a database that migration 0003 has not converted: every time would be wrong."""
import asyncio
import errno
import io
import os
import sqlite3
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner
from httpx import ASGITransport, AsyncClient

from event_agent.agents.crew import AgentCrew
from event_agent.api.main import create_app, lifespan
from event_agent.config.settings import get_settings
from event_agent.db.schema import DatabaseNotReady, upgrade_database

SIX_PM_IN_NEW_YORK = datetime.fromisoformat("2027-02-10T23:00:00Z")


def _insert(db, source_id, start):
    with sqlite3.connect(db) as con:
        con.execute(
            "INSERT INTO events (id, source, source_id, title, event_url, start_datetime) VALUES (?, 'luma', ?, 'T', 'u', ?)",
            (source_id.ljust(32, "0"), source_id, start),
        )
    con.close()


@pytest.fixture
def old_db(alembic, app_db):
    """A database from the previous version with one event at 18:00."""
    alembic("upgrade", "0002")
    _insert(app_db, "a1", "2027-02-10 18:00:00.000000")
    return app_db


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _starts(client) -> list:
    starts = [e["start_datetime"] for e in (await client.get("/events")).json()]
    return [s and datetime.fromisoformat(s) for s in starts]


async def test_server_start_updates_the_database_despite_an_impossible_date(old_db, caplog):
    _insert(old_db, "a2", "0001-01-01 00:00:00.000000")
    app = create_app()
    async with lifespan(app), _client(app) as client:
        assert await _starts(client) == [None, SIX_PM_IN_NEW_YORK]
    assert "0001-01-01" in caplog.text


async def test_server_does_not_start_if_the_update_fails(old_db):
    with sqlite3.connect(old_db) as con:
        con.execute("UPDATE alembic_version SET version_num = 'unknown'")
    con.close()
    with pytest.raises(DatabaseNotReady):
        async with lifespan(create_app()):
            pass


async def test_requests_and_runs_refuse_an_old_database(old_db):
    async with _client(create_app()) as client:
        with pytest.raises(DatabaseNotReady, match="db init"):
            await client.get("/events")
    with patch("event_agent.agents.crew.DiscoveryAgent") as discovery, patch("event_agent.agents.crew.LocationAgent"):
        with pytest.raises(DatabaseNotReady):
            await AgentCrew(get_settings()).run()
    discovery.assert_not_called()  # so no search or LLM call was paid for


def test_cli_run_updates_the_database_first(old_db):
    import main

    def version(*_args, **_kwargs):
        with sqlite3.connect(old_db) as con:
            seen.append(con.execute("SELECT version_num FROM alembic_version").fetchone()[0])
        con.close()
        return {}

    seen = []
    with patch("event_agent.agents.crew.AgentCrew") as crew:
        crew.return_value.run = AsyncMock(side_effect=version)
        result = CliRunner().invoke(main.cli, ["run"])
    assert (result.exit_code, seen) == (0, ["0003"]), result.output


async def _restore(client, files: dict[str, bytes], damage=lambda data: data):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return await client.post("/backup/restore", files={"file": ("b.zip", damage(buffer.getvalue()))})


@pytest.fixture
def default_db(old_db, monkeypatch):
    """The app uses event_agent.db, as it does by default; old_db is only the source of a backup."""
    path = Path("event_agent.db")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    get_settings.cache_clear()
    monkeypatch.setattr("event_agent.api.routes.events._run_results", {})  # other tests leave runs unfinished
    return path


async def test_restoring_an_old_backup_updates_it(old_db, default_db):
    assert not default_db.exists()
    async with _client(create_app()) as client:
        resp = await _restore(client, {"event_agent.db": old_db.read_bytes()})
        assert resp.status_code == 200, resp.text
        assert await _starts(client) == [SIX_PM_IN_NEW_YORK]
    assert list(Path("backups").iterdir()) == []


async def test_restoring_a_backup_keeps_the_previous_database(old_db, default_db):
    upgrade_database()
    _insert(default_db, "b1", "2027-05-01 12:00:00.000000")
    before = default_db.read_bytes()
    async with _client(create_app()) as client:
        assert len(await _starts(client)) == 1  # so a connection to the previous file is open
        resp = await _restore(client, {"event_agent.db": old_db.read_bytes(), "config.json": b"{}"})
        assert resp.json() == {"ok": True, "restored": ["config.json", "event_agent.db"]}
        assert await _starts(client) == [SIX_PM_IN_NEW_YORK]
    [kept] = Path("backups").iterdir()
    assert kept.read_bytes() == before


def _other_database(statement):
    path = Path("other.db")
    with sqlite3.connect(path) as con:
        con.execute(statement)
    con.close()
    return path.read_bytes()


@pytest.mark.parametrize("damaged", [
    lambda good: b"",
    lambda good: b"not a database" * 200,
    lambda good: good[:len(good) // 2],
    lambda good: _other_database("CREATE TABLE notes (id INTEGER)"),
    # an events table that cannot be updated
    lambda good: _other_database("CREATE TABLE events (id INTEGER)"),
], ids=["empty", "junk", "cut off", "other program", "cannot be updated"])
async def test_a_damaged_backup_changes_nothing(old_db, default_db, damaged):
    upgrade_database()
    _insert(default_db, "b1", "2027-02-10 23:00:00.000000")
    before = default_db.read_bytes()
    async with _client(create_app()) as client:
        resp = await _restore(client, {"config.json": b"{}", "event_agent.db": damaged(old_db.read_bytes())})
        assert resp.status_code == 400, resp.text
        assert "othing was restored" in resp.json()["detail"]
        assert await _starts(client) == [SIX_PM_IN_NEW_YORK]
    assert default_db.read_bytes() == before
    assert not Path("config.json").exists()
    assert list(Path("backups").iterdir()) == []
    upgrade_database()  # the next start works


async def test_a_zip_with_a_damaged_file_changes_nothing(old_db, default_db):
    upgrade_database()
    before = default_db.read_bytes()
    async with _client(create_app()) as client:
        resp = await _restore(
            client, {"config.json": b"{}", "event_agent.db": old_db.read_bytes()},
            damage=lambda data: data.replace(b"SQLite format 3", b"SQLite format X"),
        )
    assert resp.status_code == 400, resp.text
    assert default_db.read_bytes() == before
    assert not Path("config.json").exists()


async def test_the_database_is_put_back_if_the_swap_fails(old_db, default_db):
    upgrade_database()
    before = default_db.read_bytes()
    real_replace = os.replace

    def replace(src, dst):
        if Path(dst) == default_db and "before_restore" not in str(src):
            raise PermissionError("in use")
        real_replace(src, dst)

    async with _client(create_app()) as client:
        with patch("os.replace", replace):
            resp = await _restore(client, {"event_agent.db": old_db.read_bytes()})
    assert resp.status_code == 500 and "othing was restored" in resp.json()["detail"]
    assert "pipeline run is in progress, wait" in resp.json()["detail"]  # Windows: a run holds the file open
    assert default_db.read_bytes() == before


def _kept_ids(folder="backups") -> set:
    """The events in the databases that restores have kept."""
    ids = set()
    for path in Path(folder).glob("event_agent_before_restore_*.db"):
        with sqlite3.connect(path) as con:
            ids |= {row[0] for row in con.execute("SELECT source_id FROM events")}
        con.close()
    return ids


@pytest.fixture
def my_db(default_db):
    upgrade_database()
    _insert(default_db, "mine", "2027-05-01 12:00:00.000000")
    return default_db


async def test_two_restores_at_once_keep_the_original(old_db, my_db):
    files = {"event_agent.db": old_db.read_bytes()}
    async with _client(create_app()) as client:
        both = await asyncio.gather(_restore(client, files), _restore(client, files))
        assert sorted(r.status_code for r in both) == [200, 409], [r.text for r in both]
        assert (await _restore(client, files)).status_code == 200  # the next one is allowed again
    assert "mine" in _kept_ids()


async def test_two_restores_in_one_second_keep_both_databases(old_db, my_db):
    with patch("event_agent.api.routes.backup.datetime") as clock:
        clock.now.return_value = datetime(2027, 1, 1)
        async with _client(create_app()) as client:
            for _ in range(2):
                assert (await _restore(client, {"event_agent.db": old_db.read_bytes()})).status_code == 200
    assert _kept_ids() == {"mine", "a1"}


@pytest.mark.parametrize("full_at", ["event_agent.db", ".env", "update"])
async def test_a_full_disk_changes_nothing_and_says_so(old_db, my_db, full_at):
    before = my_db.read_bytes()
    Path(".env").write_text("ZIP=1")
    real_write = Path.write_bytes

    def write(path, data):
        if path.name == full_at:
            real_write(path, data[:1])
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(path, data)

    def update(_url=None):
        raise DatabaseNotReady("sqlite3.OperationalError: database or disk is full")

    async with _client(create_app()) as client:
        with patch.object(Path, "write_bytes", write), patch(
            "event_agent.api.routes.backup.upgrade_database", update if full_at == "update" else upgrade_database
        ):
            resp = await _restore(client, {"event_agent.db": old_db.read_bytes(), ".env": b"ZIP=2"})
    assert resp.status_code == 500 and "free some space" in resp.json()["detail"], resp.text
    assert (my_db.read_bytes(), Path(".env").read_text()) == (before, "ZIP=1")
    assert not list(Path(".").glob(".restore_*"))


async def test_no_restore_during_a_run(old_db, my_db):
    before = my_db.read_bytes()
    files = {"event_agent.db": old_db.read_bytes(), "config.json": b"{}"}
    runs = {"r1": {"status": "running", "summary": None}}
    async with _client(create_app()) as client:
        with patch("event_agent.api.routes.events._run_results", runs):
            resp = await _restore(client, files)
            assert resp.status_code == 409 and "Wait until it has finished" in resp.json()["detail"]
            assert my_db.read_bytes() == before and not Path("config.json").exists()
            runs["r1"] = {"status": "complete", "summary": {}}
            assert (await _restore(client, files)).status_code == 200


async def test_a_zip_with_a_password_is_refused(old_db, my_db):
    def lock(data):
        data = bytearray(data)
        data[6] |= 1  # the "encrypted" flag, in the file header and in the zip directory
        data[data.find(b"PK\x01\x02") + 8] |= 1
        return bytes(data)

    async with _client(create_app()) as client:
        resp = await _restore(client, {"event_agent.db": old_db.read_bytes()}, damage=lock)
    assert resp.status_code == 400 and "without a password" in resp.json()["detail"]


async def test_restore_works_with_backups_on_another_drive(old_db, my_db):
    real_replace = os.replace

    def replace(src, dst):
        if ("backups" in Path(src).parts) != ("backups" in Path(dst).parts):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_replace(src, dst)

    async with _client(create_app()) as client:
        with patch("os.replace", replace):
            resp = await _restore(client, {"event_agent.db": old_db.read_bytes()})
        assert resp.status_code == 200, resp.text
        assert await _starts(client) == [SIX_PM_IN_NEW_YORK]
    assert _kept_ids(".") == {"mine"}  # beside the database instead


async def test_restored_settings_stay_private(default_db):
    Path(".env").write_text("ZIP=1")
    Path(".env").chmod(0o600)
    async with _client(create_app()) as client:
        assert (await _restore(client, {".env": b"ZIP=2"})).status_code == 200
    assert Path(".env").read_text() == "ZIP=2"
    assert Path(".env").stat().st_mode & 0o777 == 0o600
