"""Nothing may read or write a database that migration 0003 has not converted: every time would be wrong."""
import io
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
from event_agent.db.schema import DatabaseNotReady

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


async def test_restoring_an_old_backup_updates_it(old_db, monkeypatch):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.write(old_db, "event_agent.db")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///event_agent.db")
    get_settings.cache_clear()
    assert not Path("event_agent.db").exists()
    async with _client(create_app()) as client:
        resp = await client.post("/backup/restore", files={"file": ("b.zip", buffer.getvalue())})
        assert resp.status_code == 200, resp.text
        assert await _starts(client) == [SIX_PM_IN_NEW_YORK]
