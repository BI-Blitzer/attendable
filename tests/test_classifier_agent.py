"""ClassifierAgent: merging the LLM answer with what the scraper already knows."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from event_agent.agents.classifier_agent import ClassifierAgent
from event_agent.scrapers.base import RawEvent

SIX_PM_EASTERN = datetime(2027, 2, 10, 18, 0, tzinfo=timezone(timedelta(hours=-5)))


async def _classify(answer, **raw) -> dict:
    agent = ClassifierAgent()
    agent.run = AsyncMock(side_effect=answer if isinstance(answer, Exception) else [json.dumps(answer)])
    event = {"source": "luma", "source_id": "1", "title": "Data Night", "url": "https://example.com", **raw}
    return await agent.classify(RawEvent(**event))


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

async def test_scraped_time_with_offset_beats_the_llm():
    """LLMs often drop the offset; the site's own exact time is the better source."""
    data = await _classify({"normalized_start": "2027-02-10T18:00:00"}, start_datetime="2027-02-10T18:00:00-05:00")
    assert data["start_datetime"] == SIX_PM_EASTERN


async def test_time_without_offset_uses_the_event_time_zone():
    data = await _classify({"normalized_start": "2027-02-10T18:00:00", "timezone": "America/New_York"})
    assert data["start_datetime"] == SIX_PM_EASTERN


async def test_java_style_zone_suffix_is_understood():
    data = await _classify({}, start_datetime="2027-02-10T18:00:00-05:00[US/Eastern]")
    assert data["start_datetime"] == SIX_PM_EASTERN


@pytest.mark.parametrize("value", [None, "", "to be announced", 20270210])
async def test_unusable_dates_become_none(value):
    data = await _classify({"normalized_start": value, "timezone": "Not/AZone"})
    assert data["start_datetime"] is None
