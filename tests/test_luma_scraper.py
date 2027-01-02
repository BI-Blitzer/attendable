"""Unit tests for the Luma scraper (api2.luma.com direct API)."""
import re

import pytest
from pytest_httpx import HTTPXMock

from event_agent.config.settings import get_settings
from event_agent.scrapers.luma import LumaScraper, LUMA_WEB_BASE


BOOTSTRAP_RESPONSE = {
    "places": [
        {
            "place": {
                "api_id": "discplace-nyc",
                "slug": "nyc",
                "name": "New York",
                "coordinate": {"latitude": 40.7128, "longitude": -74.0060},  # ~0 mi from NYC center
            }
        },
        {
            "place": {
                "api_id": "discplace-la",
                "slug": "los-angeles",
                "name": "Los Angeles",
                "coordinate": {"latitude": 34.0522, "longitude": -118.2437},  # ~2700 mi away
            }
        },
    ]
}

PAGINATED_EVENTS_PAGE1 = {
    "entries": [
        {
            "event": {
                "api_id": "evt-001",
                "name": "NJ AI Summit",
                "start_at": "2026-06-10T14:00:00.000Z",
                "end_at": "2026-06-10T18:00:00.000Z",
                "location_type": "offline",
                "url": "nj-ai-summit",
                "geo_address_info": {
                    "full_address": "100 Main St, Newark, NJ 07102, USA",
                    "city_state": "Newark, NJ",
                },
            }
        },
        {
            "event": {
                "api_id": "evt-002",
                "name": "NYC Virtual Data Meetup",
                "start_at": "2026-07-01T18:00:00.000Z",
                "end_at": "2026-07-01T20:00:00.000Z",
                "location_type": "online",
                "url": "nyc-virtual-data-meetup",
                "geo_address_info": {},
            }
        },
    ],
    "has_more": True,
    "next_cursor": "cursor-abc",
}

PAGINATED_EVENTS_PAGE2 = {
    "entries": [
        {
            "event": {
                "api_id": "evt-003",
                "name": "Philly BI Conference",
                "start_at": "2026-08-15T09:00:00.000Z",
                "end_at": "2026-08-15T17:00:00.000Z",
                "location_type": "offline",
                "url": "philly-bi-conference",
                "geo_address_info": {
                    "full_address": "200 Convention Ave, Philadelphia, PA 19103",
                },
            }
        }
    ],
    "has_more": False,
    "next_cursor": None,
}


@pytest.fixture(autouse=True)
def patch_settings(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/test")
    monkeypatch.setenv("CENTER_LAT", "40.7128")
    monkeypatch.setenv("CENTER_LON", "-74.0060")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_fetch_filters_distant_places(httpx_mock: HTTPXMock):
    """Only NYC (49 mi) should be used; LA (2700 mi) should be skipped."""
    httpx_mock.add_response(json=BOOTSTRAP_RESPONSE)   # bootstrap
    httpx_mock.add_response(json={**PAGINATED_EVENTS_PAGE1, "has_more": False})  # NYC events

    scraper = LumaScraper()
    events = await scraper.fetch(["technology"])

    assert len(events) == 2  # only NYC events, LA was filtered


@pytest.mark.asyncio
async def test_physical_event_parsed(httpx_mock: HTTPXMock):
    httpx_mock.add_response(json=BOOTSTRAP_RESPONSE)
    httpx_mock.add_response(json={**PAGINATED_EVENTS_PAGE1, "has_more": False})

    scraper = LumaScraper()
    events = await scraper.fetch(["technology"])
    evt = events[0]

    assert evt.source == "luma"
    assert evt.source_id == "evt-001"
    assert evt.title == "NJ AI Summit"
    assert evt.is_virtual is False
    assert evt.location_text == "100 Main St, Newark, NJ 07102, USA"
    assert evt.url == f"{LUMA_WEB_BASE}/e/nj-ai-summit"
    assert evt.start_datetime == "2026-06-10T14:00:00.000Z"


@pytest.mark.asyncio
async def test_virtual_event_parsed(httpx_mock: HTTPXMock):
    httpx_mock.add_response(json=BOOTSTRAP_RESPONSE)
    httpx_mock.add_response(json={**PAGINATED_EVENTS_PAGE1, "has_more": False})

    scraper = LumaScraper()
    events = await scraper.fetch(["technology"])
    evt = events[1]

    assert evt.source_id == "evt-002"
    assert evt.is_virtual is True
    assert evt.location_text == "Online"


@pytest.mark.asyncio
async def test_pagination_followed(httpx_mock: HTTPXMock):
    """Scraper should follow has_more/next_cursor to fetch all pages."""
    httpx_mock.add_response(json=BOOTSTRAP_RESPONSE)        # bootstrap
    httpx_mock.add_response(json=PAGINATED_EVENTS_PAGE1)     # page 1 (has_more=True)
    httpx_mock.add_response(json=PAGINATED_EVENTS_PAGE2)     # page 2 (has_more=False)

    scraper = LumaScraper()
    events = await scraper.fetch(["technology"])

    assert len(events) == 3
    ids = {e.source_id for e in events}
    assert ids == {"evt-001", "evt-002", "evt-003"}


@pytest.mark.asyncio
async def test_dedup_across_places(httpx_mock: HTTPXMock):
    """Same event returned by two places should only appear once."""
    two_places = {
        "places": [
            {"place": {"api_id": "discplace-nyc", "slug": "nyc", "coordinate": {"latitude": 40.71, "longitude": -74.01}}},
            {"place": {"api_id": "discplace-phi", "slug": "philly", "coordinate": {"latitude": 39.95, "longitude": -75.17}}},
        ]
    }
    single_event = {"entries": [PAGINATED_EVENTS_PAGE1["entries"][0]], "has_more": False}

    httpx_mock.add_response(json=two_places)    # bootstrap
    httpx_mock.add_response(json=single_event)  # NYC: evt-001
    httpx_mock.add_response(json=single_event)  # Philly: evt-001 again

    scraper = LumaScraper()
    events = await scraper.fetch(["technology"])

    assert len(events) == 1


# ---------------------------------------------------------------------------
# Request details: what is asked for, and where
# ---------------------------------------------------------------------------

def _place(api_id, lat, lon):
    return {"place": {"api_id": api_id, "slug": api_id, "coordinate": {"latitude": lat, "longitude": lon}}}


CHICAGO = _place("discplace-chi", 41.8781, -87.6298)
NYC = _place("discplace-nyc", 40.7128, -74.0060)
EMPTY = {"entries": [], "has_more": False}


def _event_requests(httpx_mock):
    return [r for r in httpx_mock.get_requests() if r.url.path.endswith("get-paginated-events")]


async def test_uses_configured_location_not_new_york(httpx_mock: HTTPXMock, monkeypatch):
    monkeypatch.setenv("CENTER_LAT", "41.88")
    monkeypatch.setenv("CENTER_LON", "-87.63")
    get_settings.cache_clear()
    httpx_mock.add_response(json={"places": [NYC, CHICAGO]})
    httpx_mock.add_response(json=EMPTY)

    await LumaScraper().fetch([])

    [request] = _event_requests(httpx_mock)
    assert request.url.params["latitude"] == "41.8781"
    assert request.url.params["longitude"] == "-87.6298"


async def test_asks_for_the_tech_category_in_the_form_luma_honours(httpx_mock: HTTPXMock):
    """Checked 2026-12-25: Luma ignores category_api_id, and ignores slug when a place id is sent."""
    httpx_mock.add_response(json={"places": [NYC]})
    httpx_mock.add_response(json=EMPTY)

    await LumaScraper().fetch([])

    params = _event_requests(httpx_mock)[0].url.params
    assert params["slug"] == "tech"
    assert "discover_place_api_id" not in params


async def test_searches_around_the_user_when_no_luma_city_is_near(httpx_mock: HTTPXMock, monkeypatch):
    monkeypatch.setenv("CENTER_LAT", "46.87")
    monkeypatch.setenv("CENTER_LON", "-113.99")
    get_settings.cache_clear()
    httpx_mock.add_response(json={"places": [NYC, CHICAGO]})
    httpx_mock.add_response(json=EMPTY)

    await LumaScraper().fetch([])

    params = _event_requests(httpx_mock)[0].url.params
    assert (params["latitude"], params["longitude"]) == ("46.87", "-113.99")


async def test_place_list_failure_still_searches_around_the_user(httpx_mock: HTTPXMock):
    httpx_mock.add_response(url=re.compile(".*bootstrap-page.*"), status_code=500, is_reusable=True)
    httpx_mock.add_response(url=re.compile(".*get-paginated-events.*"), json={**PAGINATED_EVENTS_PAGE1, "has_more": False})

    events = await LumaScraper().fetch([])
    assert len(events) == 2


async def test_unknown_user_location_returns_nothing(httpx_mock: HTTPXMock, monkeypatch):
    monkeypatch.setattr("event_agent.scrapers.luma.center_point", lambda settings: None)
    assert await LumaScraper().fetch([]) == []


async def test_repeated_cursor_does_not_loop_forever(httpx_mock: HTTPXMock):
    httpx_mock.add_response(json={"places": [NYC]})
    for _ in range(2):
        httpx_mock.add_response(json=PAGINATED_EVENTS_PAGE1)  # has_more with the same cursor twice

    events = await LumaScraper().fetch([])
    assert len(events) == 2


async def test_failed_page_keeps_earlier_pages(httpx_mock: HTTPXMock):
    httpx_mock.add_response(json={"places": [NYC]})
    httpx_mock.add_response(json=PAGINATED_EVENTS_PAGE1)
    for _ in range(3):  # tenacity makes three attempts
        httpx_mock.add_response(status_code=503)

    events = await LumaScraper().fetch([])
    assert [e.source_id for e in events] == ["evt-001", "evt-002"]


async def test_hidden_address_uses_city_not_host_note(httpx_mock: HTTPXMock):
    """Guests-only events have no full_address; the description is a free-text note from the host."""
    hidden = {"event": {
        "api_id": "evt-9", "name": "Founders Dinner", "url": "abc", "location_type": "offline",
        "geo_address_info": {"mode": "obfuscated", "city_state": "Jersey City, New Jersey",
                             "city": "Jersey City", "region_short": "NJ",
                             "description": "Ring the bell twice, then take the stairs"},
    }}
    httpx_mock.add_response(json={"places": [NYC]})
    httpx_mock.add_response(json={"entries": [hidden], "has_more": False})

    [event] = await LumaScraper().fetch([])
    assert event.location_text == "Jersey City, New Jersey"
    assert (event.city, event.state) == ("Jersey City", "NJ")
