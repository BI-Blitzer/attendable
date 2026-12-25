"""Shared pytest fixtures."""
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from unittest.mock import AsyncMock, patch

# On import LiteLLM downloads its price list and loads a nearby .env, unless told not to.
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
os.environ["LITELLM_MODE"] = "PRODUCTION"

_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


@pytest.fixture(autouse=True)
def isolated_workdir(tmp_path, monkeypatch):
    """Run in an empty folder so a developer's .env or config.json is never read or written."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Fail any test that looks up a real host, even if the code under test hides the error."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    attempts = []
    real_getaddrinfo = socket.getaddrinfo

    def guarded(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name in _LOOPBACK:
            return real_getaddrinfo(host, *args, **kwargs)
        attempts.append(name)
        raise OSError(f"network is blocked in tests: {name}")

    monkeypatch.setattr(socket, "getaddrinfo", guarded)
    yield
    assert not attempts, f"test tried to reach the network: {attempts}"


@pytest.fixture(autouse=True)
async def no_tenacity_sleep():
    """Patch asyncio.sleep so tenacity retry waits are instant in all tests."""
    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        mock_sleep.return_value = None
        yield


@pytest.fixture(autouse=True)
def no_rate_limiter_sleep():
    """Patch time.sleep so geopy RateLimiter delays are instant in all tests."""
    with patch("time.sleep", return_value=None):
        yield


@pytest.fixture
async def db(tmp_path):
    """Session factory for an empty SQLite database, the app's default database type."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from event_agent.db.models import Base

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def alembic(tmp_path):
    """Run Alembic on a temporary SQLite file, on a computer in New York."""
    db = tmp_path / "old.db"
    exe = shutil.which("alembic", path=str(Path(sys.executable).parent)) or "alembic"
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{db.as_posix()}", "TZ": "America/New_York"}

    def run(*args):
        result = subprocess.run([exe, *args], cwd=Path(__file__).parent.parent, env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        run.log = result.stderr
        return db
    return run


@pytest.fixture
async def app_db(tmp_path, monkeypatch):
    """Point the app itself at the file the `alembic` fixture uses."""
    from event_agent.config.settings import get_settings
    from event_agent.db import engine

    path = tmp_path / "old.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path.as_posix()}")
    monkeypatch.setenv("TZ", "America/New_York")
    monkeypatch.setattr(engine, "_engine", None)
    monkeypatch.setattr(engine, "_session_factory", None)
    get_settings.cache_clear()
    yield path
    if engine._engine is not None:
        await engine._engine.dispose()
    get_settings.cache_clear()
