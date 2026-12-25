"""Classifier agent — uses Claude to extract structured metadata from raw events."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime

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
  "sponsors": [{{"name": "<string>", "website": "<url or null>", "linkedin_url": "<url or null>"}}],
  "speakers": [{{"name": "<string>", "title": "<string or null>", "company": "<string or null>", "linkedin_url": "<url or null>", "role": "<string or null>"}}],
  "industry_tags": ["<tag>"],
  "technology_tags": ["<tag>"],
  "cost_type": "free" | "paid",
  "cost_amount": <number or null>
}}

Return only the JSON object, no explanation."""


class ClassifierAgent(BaseAgent):
    def __init__(self):
        super().__init__(SYSTEM_PROMPT)

    async def classify(self, raw_event: RawEvent) -> dict:
        """
        Send the raw event to Claude and return the extracted classification dict.
        On failure event_type stays None, so the next run classifies the event again.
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
            # Strip markdown fences
            text = text.strip()
            if text.startswith("```"):
                parts = text.split("```")
                text = parts[1] if len(parts) > 1 else text
                if text.startswith("json"):
                    text = text[4:]
            classification = json.loads(text)
            if not isinstance(classification, dict):
                raise ValueError("expected a JSON object")
        except Exception as exc:
            logger.error("Classifier failed for event %r: %s", raw_event.title, exc)
            classification = {}

        return self._to_event_data(raw_event, classification)

    def _to_event_data(self, raw_event: RawEvent, cls: dict) -> dict:
        """Merge classifier output with the raw event into a flat event dict."""
        zone = cls.get("timezone")
        start_dt = self._best_dt(raw_event.start_datetime, cls.get("normalized_start"), zone)
        end_dt = self._best_dt(raw_event.end_datetime, cls.get("normalized_end"), zone)

        # Determine event_type
        event_type = cls.get("event_type")
        if event_type not in ("virtual", "physical", "hybrid"):
            event_type = "virtual" if raw_event.is_virtual else "physical"
        if not cls:
            event_type = None  # classification failed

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
    def _best_dt(scraped: str | None, from_llm: str | None, zone: str | None) -> datetime | None:
        """Prefer the site's own time when it is exact (has an offset); LLMs tend to drop the offset."""
        exact = parse_dt(scraped)
        if exact and exact.tzinfo:
            return exact
        dt = parse_dt(from_llm) or exact
        if dt and dt.tzinfo is None and zone:
            dt = dt.replace(tzinfo=tz.gettz(str(zone)))  # unknown zone → stays without one
        return dt


def _items(value, kind: type) -> list:
    """The LLM may answer null or mix in other types; keep only what storage can use."""
    return [v for v in value if isinstance(v, kind)] if isinstance(value, list) else []


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return dtparser.parse(re.sub(r"\[[^\]]*\]$", "", value))  # drop Java's "[US/Eastern]" suffix
    except (TypeError, ValueError, OverflowError):
        return None
