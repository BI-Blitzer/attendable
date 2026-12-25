"""AgentCrew with a real SQLite database; only the scrapers, geocoder and LLM are fake."""
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from event_agent.agents.crew import AgentCrew
from event_agent.config.settings import get_settings
from event_agent.db.models import Event
from event_agent.scrapers.base import RawEvent

GOOD = {"event_type": "physical", "cost_type": "paid", "industry_tags": ["Finance"], "technology_tags": ["SQL"]}


def _raw(source_id, **fields) -> RawEvent:
    return RawEvent(**{
        "source": "luma", "source_id": source_id, "title": f"Event {source_id}",
        "url": f"https://example.com/{source_id}", "start_datetime": "2027-02-10T23:00:00Z", **fields,
    })


@pytest.fixture
def run(db, monkeypatch):
    """Run the pipeline for some raw events; `llm` maps a title to an answer or an exception."""
    monkeypatch.setenv("CENTER_LAT", "40.7")
    monkeypatch.setenv("CENTER_LON", "-74.0")
    get_settings.cache_clear()

    async def _run(raw_events, llm):
        async def answer(self, prompt, max_tokens=0):
            title = next(t for t in llm if f'"{t}"' in prompt)
            if isinstance(llm[title], Exception):
                raise llm[title]
            return json.dumps(llm[title])

        with (
            patch("event_agent.agents.crew.DiscoveryAgent") as discovery,
            patch("event_agent.agents.crew.get_session_factory", return_value=db),
            patch("event_agent.agents.classifier_agent.ClassifierAgent.run", answer),
        ):
            discovery.return_value.fetch_all = AsyncMock(return_value=raw_events)
            summary = await AgentCrew(get_settings()).run()
        async with db() as session:
            rows = (await session.execute(select(Event).order_by(Event.source_id))).scalars().all()
        return summary, {e.source_id: e for e in rows}

    yield _run
    get_settings.cache_clear()


@pytest.mark.parametrize("bad", [
    {**GOOD, "event_type": "in-person"},
    {**GOOD, "cost_type": "donation"},
    {**GOOD, "industry_tags": None, "technology_tags": None, "sponsors": None, "speakers": None},
    {**GOOD, "industry_tags": [{"name": "Finance"}], "sponsors": ["Acme"], "speakers": "Ann"},
    {**GOOD, "cost_amount": "free entry"},
], ids=["unknown-type", "unknown-cost", "null-lists", "wrong-shapes", "cost-text"])
async def test_odd_llm_answer_loses_no_events(run, bad):
    summary, rows = await run([_raw("1"), _raw("2")], {"Event 1": bad, "Event 2": GOOD})
    assert set(rows) == {"1", "2"}
    assert summary["errors"] == 0


async def test_event_that_cannot_be_saved_does_not_block_the_rest(run):
    summary, rows = await run([_raw("1", url=None), _raw("2")], {"Event 1": GOOD, "Event 2": GOOD})
    assert set(rows) == {"2"}
    assert summary["errors"] == 1


async def test_event_is_classified_again_after_an_llm_outage(run):
    _, rows = await run([_raw("1")], {"Event 1": RuntimeError("rate limited")})
    assert rows["1"].event_type is None
    assert rows["1"].cost_type is None  # unknown, not free

    summary, rows = await run([_raw("1")], {"Event 1": GOOD})
    assert summary["newly_classified"] == 1
    assert rows["1"].event_type.value == "physical"
    assert rows["1"].cost_type.value == "paid"


async def test_classified_event_is_not_sent_to_the_llm_again(run):
    await run([_raw("1")], {"Event 1": GOOD})
    summary, _ = await run([_raw("1")], {})
    assert (summary["newly_classified"], summary["already_classified"], summary["errors"]) == (0, 1, 0)


async def test_rescheduled_event_gets_its_new_date(run):
    await run([_raw("1")], {"Event 1": GOOD})
    _, rows = await run([_raw("1", start_datetime="2027-03-01T23:00:00Z")], {})
    assert rows["1"].start_datetime == datetime(2027, 3, 1, 23, 0, tzinfo=timezone.utc)
    assert rows["1"].title == "Event 1"


async def test_web_search_date_is_not_replaced_by_a_later_reading(run):
    """Its dates are an LLM's reading of a search snippet, which differs from run to run."""
    first = _raw("1", source="web_search")
    _, rows = await run([first], {"Event 1": GOOD})
    _, rows = await run([_raw("1", source="web_search", start_datetime="2027-02-01T14:00:00Z")], {})
    assert rows["1"].start_datetime == datetime(2027, 2, 10, 23, 0, tzinfo=timezone.utc)


async def test_more_than_a_thousand_events_in_one_run(run):
    events = [_raw(str(i)) for i in range(1100)]
    answers = {e.title: GOOD for e in events}
    with patch("event_agent.agents.crew.EventRepository.upsert_event", AsyncMock()):  # saving them all is slow
        summary, _ = await run(events, answers)
    assert summary["newly_classified"] == 1100
