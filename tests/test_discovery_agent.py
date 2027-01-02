"""DiscoveryAgent: which keywords scrapers get, and what happens when one scraper fails."""
import json
from unittest.mock import patch

import pytest

from event_agent.agents import discovery_agent
from event_agent.agents.discovery_agent import DiscoveryAgent
from event_agent.config.settings import get_settings
from event_agent.scrapers.base import BaseScraper, RawEvent


@pytest.fixture(autouse=True)
def patch_settings(monkeypatch):
    monkeypatch.setenv("ENABLED_SOURCES", json.dumps(["broken", "working"]))
    monkeypatch.setenv("SEARCH_KEYWORDS", json.dumps(["data conference", "AI"]))
    monkeypatch.setenv("USER_KEYWORDS", json.dumps(["qlik"]))
    monkeypatch.setenv("USER_INTEREST_TAGS", json.dumps(["databricks", "ai"]))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class Working(BaseScraper):
    source_name = "working"

    async def fetch(self, keywords):
        self.keywords = keywords
        return [RawEvent(source="luma", source_id="1", title="Data Night", url="https://example.com/1")]


class Broken(BaseScraper):
    source_name = "broken"

    async def fetch(self, keywords):
        raise RuntimeError("page layout changed")


class BrokenAtStart(Broken):
    def __init__(self):
        raise RuntimeError("bad setting")


def _agent(broken=Broken) -> DiscoveryAgent:
    with patch.dict(discovery_agent.SCRAPER_REGISTRY, {"broken": broken, "working": Working}, clear=True):
        return DiscoveryAgent()


@pytest.mark.parametrize("callback", [None, lambda msg: None], ids=["cli", "ui"])
async def test_one_failing_scraper_does_not_stop_the_others(callback):
    events = await _agent().fetch_all(progress_callback=callback)
    assert [e.title for e in events] == ["Data Night"]


async def test_scraper_that_cannot_start_does_not_stop_the_others():
    events = await _agent(BrokenAtStart).fetch_all()
    assert [e.title for e in events] == ["Data Night"]


async def test_user_keywords_and_interest_tags_are_searched_once_each():
    agent = _agent()
    await agent.fetch_all()
    assert agent._scrapers[-1].keywords == ["data conference", "AI", "qlik", "databricks"]


def test_only_the_first_interest_tags_are_searched(monkeypatch, caplog):
    """Each term is a search on every site, and up to two paid LLM calls."""
    monkeypatch.setenv("USER_INTEREST_TAGS", json.dumps([f"tag {i}" for i in range(60)]))
    get_settings.cache_clear()
    assert _agent()._keywords == ["data conference", "AI", "qlik"] + [f"tag {i}" for i in range(10)]
    assert "tag 10" in caplog.text and "tag 59" in caplog.text
