"""Lu.ma scraper — uses api2.luma.com (no auth required, no Playwright needed)."""
from __future__ import annotations

import asyncio
import logging

import httpx
from geopy.distance import geodesic
from tenacity import retry, stop_after_attempt, wait_exponential

from event_agent.agents.location_agent import center_point
from event_agent.config.settings import get_settings
from event_agent.scrapers.base import BaseScraper, RawEvent

logger = logging.getLogger(__name__)

API_BASE = "https://api2.luma.com"
LUMA_WEB_BASE = "https://lu.ma"

# Luma category slugs (luma.com/tech). The API honours `slug` only together with
# latitude/longitude: it ignores category_api_id, and a place id makes it ignore the slug.
RELEVANT_CATEGORIES = ["tech"]

# Bootstrap page is keyed to a place; NYC is a stable well-known ID
_BOOTSTRAP_ANCHOR = "discplace-Izx1rQVSh8njYpP"


class LumaScraper(BaseScraper):
    source_name = "luma"

    def __init__(self):
        self._settings = get_settings()
        self._radius_miles = self._settings.radius_miles

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
    async def _get(self, client: httpx.AsyncClient, path: str, params: dict) -> dict:
        r = await client.get(
            f"{API_BASE}{path}",
            params=params,
            headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"},
            timeout=20,
        )
        r.raise_for_status()
        return r.json()

    # ------------------------------------------------------------------
    # Find nearby Luma "places" (cities)
    # ------------------------------------------------------------------

    async def _nearby_points(
        self, client: httpx.AsyncClient, center: tuple[float, float]
    ) -> list[tuple[float, float]]:
        """Coordinates of Luma cities within radius_miles, or the center itself if there are none."""
        try:
            data = await self._get(
                client, "/discover/bootstrap-page",
                {"featured_place_api_id": _BOOTSTRAP_ANCHOR},
            )
        except Exception as exc:
            logger.warning("Luma: city list failed, searching around the center only: %s", exc)
            return [center]
        points = []
        for entry in data.get("places", []):
            place = entry.get("place", {})
            coord = place.get("coordinate") or {}
            lat, lon = coord.get("latitude"), coord.get("longitude")
            if lat is None or lon is None:
                continue
            dist = geodesic(center, (lat, lon)).miles
            if dist <= self._radius_miles:
                points.append((lat, lon))
                logger.debug("Luma place %s is %.0f mi away", place.get("slug"), dist)
        return points or [center]

    # ------------------------------------------------------------------
    # Fetch events around one point, for one category
    # ------------------------------------------------------------------

    async def _fetch_events_near(
        self,
        client: httpx.AsyncClient,
        point: tuple[float, float],
        category: str,
    ) -> list[dict]:
        entries: list[dict] = []
        cursor = None
        while True:
            params: dict = {
                "slug": category,
                "latitude": point[0],
                "longitude": point[1],
                "pagination_limit": 50,
            }
            if cursor:
                params["pagination_cursor"] = cursor

            try:
                data = await self._get(client, "/discover/get-paginated-events", params)
            except Exception as exc:
                logger.warning("Luma paginated-events error (%s, %s): %s", point, category, exc)
                break

            entries.extend(data.get("entries", []))

            next_cursor = data.get("next_cursor")
            if not data.get("has_more") or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor

        return entries

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    async def fetch(self, keywords: list[str]) -> list[RawEvent]:
        # keywords are ignored — we use category + location filtering instead
        results: list[RawEvent] = []
        seen_ids: set[str] = set()

        center = await asyncio.to_thread(center_point, self._settings)
        if center is None:
            logger.warning("Luma: could not locate ZIP %s — skipping", self._settings.center_zip)
            return []

        async with httpx.AsyncClient() as client:
            points = await self._nearby_points(client, center)
            logger.info("Luma: searching around %d point(s)", len(points))

            for point in points:
                for category in RELEVANT_CATEGORIES:
                    entries = await self._fetch_events_near(client, point, category)
                    for entry in entries:
                        event = entry.get("event", {})
                        eid = event.get("api_id", "")
                        if not eid or eid in seen_ids:
                            continue
                        seen_ids.add(eid)
                        results.append(self._parse(event, entry))

        logger.info("Luma: fetched %d raw events", len(results))
        return results

    # ------------------------------------------------------------------
    # Parsing
    # ------------------------------------------------------------------

    def _parse(self, event: dict, entry: dict) -> RawEvent:
        geo = event.get("geo_address_info") or {}
        # full_address is missing for guests-only events; `description` is a note from the host
        location_text = geo.get("full_address") or geo.get("city_state")
        is_online = event.get("location_type") == "online"

        # Parse city/state directly from structured field (e.g. "Newark, NJ")
        city = state = None
        city_state = geo.get("city_state", "") or ""
        if city_state and "," in city_state:
            parts = city_state.split(",", 1)
            city, state = parts[0].strip(), geo.get("region_short") or parts[1].strip()

        return RawEvent(
            source=self.source_name,
            source_id=event["api_id"],
            title=event.get("name", ""),
            description=event.get("description_short") or event.get("description"),
            start_datetime=event.get("start_at"),
            end_datetime=event.get("end_at"),
            location_text="Online" if is_online else location_text,
            is_virtual=is_online,
            city=None if is_online else city,
            state=None if is_online else state,
            url=f"{LUMA_WEB_BASE}/e/{event.get('url', event['api_id'])}",
            raw_data=entry,
        )
