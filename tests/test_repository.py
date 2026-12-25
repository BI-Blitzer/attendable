"""Storage tests against a real SQLite file: dates, duplicates, filters and cleanup."""
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from event_agent.db.models import Event
from event_agent.db.repository import EventRepository

EASTERN = timezone(timedelta(hours=-5))
UTC = timezone.utc


def _event(source="eventbrite", source_id="1", **fields) -> dict:
    return {
        "source": source, "source_id": source_id, "title": "Data Night",
        "event_url": f"https://example.com/{source_id}", "event_type": "physical", **fields,
    }


async def _save(db, *events):
    async with db() as session:
        for data in events:
            await EventRepository(session).upsert_event(data)


async def _all(db) -> list[Event]:
    async with db() as session:
        return list((await session.execute(select(Event).order_by(Event.source_id))).scalars())


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

async def test_start_time_keeps_its_instant(db):
    """SQLite has no time zones: 6 PM Eastern must not come back as 6 PM somewhere else."""
    start = datetime(2027, 2, 10, 18, 0, tzinfo=EASTERN)
    await _save(db, _event(start_datetime=start))
    [event] = await _all(db)
    assert event.start_datetime.tzinfo is not None
    assert event.start_datetime == start


async def test_date_filter_compares_instants(db):
    await _save(db, _event(start_datetime=datetime(2027, 2, 10, 18, 0, tzinfo=EASTERN)))  # 23:00 UTC
    async with db() as session:
        repo = EventRepository(session)
        assert await repo.count_events(from_date=datetime(2027, 2, 10, 22, 0, tzinfo=UTC)) == 1
        assert await repo.count_events(from_date=datetime(2027, 2, 10, 23, 30, tzinfo=UTC)) == 0
        assert await repo.count_events(to_date=datetime(2027, 2, 10, 22, 0, tzinfo=UTC)) == 0


async def test_events_are_listed_in_time_order_across_zones(db):
    await _save(
        db,
        _event(source_id="late", start_datetime=datetime(2027, 2, 10, 18, 0, tzinfo=EASTERN)),
        _event(source_id="early", start_datetime=datetime(2027, 2, 10, 20, 0, tzinfo=UTC)),
    )
    async with db() as session:
        events = await EventRepository(session).list_events()
    assert [e.source_id for e in events] == ["early", "late"]


# ---------------------------------------------------------------------------
# Duplicates
# ---------------------------------------------------------------------------

async def test_saving_twice_updates_one_row(db):
    await _save(db, _event(city="Newark"), _event(title="Data Night 2", city=None))
    [event] = await _all(db)
    assert event.title == "Data Night 2"
    assert event.city == "Newark"  # a missing value never erases a known one


async def test_same_event_on_two_sites_is_listed_once(db):
    """An evening event is already tomorrow in UTC, which is how Luma reports it."""
    await _save(
        db,
        _event("eventbrite", "1", start_datetime=datetime(2027, 2, 10, 20, 0, tzinfo=EASTERN)),
        _event("luma", "2", start_datetime=datetime(2027, 2, 11, 1, 0, tzinfo=UTC)),
    )
    first, second = await _all(db)
    assert second.canonical_event_id == first.id
    async with db() as session:
        assert await EventRepository(session).count_events() == 1


async def test_title_match_ignores_case_and_punctuation(db):
    start = datetime(2027, 2, 10, 20, 0, tzinfo=EASTERN)
    await _save(
        db,
        _event("eventbrite", "1", start_datetime=start),
        _event("luma", "2", title="DATA NIGHT!", start_datetime=start),
    )
    async with db() as session:
        assert await EventRepository(session).count_events() == 1


@pytest.mark.parametrize("other", [
    _event("luma", "2", title="Data Night", start_datetime=datetime(2027, 3, 10, 20, 0, tzinfo=EASTERN)),
    _event("luma", "2", title="Robotics Expo", start_datetime=datetime(2027, 2, 10, 20, 0, tzinfo=EASTERN)),
    _event("eventbrite", "2", title="Data Night", start_datetime=datetime(2027, 2, 10, 20, 0, tzinfo=EASTERN)),
    _event("luma", "2", title="Data Night"),
], ids=["other-date", "other-title", "same-site", "no-date"])
async def test_different_events_are_both_listed(db, other):
    await _save(db, _event(start_datetime=datetime(2027, 2, 10, 20, 0, tzinfo=EASTERN)), other)
    async with db() as session:
        assert await EventRepository(session).count_events() == 2


NIGHT = datetime(2027, 2, 10, 20, 0, tzinfo=EASTERN)


async def _mark(db, source_id, status):
    [event] = [e for e in await _all(db) if e.source_id == source_id]
    async with db() as session:
        await EventRepository(session).set_interest(event.id, status)


async def _listed(db, **filters) -> set[str]:
    async with db() as session:
        return {e.source_id for e in await EventRepository(session).list_events(**filters)}


async def _two_copies(db):
    """Two copies that are both listed, as earlier versions left them."""
    await _save(db, _event("luma", "1", title="Other", start_datetime=NIGHT), _event("meetup", "2", start_datetime=NIGHT))
    async with db() as session:
        await session.execute(update(Event).values(title="Data Night"))
        await session.commit()


@pytest.mark.parametrize("mark_1, mark_2, shown", [
    ("attending", None, "1"),
    ("interested", None, "1"),
    ("attending", "interested", "1"),
    ("interested", "attending", "2"),
    ("attending", "noted", "1"),
    (None, "attending", "2"),
    (None, None, "2"),
])
async def test_copy_the_user_marked_stays_listed(db, mark_1, mark_2, shown):
    await _two_copies(db)
    for source_id, mark in (("1", mark_1), ("2", mark_2)):
        if mark:
            await _mark(db, source_id, mark)
    await _save(db, _event("luma", "1", start_datetime=NIGHT), _event("meetup", "2", start_datetime=NIGHT))
    assert await _listed(db) == {shown}


async def test_dismissing_one_copy_dismisses_the_event(db):
    await _two_copies(db)
    await _mark(db, "1", "noted")
    await _save(db, _event("luma", "1", start_datetime=NIGHT))
    assert await _listed(db) == set()


async def test_marked_copy_that_was_hidden_earlier_comes_back(db):
    await _two_copies(db)
    await _mark(db, "1", "attending")
    first, second = await _all(db)
    async with db() as session:
        await session.execute(update(Event).where(Event.source_id == "1").values(canonical_event_id=second.id))
        await session.commit()
    assert await _listed(db, interest_statuses=["attending"]) == set()
    await _save(db, _event("luma", "1", start_datetime=NIGHT))
    assert await _listed(db, interest_statuses=["attending"]) == {"1"}
    assert await _listed(db) == {"1"}


# ---------------------------------------------------------------------------
# Filters and cleanup
# ---------------------------------------------------------------------------

async def test_distance_filter_keeps_near_and_virtual_events(db):
    await _save(
        db,
        _event(source_id="near", distance_miles=10.0),
        _event(source_id="far", distance_miles=90.0),
        _event(source_id="online", event_type="virtual"),
        _event(source_id="unknown"),
    )
    async with db() as session:
        events = await EventRepository(session).list_events(max_distance_miles=50)
    assert {e.source_id for e in events} == {"near", "online"}


async def test_cleanup_deletes_only_old_events(db):
    now = datetime.now(UTC)
    await _save(
        db,
        _event(source_id="old", start_datetime=now - timedelta(days=40)),
        _event(source_id="long-running", start_datetime=now - timedelta(days=40), end_datetime=now),
        _event(source_id="recent", start_datetime=now - timedelta(days=5)),
        _event(source_id="undated"),
    )
    async with db() as session:
        assert await EventRepository(session).cleanup_past_events(days_past=30) == 1
    assert {e.source_id for e in await _all(db)} == {"long-running", "recent", "undated"}


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs a changeable local time zone")
async def test_same_day_is_judged_in_local_time(db, monkeypatch):
    """Web search often knows only the date, which is midnight local time."""
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        await _save(
            db,
            _event("eventbrite", "1", start_datetime=datetime(2027, 2, 10, 20, 0, tzinfo=EASTERN)),
            _event("web_search", "2", start_datetime=datetime(2027, 2, 10)),
        )
        async with db() as session:
            assert await EventRepository(session).count_events() == 1
    finally:
        monkeypatch.undo()
        time.tzset()
