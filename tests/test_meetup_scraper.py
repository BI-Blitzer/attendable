"""Unit tests for the Meetup scraper. The browser is mocked, so the in-page script itself is not run."""
import json
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest

from event_agent.config.settings import get_settings
from event_agent.scrapers.meetup import MeetupScraper, _distance_bucket, _parse_city_state

ITEM = {
    "id": "300000001",
    "title": "SQL Night",
    "url": "https://www.meetup.com/data-club/events/300000001/",
    "startDt": "2027-02-10T18:00:00-05:00[US/Eastern]",
    "locationText": "Town Hall, Newark, NJ",
    "groupName": "Data Club",
}
EVENT_URL = "https://www.meetup.com/data-club/events/300000002/"


@pytest.fixture(autouse=True)
def patch_settings(monkeypatch):
    monkeypatch.setenv("CENTER_ZIP", "07102")
    monkeypatch.setenv("RADIUS_MILES", "25")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _fetch(evaluate_results: list, keywords: list[str]):
    """Run fetch() with a fake browser page; returns (events, page)."""
    page = AsyncMock()
    page.evaluate = AsyncMock(side_effect=evaluate_results)
    browser = AsyncMock()
    browser.new_context.return_value.new_page.return_value = page
    pw = MagicMock()
    pw.chromium.launch = AsyncMock(return_value=browser)
    manager = AsyncMock()
    manager.__aenter__.return_value = pw
    manager.__aexit__.return_value = False
    with patch("playwright.async_api.async_playwright", return_value=manager):
        return await MeetupScraper().fetch(keywords), page


async def test_card_becomes_event():
    [event], page = await _fetch([[ITEM]], ["data & AI"])
    assert (event.source, event.source_id, event.title) == ("meetup", "300000001", "SQL Night")
    assert (event.city, event.state) == ("Newark", "NJ")
    query = parse_qs(urlparse(page.goto.call_args.args[0]).query)
    assert query["keywords"] == ["data & AI"]
    assert query["location"] == ["07102"]
    assert query["distance"] == ["twentyFiveMiles"]


async def test_same_event_for_two_keywords_is_returned_once():
    events, _ = await _fetch([[ITEM], [ITEM]], ["sql", "data"])
    assert len(events) == 1


async def test_failure_on_one_keyword_keeps_the_others():
    events, _ = await _fetch([RuntimeError("Execution context was destroyed"), [ITEM]], ["first", "second"])
    assert [e.title for e in events] == ["SQL Night"]


@pytest.mark.parametrize("location, text, virtual", [
    ([{"@type": "Place", "name": "Town Hall", "address": "Newark, NJ"}], "Town Hall, Newark, NJ", False),
    ({"@type": "VirtualLocation", "url": "https://example.com"}, "Online", True),
], ids=["list-and-string-address", "online"])
async def test_event_page_fallback(httpx_mock, location, text, virtual):
    data = {"@type": "Event", "name": "AI Talk", "startDate": "2027-02-11T18:00:00-05:00", "location": location}
    httpx_mock.add_response(text=f'<script type="application/ld+json">{json.dumps([data])}</script>')
    [event], _ = await _fetch([[], [EVENT_URL]], ["ai"])
    assert event.title == "AI Talk"
    assert event.source_id == "300000002"
    assert event.location_text == text
    assert event.is_virtual is virtual


@pytest.mark.parametrize("miles, bucket", [
    (10, "tenMiles"), (11, "twentyFiveMiles"), (50, "fiftyMiles"), (120, "hundredMiles"),
])
def test_distance_bucket(miles, bucket):
    assert _distance_bucket(miles) == bucket


@pytest.mark.parametrize("text, expected", [
    ("Town Hall, 1 Main St, Newark, NJ 07102", ("Newark", "NJ")),
    ("Newark", (None, None)),
    ("", (None, None)),
])
def test_parse_city_state(text, expected):
    assert _parse_city_state(text) == expected
