"""Unit tests for the LocationAgent radius filter and geocoding."""
import pytest
from unittest.mock import MagicMock, patch

from event_agent.scrapers.base import RawEvent


@pytest.fixture(autouse=True)
def patch_settings(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/test")
    monkeypatch.setenv("CENTER_ZIP", "10001")
    from event_agent.config.settings import get_settings
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _make_event(location_text: str | None = None, is_virtual: bool | None = None) -> RawEvent:
    return RawEvent(
        source="eventbrite",
        source_id="test-1",
        title="Test Event",
        url="https://example.com/event",
        location_text=location_text,
        is_virtual=is_virtual,
    )


# Fixed coordinates for known test locations
_COORDS = {
    "10001, USA": (40.7128, -74.0060),                                      # Midtown Manhattan (center)
    "New York Convention Center, New York, NY": (40.7549, -74.0020),        # ~3 mi
    "Los Angeles Convention Center, Los Angeles, CA": (34.0401, -118.2695), # ~2700 mi
}


def _mock_rate_limited_geocode(text: str, **_):
    coords = _COORDS.get(text)
    if coords:
        loc = MagicMock()
        loc.latitude, loc.longitude = coords
        return loc
    return None


@pytest.fixture
def location_agent():
    import event_agent.agents.location_agent as la_module
    la_module._geocode.cache_clear()
    la_module._zip_centroid.cache_clear()

    with patch.object(la_module, "_rate_limited_geocode", side_effect=_mock_rate_limited_geocode):
        from event_agent.agents.location_agent import LocationAgent
        agent = LocationAgent()
        yield agent

    la_module._geocode.cache_clear()
    la_module._zip_centroid.cache_clear()


def test_virtual_event_passes_through(location_agent):
    result = location_agent.process(_make_event(is_virtual=True))
    assert result is not None
    assert result["distance_miles"] is None


def test_nearby_event_passes_filter(location_agent):
    result = location_agent.process(_make_event(
        location_text="New York Convention Center, New York, NY",
        is_virtual=False,
    ))
    assert result is not None
    assert result["distance_miles"] is not None
    assert result["distance_miles"] < 120


def test_far_event_filtered_out(location_agent):
    result = location_agent.process(_make_event(
        location_text="Los Angeles Convention Center, Los Angeles, CA",
        is_virtual=False,
    ))
    assert result is None


def test_online_location_text_passes(location_agent):
    result = location_agent.process(_make_event(location_text="Online"))
    assert result is not None


def test_no_location_passes(location_agent):
    result = location_agent.process(_make_event(location_text=None))
    assert result is not None


# ---------------------------------------------------------------------------
# Unknown venues, geocoder outages and the configured center
# ---------------------------------------------------------------------------

def _unknown_venue(city, state) -> RawEvent:
    evt = _make_event(location_text=f"The Back Room, {city}, {state}", is_virtual=False)
    evt.city, evt.state = city, state
    return evt


def test_unknown_venue_is_placed_by_its_city(location_agent, monkeypatch):
    """Nominatim rarely knows venue names; the city is enough to judge distance."""
    monkeypatch.setitem(_COORDS, "Los Angeles, CA", (34.05, -118.24))
    monkeypatch.setitem(_COORDS, "Newark, NJ", (40.7357, -74.1724))
    assert location_agent.process(_unknown_venue("Los Angeles", "CA")) is None
    near = location_agent.process(_unknown_venue("Newark", "NJ"))
    assert near is not None and 5 < near["distance_miles"] < 15


def test_unknown_place_is_kept_without_distance(location_agent):
    result = location_agent.process(_unknown_venue("Nowhere", "ZZ"))
    assert result == {"latitude": None, "longitude": None, "distance_miles": None}


def test_geocoder_outage_is_not_remembered(location_agent):
    """A failed lookup must be tried again later instead of disabling the filter until restart."""
    import event_agent.agents.location_agent as la_module
    from geopy.exc import GeocoderTimedOut

    far = _make_event(location_text="Los Angeles Convention Center, Los Angeles, CA", is_virtual=False)
    with patch.object(la_module, "_rate_limited_geocode", side_effect=GeocoderTimedOut("slow")):
        assert location_agent.process(far)["distance_miles"] is None  # kept, distance unknown
    assert location_agent.process(far) is None  # geocoder is back → filtered out


def test_lookups_stop_for_the_run_after_repeated_failures(location_agent):
    """Each failed lookup waits 10 seconds or more, so an outage could add an hour to a run."""
    import event_agent.agents.location_agent as la_module
    from geopy.exc import GeocoderServiceError

    known = _make_event(location_text="New York Convention Center, New York, NY", is_virtual=False)
    assert location_agent.process(known)["distance_miles"]
    with patch.object(la_module, "_rate_limited_geocode", side_effect=GeocoderServiceError("down")) as lookup:
        for i in range(30):
            result = location_agent.process(_unknown_venue(f"City {i}", "NY"))
            assert result == {"latitude": None, "longitude": None, "distance_miles": None}
            assert location_agent.process(known)["distance_miles"]  # remembered, needs no lookup
    assert lookup.call_count == 3

    with patch.object(la_module, "_rate_limited_geocode", side_effect=_mock_rate_limited_geocode) as lookup:
        la_module.LocationAgent().process(_unknown_venue("Newark", "NJ"))  # the next run tries again
    assert lookup.call_count > 0


def test_rate_limiter_reports_outages_instead_of_hiding_them():
    """swallow_exceptions=True would turn an outage into 'place not found', which is cached."""
    import event_agent.agents.location_agent as la_module
    assert la_module._rate_limited_geocode.swallow_exceptions is False


def test_center_lat_lon_overrides_zip(monkeypatch):
    from event_agent.agents.location_agent import LocationAgent
    from event_agent.config.settings import get_settings
    monkeypatch.setenv("CENTER_LAT", "41.8781")
    monkeypatch.setenv("CENTER_LON", "-87.6298")
    get_settings.cache_clear()
    assert LocationAgent()._center == (41.8781, -87.6298)


def test_radius_boundary(location_agent):
    nyc_pa = _make_event(location_text="New York Convention Center, New York, NY", is_virtual=False)
    distance = location_agent.process(nyc_pa)["distance_miles"]
    location_agent._radius_miles = distance - 0.1
    assert location_agent.process(nyc_pa) is None
    location_agent._radius_miles = distance + 0.1
    assert location_agent.process(nyc_pa) is not None
