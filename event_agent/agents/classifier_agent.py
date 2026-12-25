"""Classifier agent — uses Claude to extract structured metadata from raw events."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, time

from dateutil import parser as dtparser
from dateutil import tz

from event_agent.agents.base import BaseAgent
from event_agent.scrapers.base import RawEvent

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are an expert event data analyst. You extract structured metadata from raw event records.
Always return valid JSON. Be concise and accurate. If a field cannot be determined, use null."""

EXTRACTION_PROMPT = """Extract structured event metadata from the following raw event data.

Raw event:
{raw_json}

Return a JSON object with exactly these fields:
{{
  "normalized_start": "<ISO 8601 datetime or null>",
  "normalized_end": "<ISO 8601 datetime or null>",
  "event_type": "virtual" | "physical" | "hybrid",
  "timezone": "<IANA timezone string or null>",
  "venue_name": "<string or null>",
  "address": "<street address or null>",
  "city": "<string or null>",
  "state": "<string or null>",
  "zip_code": "<string or null>",
  "country": "<string or null>",
  "organizer": {{"name": "<string>", "website": "<url or null>", "linkedin_url": "<url or null>"}} | null,
  "industry_tags": ["<tag>"],
  "technology_tags": ["<tag>"],
  "cost_type": "free" | "paid",
  "cost_amount": <number or null>,
  "sponsors": [{{"name": "<string>", "website": "<url or null>", "linkedin_url": "<url or null>"}}],
  "speakers": [{{"name": "<string>", "title": "<string or null>", "company": "<string or null>", "linkedin_url": "<url or null>", "role": "<string or null>"}}]
}}

Return only the JSON object, no explanation."""


class ClassifierAgent(BaseAgent):
    def __init__(self):
        super().__init__(SYSTEM_PROMPT)

    async def classify(self, raw_event: RawEvent) -> dict:
        """
        Send the raw event to Claude and return the extracted classification dict.
        If the LLM cannot be reached, event_type stays None, so the next run tries again. An answer
        that arrived is final even if it is unusable: asking again would cost the same every run.
        """
        # Build a clean dict to send — avoid sending huge raw_data blobs
        event_dict = {
            "title": raw_event.title,
            "description": raw_event.description,
            "start_datetime": raw_event.start_datetime,
            "end_datetime": raw_event.end_datetime,
            "location_text": raw_event.location_text,
            "is_virtual": raw_event.is_virtual,
            "url": raw_event.url,
            "source": raw_event.source,
        }

        prompt = EXTRACTION_PROMPT.format(raw_json=json.dumps(event_dict, indent=2))

        try:
            text = await self.run(prompt, max_tokens=1024)
        except Exception as exc:
            logger.error("Classifier failed for event %r: %s", raw_event.title, exc)
            return {**self._to_event_data(raw_event, {}), "event_type": None}

        classification = read_fields(text)
        if not classification:
            logger.warning("Unusable LLM answer for event %r; saved with the site's details only", raw_event.title)
        return self._to_event_data(raw_event, classification)

    def _to_event_data(self, raw_event: RawEvent, cls: dict) -> dict:
        """Merge classifier output with the raw event into a flat event dict."""
        zone = cls.get("timezone")
        start_dt = self._best_dt(raw_event.start_datetime, cls.get("normalized_start"), zone)
        # Midnight means "time unknown", except at the end of an event with a known start time
        timed = start_dt is not None and (start_dt.tzinfo is not None or start_dt.time() != time())
        end_dt = self._best_dt(raw_event.end_datetime, cls.get("normalized_end"), zone, midnight_is_a_time=timed)

        # Determine event_type
        event_type = cls.get("event_type")
        if event_type not in ("virtual", "physical", "hybrid"):
            event_type = "virtual" if raw_event.is_virtual else "physical"

        cost_type = cls.get("cost_type")
        if cost_type not in ("free", "paid"):
            cost_type = None

        cost_amount = cls.get("cost_amount")
        if cost_amount is not None:
            try:
                cost_amount = float(cost_amount)
            except (TypeError, ValueError):
                cost_amount = None

        return {
            "source": raw_event.source,
            "source_id": raw_event.source_id,
            "title": raw_event.title,
            "description": raw_event.description,
            "event_type": event_type,
            "start_datetime": start_dt,
            "end_datetime": end_dt,
            "timezone": cls.get("timezone"),
            "venue_name": cls.get("venue_name"),
            "address": cls.get("address"),
            "city": cls.get("city") or raw_event.city,
            "state": cls.get("state") or raw_event.state,
            "zip_code": cls.get("zip_code"),
            "country": cls.get("country"),
            "registration_url": None,
            "event_url": raw_event.url,
            "cost_type": cost_type,
            "cost_amount": cost_amount,
            "organizer_data": next(iter(_items([cls.get("organizer")], dict)), None),
            "sponsors_data": _items(cls.get("sponsors"), dict),
            "speakers_data": _items(cls.get("speakers"), dict),
            "industry_tags": _items(cls.get("industry_tags"), str),
            "technology_tags": _items(cls.get("technology_tags"), str),
            "raw_data": raw_event.raw_data,
        }

    @staticmethod
    def _best_dt(
        scraped: str | None, from_llm: str | None, zone: str | None, midnight_is_a_time: bool = False
    ) -> datetime | None:
        """Prefer the site's own time when it is exact (has an offset); LLMs tend to drop the offset.

        Only a date: midnight without a zone, which is stored as local time, so the day stays the same.
        """
        exact = parse_dt(scraped)
        if exact and exact.tzinfo:
            return exact
        dt = parse_dt(from_llm) or exact
        if dt and dt.time() == time() and not midnight_is_a_time:
            if dt.tzinfo is None or not scraped or _is_only_a_date(scraped):
                return dt.replace(tzinfo=None)
        if dt and dt.tzinfo is None and zone:
            dt = dt.replace(tzinfo=tz.gettz(str(zone)))  # unknown zone → stays without one
        return dt


def read_fields(text: str) -> dict:
    """Read the top-level fields of a JSON object, up to where the text breaks off or stops being JSON."""
    fields: dict = {}
    position = text.find("{") + 1
    decoder = json.JSONDecoder()
    while position and (key := re.compile(r'[\s,]*"(\w+)"\s*:\s*').match(text, position)):
        try:
            value, position = decoder.raw_decode(text, key.end())
        except ValueError:
            break
        if position < len(text):  # a number at the very end may be missing digits
            fields[key[1]] = value
    return fields


def _items(value, kind: type) -> list:
    """The LLM may answer null or mix in other types; keep only what storage can use."""
    return [v for v in value if isinstance(v, kind)] if isinstance(value, list) else []


def parse_dt(value: str | None, default: datetime | None = None) -> datetime | None:
    if not value:
        return None
    try:
        dt = dtparser.parse(re.sub(r"\[[^\]]*\]$", "", value), default=default)  # drop Java's "[US/Eastern]" suffix
    except (TypeError, ValueError, OverflowError):
        return None
    return dt if 1970 < dt.year < 3000 else None  # other years are mistakes, and cannot always be converted


def _is_only_a_date(value: str | None) -> bool:
    """True if a text such as "Feb 10, 2027" names no time: the hour then comes from the default."""
    one, two = (parse_dt(value, default=datetime(2000, 1, 1, hour)) for hour in (1, 2))
    return one is not None and one != two
