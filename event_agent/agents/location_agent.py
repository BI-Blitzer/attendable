"""Location agent — geocodes events and filters by radius."""
from __future__ import annotations

import logging
from functools import lru_cache

from geopy.distance import geodesic
from geopy.exc import GeocoderServiceError
from geopy.extra.rate_limiter import RateLimiter
from geopy.geocoders import Nominatim

from event_agent.config.settings import Settings, get_settings
from event_agent.scrapers.base import RawEvent

logger = logging.getLogger(__name__)

_geolocator = Nominatim(user_agent="event-agent/1.0", timeout=10)

# Nominatim ToS: max 1 request/second. RateLimiter enforces the delay between
# actual network calls; lru_cache ensures cached results skip the limiter entirely.
# Errors are raised, not swallowed, so an outage is never cached as "place not found".
_rate_limited_geocode = RateLimiter(
    _geolocator.geocode,
    min_delay_seconds=1.1,
    error_wait_seconds=5.0,
    max_retries=2,
    swallow_exceptions=False,
)


# A failed lookup takes 10 to 40 seconds with its retries. After this many in a row the geocoder
# counts as down until the next run; places already looked up still come from the cache.
_MAX_FAILURES = 3
_failures = 0


@lru_cache(maxsize=512)
def _geocode(location_text: str) -> tuple[float, float] | None:
    global _failures
    if _failures >= _MAX_FAILURES:
        raise GeocoderServiceError("not tried, the geocoder is down")
    try:
        loc = _rate_limited_geocode(location_text)
    except Exception as exc:
        _failures += 1
        logger.warning("Geocoder error for %r: %s", location_text, exc)
        if _failures == _MAX_FAILURES:
            logger.warning("Geocoder failed %d times in a row; events in this run may lack a distance", _failures)
        raise
    _failures = 0
    return (loc.latitude, loc.longitude) if loc else None


@lru_cache(maxsize=4)
def _zip_centroid(zip_code: str) -> tuple[float, float] | None:
    return _geocode(f"{zip_code}, USA")


def center_point(settings: Settings) -> tuple[float, float] | None:
    """The user's location: explicit lat/lon if set, else the middle of their ZIP code."""
    if settings.center_lat is not None and settings.center_lon is not None:
        return settings.center_lat, settings.center_lon
    try:
        return _zip_centroid(settings.center_zip)
    except Exception as exc:
        logger.warning("Geocoder error for ZIP %s: %s", settings.center_zip, exc)
        return None


class LocationAgent:
    def __init__(self):
        global _failures
        _failures = 0  # a new run tries again
        settings = get_settings()
        self._center_zip = settings.center_zip
        self._radius_miles = settings.radius_miles
        self._center = center_point(settings)

    def process(self, raw_event: RawEvent) -> dict | None:
        """
        Returns a dict with geocoding fields to merge into the event record,
        or None if the event is out of range (and not virtual).
        """
        if raw_event.is_virtual:
            return {"latitude": None, "longitude": None, "distance_miles": None}

        if not raw_event.location_text or raw_event.location_text.lower() == "online":
            return {"latitude": None, "longitude": None, "distance_miles": None}

        try:
            coords = _geocode(raw_event.location_text)
            if coords is None and raw_event.city and raw_event.state:
                # Venue names are often unknown to the geocoder; the city is close enough
                coords = _geocode(f"{raw_event.city}, {raw_event.state}")
        except Exception:  # already logged
            coords = None
        if coords is None:
            logger.debug("Could not geocode %r — keeping event", raw_event.location_text)
            return {"latitude": None, "longitude": None, "distance_miles": None}

        if self._center is None:
            logger.warning("Center ZIP %s could not be geocoded", self._center_zip)
            return {"latitude": coords[0], "longitude": coords[1], "distance_miles": None}

        distance = geodesic(self._center, coords).miles
        if distance > self._radius_miles:
            logger.debug(
                "Event %r is %.1f miles away (limit %d) — filtered out",
                raw_event.title, distance, self._radius_miles,
            )
            return None

        return {
            "latitude": coords[0],
            "longitude": coords[1],
            "distance_miles": round(distance, 2),
        }
