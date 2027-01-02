"""Unit tests for the web search scraper. Search pages and LLM answers are made up."""
import json
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest

from event_agent.config.settings import get_settings
from event_agent.scrapers import web_search
from event_agent.scrapers.web_search import WebSearchScraper

EVENT = {"title": "Data Summit", "url": "https://example.com/summit", "description": "Talks",
         "start_date": "2027-03-01", "location": "Newark, NJ", "is_virtual": False}


@pytest.fixture(autouse=True)
def patch_settings(monkeypatch):
    for name in ("BRAVE_API_KEY", "SERP_API_KEY", "SEARXNG_URL"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("VENDOR_VIRTUAL_KEYWORDS", "[]")
    monkeypatch.setattr(web_search, "_search_years", lambda: ["2027"])
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def llm(monkeypatch):
    """Queue LLM answers: a string is returned as text, an exception is raised."""
    answers = []

    async def acompletion(**kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=answer))])

    monkeypatch.setattr(web_search.litellm, "acompletion", acompletion)
    return answers


@pytest.fixture
def one_result(monkeypatch):
    async def search(self, http, query):
        return [{"title": "Data Summit", "link": "https://example.com/summit", "snippet": ""}]
    monkeypatch.setattr(WebSearchScraper, "_search", search)


async def test_llm_failure_on_one_keyword_keeps_the_others(llm, one_result):
    llm += [json.dumps([EVENT]), RuntimeError("rate limited"),
            json.dumps([{**EVENT, "url": "https://example.com/other"}])]
    events = await WebSearchScraper().fetch(["a", "b", "c"])
    assert [e.url for e in events] == ["https://example.com/summit", "https://example.com/other"]


async def test_same_link_for_two_keywords_is_returned_once(llm, one_result):
    llm += [json.dumps([EVENT]), json.dumps([EVENT])]
    assert len(await WebSearchScraper().fetch(["a", "b"])) == 1


@pytest.mark.parametrize("answer, titles", [
    (f"```json\n{json.dumps([EVENT])}\n```", ["Data Summit"]),
    ("Sorry, I found nothing.", []),
    (json.dumps(["text", None, {**EVENT, "title": None}, {**EVENT, "url": None}, EVENT]), ["Data Summit"]),
    (json.dumps({"events": []}), []),
], ids=["fenced", "not-json", "bad-items", "not-a-list"])
async def test_llm_answers(llm, one_result, answer, titles):
    llm.append(answer)
    assert [e.title for e in await WebSearchScraper().fetch(["a"])] == titles


async def test_vendor_keywords_are_always_virtual(llm, one_result, monkeypatch):
    monkeypatch.setenv("VENDOR_VIRTUAL_KEYWORDS", '["Qlik webinar"]')
    get_settings.cache_clear()
    llm.append(json.dumps([EVENT]))
    [event] = await WebSearchScraper().fetch([])
    assert event.is_virtual is True


def _ddg_page(*hrefs) -> str:
    return "".join(f'<div class="result"><a class="result__a" href="{h}">Title</a></div>' for h in hrefs)


async def test_duckduckgo_redirect_links_are_unwrapped(httpx_mock):
    target = "https://example.com/summit?id=1&lang=en"
    httpx_mock.add_response(text=_ddg_page(
        f"//duckduckgo.com/l/?uddg={quote(target, safe='')}&amp;rut=abc123",
        "https://example.com/plain",
        "https://duckduckgo.com/y.js?ad_domain=ads.example",
    ))
    async with httpx.AsyncClient() as http:
        results = await WebSearchScraper()._search_ddg(http, "data")
    assert [r["link"] for r in results] == [target, "https://example.com/plain"]


async def test_duckduckgo_bot_check_is_reported(httpx_mock, caplog):
    httpx_mock.add_response(status_code=202, text="<p>Unfortunately, bots use DuckDuckGo too.</p>")
    async with httpx.AsyncClient() as http:
        assert await WebSearchScraper()._search_ddg(http, "data") == []
    assert "bot check" in caplog.text


@pytest.mark.parametrize("url", [
    "http://localhost:8080", "http://localhost:8080/", "http://localhost:8080/search",
])
async def test_searxng_accepts_base_or_search_url(httpx_mock, monkeypatch, url):
    """The setup wizard suggests the base URL; .env.example shows the /search URL."""
    monkeypatch.setenv("SEARXNG_URL", url)
    get_settings.cache_clear()
    httpx_mock.add_response(
        url="http://localhost:8080/search?q=data&format=json",
        json={"results": [{"title": "T", "url": "https://example.com", "content": "S"}]},
    )
    async with httpx.AsyncClient() as http:
        results = await WebSearchScraper()._search_searxng(http, "data")
    assert results == [{"title": "T", "link": "https://example.com", "snippet": "S"}]


async def test_failed_paid_search_falls_back_to_duckduckgo(httpx_mock, monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "test-key")
    get_settings.cache_clear()
    for _ in range(3):  # tenacity makes three attempts
        httpx_mock.add_response(method="GET", status_code=429)
    httpx_mock.add_response(method="POST", text=_ddg_page("https://example.com/a"))
    async with httpx.AsyncClient() as http:
        results = await WebSearchScraper()._search(http, "data")
    assert [r["link"] for r in results] == ["https://example.com/a"]


@pytest.mark.parametrize("url", ["http://localhost:8080", "http://localhost:8080/search"])
async def test_searxng_connection_test_uses_the_same_address(httpx_mock, url):
    from event_agent.api.routes.setup import TestSearchPayload as Payload, test_search_connection as check
    httpx_mock.add_response(url="http://localhost:8080/search?q=tech+conference&format=json", json={})
    assert await check(Payload(provider="searxng", url=url)) == {"ok": True}
