"""Settings saved from the UI (config.json) must reach the pipeline, not just the settings panel."""
import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from event_agent.api.main import create_app
from event_agent.config.settings import get_settings


@pytest.fixture(autouse=True)
def fresh_settings(monkeypatch):
    for name in ("CENTER_ZIP", "RADIUS_MILES", "CENTER_LAT", "CENTER_LON", "LLM_MODEL", "LLM_API_BASE"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
async def client():
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_patched_location_reaches_pipeline_settings(client):
    get_settings()  # the server has already read and cached its settings
    resp = await client.patch("/config", json={"center_zip": "60601", "radius_miles": 40})
    assert resp.status_code == 200
    assert get_settings().center_zip == "60601"
    assert get_settings().radius_miles == 40


async def test_patched_sources_and_keywords_reach_discovery(client):
    from event_agent.agents.discovery_agent import DiscoveryAgent

    await client.patch("/config", json={"enabled_sources": ["luma"], "search_keywords": ["data"]})
    agent = DiscoveryAgent()
    assert [s.source_name for s in agent._scrapers] == ["luma"]
    assert agent._keywords == ["data"]


async def test_wizard_config_reaches_pipeline_settings(client):
    get_settings()
    resp = await client.post("/setup/", json={"config_vars": {"center_zip": "94103"}})
    assert resp.status_code == 200
    assert get_settings().center_zip == "94103"


async def test_clearing_lat_lon_removes_the_override(client):
    """The settings panel sends null when the user empties the lat/lon boxes."""
    await client.patch("/config", json={"center_lat": 41.0, "center_lon": -87.0})
    await client.patch("/config", json={"center_zip": "10001", "center_lat": None, "center_lon": None})
    assert get_settings().center_lat is None
    assert get_settings().center_lon is None


@pytest.fixture
def restore_env(monkeypatch):
    """Saving these settings writes to os.environ; undo that after the test."""
    for name in ("LLM_MODEL", "LLM_API_BASE", "SEARXNG_URL"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


def test_old_config_file_does_not_change_the_model_in_use(restore_env):
    """Earlier versions saved a copy in config.json that runs ignored; it can be years out of date."""
    Path(".env").write_text("LLM_MODEL=mistral/mistral-small-latest\n")
    Path("config.json").write_text(json.dumps({
        "llm_model": "gpt-4o", "llm_api_base": "http://old:1234/v1", "searxng_url": "http://old", "center_zip": "60601",
    }))
    settings = get_settings()
    assert (settings.llm_model, settings.llm_api_base) == ("mistral/mistral-small-latest", "")
    assert settings.searxng_url == ""
    assert settings.center_zip == "60601"


async def test_settings_panel_shows_the_model_in_use(client, restore_env):
    Path("config.json").write_text(json.dumps({"llm_model": "gpt-4o"}))
    assert (await client.get("/config")).json()["llm_model"] == get_settings().llm_model == "claude-sonnet-4-6"


async def test_newest_llm_choice_wins(client, restore_env):
    """The settings panel sends PATCH /config, the wizard POST /setup/."""
    await client.patch("/config", json={"llm_model": "ollama/llama3", "llm_api_base": "http://localhost:11434"})
    assert (get_settings().llm_model, get_settings().llm_api_base) == ("ollama/llama3", "http://localhost:11434")
    await client.post("/setup/", json={"env_vars": {"LLM_MODEL": "gpt-4o"}, "config_vars": {"searxng_url": "http://sx"}})
    assert (get_settings().llm_model, get_settings().searxng_url) == ("gpt-4o", "http://sx")
    assert (await client.get("/config")).json()["llm_model"] == "gpt-4o"
    assert "gpt-4o" in Path(".env").read_text()


def test_one_bad_value_does_not_discard_the_rest():
    Path("config.json").write_text(json.dumps({"radius_miles": None, "center_zip": "60601"}))
    assert get_settings().radius_miles == 120
    assert get_settings().center_zip == "60601"


def test_unreadable_config_file_is_ignored():
    Path("config.json").write_text("{not json")
    assert get_settings().center_zip == "10001"


def test_config_file_cannot_change_other_settings():
    default = get_settings().database_url
    get_settings.cache_clear()
    Path("config.json").write_text(json.dumps({"database_url": "sqlite:///other.db"}))
    assert get_settings().database_url == default


# ---------------------------------------------------------------------------
# Example .env files
# ---------------------------------------------------------------------------

REPO = Path(__file__).parent.parent
KEYS = ("anthropic_api_key", "openai_api_key", "gemini_api_key", "brave_api_key", "serp_api_key", "searxng_url")


@pytest.mark.parametrize("name", [".env.example", ".env.local.example"])
def test_example_env_file_sets_no_keys(name, monkeypatch):
    for key in KEYS:
        monkeypatch.delenv(key.upper(), raising=False)
    Path(".env").write_text((REPO / name).read_text(encoding="utf-8"), encoding="utf-8")
    settings = get_settings()
    assert {key: getattr(settings, key) for key in KEYS} == {key: "" for key in KEYS}


def test_comment_after_an_empty_value_is_not_a_key(monkeypatch):
    """Anyone who copied the old .env.example still has lines like this."""
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    Path(".env").write_text("BRAVE_API_KEY=           # Brave Search, free tier\n")
    assert get_settings().brave_api_key == ""
