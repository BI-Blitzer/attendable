"""Read schema.org event data (JSON-LD) from an event page."""
from __future__ import annotations

import json

from bs4 import BeautifulSoup


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _is_event(data) -> bool:
    if not isinstance(data, dict) or len(str(data.get("name") or "")) < 4:
        return False
    return any(str(t).endswith("Event") or t == "Festival" for t in _as_list(data.get("@type")))


def find_event(html: str) -> dict | None:
    """Return the first named schema.org event in the page, or None."""
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            blocks = _as_list(json.loads(script.string or ""))
        except ValueError:
            continue
        for block in blocks:
            nested = _as_list(block.get("@graph")) if isinstance(block, dict) else []
            for data in [block, *nested]:
                if _is_event(data):
                    return data
    return None


def event_fields(data: dict) -> dict:
    """Turn a schema.org event into RawEvent fields. Location may be an object, a list or a string."""
    places = [p for p in _as_list(data.get("location")) if p]
    physical = [p for p in places if not (isinstance(p, dict) and p.get("@type") == "VirtualLocation")]
    online = "OnlineEventAttendanceMode" in str(data.get("eventAttendanceMode")) or bool(places and not physical)

    city = state = None
    parts: list = []
    if online:
        parts = ["Online"]
    elif physical and isinstance(physical[0], dict):
        address = physical[0].get("address") or {}
        if isinstance(address, dict):
            city, state = address.get("addressLocality"), address.get("addressRegion")
            parts = [physical[0].get("name"), city, state]
        else:
            parts = [physical[0].get("name"), str(address)]
    elif physical:
        parts = [str(physical[0])]

    return {
        "title": data["name"],
        "description": data.get("description"),
        "start_datetime": data.get("startDate"),
        "end_datetime": data.get("endDate"),
        "location_text": ", ".join(p for p in parts if p) or None,
        "is_virtual": online,
        "city": city,
        "state": state,
    }
