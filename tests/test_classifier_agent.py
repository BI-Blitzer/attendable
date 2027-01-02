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


@pytest.mark.parametrize("answer", ["2027-02-10", "2027-02-10T00:00:00", "2027-02-10T00:00:00Z", None])
@pytest.mark.parametrize("zone", ["UTC", "Europe/London", "America/Los_Angeles", None])
async def test_date_without_a_time_is_not_moved_to_another_day(answer, zone):
    """Read as midnight in the event's zone, it would show as the day before or after."""
    data = await _classify({"normalized_start": answer, "timezone": zone}, start_datetime="Feb 10, 2027")
    assert data["start_datetime"] == datetime(2027, 2, 10)  # no zone: stored as local time


async def test_date_found_only_by_the_llm_stays_on_its_day():
    data = await _classify({"normalized_start": "2027-02-10T00:00:00Z", "timezone": "UTC"})
    assert data["start_datetime"] == datetime(2027, 2, 10)


async def test_midnight_is_kept_when_it_is_a_real_time():
    data = await _classify(
        {"normalized_start": "2027-02-10T18:00:00", "normalized_end": "2027-02-11T00:00:00", "timezone": "America/New_York"},
        end_datetime="2027-02-11T00:00:00",
    )
    assert data["end_datetime"] == SIX_PM_EASTERN + timedelta(hours=6)
    # 7 pm in New York, written as UTC
    data = await _classify({}, start_datetime="2027-02-11T00:00:00Z")
    assert data["start_datetime"] == SIX_PM_EASTERN + timedelta(hours=1)


@pytest.mark.parametrize("value", ["0001-01-01", "9999-12-31T23:00:00", "1969-07-20"])
async def test_impossible_years_become_none(value):
    """They cannot be converted to UTC, so the event could not be saved."""
    assert (await _classify({"normalized_start": value}))["start_datetime"] is None


# ---------------------------------------------------------------------------
# Answers that are not clean JSON
# ---------------------------------------------------------------------------

async def _classify_text(text) -> dict:
    agent = ClassifierAgent()
    agent.run = AsyncMock(return_value=text)
    return await agent.classify(RawEvent(source="luma", source_id="1", title="Data Night", url="u", is_virtual=True))


async def test_cut_off_answer_keeps_its_complete_fields():
    data = await _classify_text(
        '```json\n{"event_type": "hybrid", "city": "Newark", "technology_tags": ["SQL"],'
        ' "speakers": [{"name": "A"}, {"na'
    )
    assert (data["event_type"], data["city"], data["technology_tags"]) == ("hybrid", "Newark", ["SQL"])
    assert data["speakers_data"] == []


async def test_number_at_the_cut_is_not_trusted():
    assert (await _classify_text('{"event_type": "hybrid", "cost_amount": 29'))["cost_amount"] is None


async def test_text_around_the_answer_is_ignored():
    data = await _classify_text('Here it is:\n```json\n{"event_type": "hybrid"}\n```\nAnything else?')
    assert data["event_type"] == "hybrid"


@pytest.mark.parametrize("text", ["", "I cannot help with that.", "[]"])
async def test_unreadable_answer_is_not_asked_for_again(text):
    """It was paid for and would be the same next time; an event type marks the event as done."""
    data = await _classify_text(text)
    assert data["event_type"] == "virtual"  # from the site
    assert data["cost_type"] is None
