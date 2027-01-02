"""Run the real Alembic migrations on a temporary SQLite file."""
import json
import sqlite3

import pytest


def _insert(db, source_id, start, end=None, zone=None, raw=None):
    with sqlite3.connect(db) as con:
        con.execute(
            "INSERT INTO events (id, source, source_id, title, event_url, start_datetime, end_datetime,"
            " timezone, raw_data) VALUES (?, 'luma', ?, 'T', 'u', ?, ?, ?, ?)",
            (source_id.ljust(32, "0"), source_id, start, end, zone, json.dumps(raw)),
        )
    con.close()


def _times(db):
    with sqlite3.connect(db) as con:
        got = {r[0]: r[1:] for r in con.execute("SELECT source_id, start_datetime, end_datetime FROM events")}
    con.close()
    return got


def test_existing_event_times_become_utc(alembic):
    db = alembic("upgrade", "0002")
    six_pm, eight_pm = "2027-02-10 18:00:00.000000", "2027-02-10 20:00:00.000000"
    eleven_pm, one_am = "2027-02-10 23:00:00.000000", "2027-02-11 01:00:00.000000"
    eastern = "2027-02-10T18:00:00-05:00"
    rows = {
        # source id: (stored start, stored end, time zone column, raw scraper data)
        "a1": (six_pm, eight_pm, None, {"startDate": eastern}),                             # Eventbrite
        "a2": (eleven_pm, one_am, None, {"event": {"start_at": "2027-02-10T23:00:00.000Z"}}),  # Luma, already UTC
        "a3": (six_pm, eight_pm, None, {"startDt": eastern + "[US/Eastern]"}),              # Meetup
        "a4": ("2027-02-10 15:00:00.000000", None, "America/Los_Angeles", {}),              # zone known
        "a5": (six_pm, eight_pm, None, None),                                               # local time
        # rows copied by scripts/migrate_pg_to_sqlite.py carry an offset
        "a8": ("2027-02-10T23:00:00+00:00", "2027-02-10T20:00:00-05:00", None, None),
        "a6": (None, None, None, {"start_date": None}),
        "a7": (six_pm, None, "Not/AZone", {"start_date": "soon"}),
    }
    for source_id, (start, end, zone, raw) in rows.items():
        _insert(db, source_id, start, end, zone, raw)

    alembic("upgrade", "head")

    got = _times(db)
    for source_id in ("a1", "a2", "a3", "a5", "a8"):
        assert got[source_id] == (eleven_pm, one_am), source_id
    assert got["a4"] == (eleven_pm, None)
    assert got["a6"] == (None, None)
    assert got["a7"] == (eleven_pm, None)


MIDNIGHT = "2027-02-10 00:00:00.000000"
MIDNIGHT_IN_NEW_YORK = "2027-02-10 05:00:00.000000"


@pytest.mark.parametrize("zone", ["UTC", "Europe/London", "America/Los_Angeles", None])
def test_date_without_a_time_stays_on_its_day(alembic, zone):
    db = alembic("upgrade", "0002")
    _insert(db, "a1", MIDNIGHT, MIDNIGHT, zone, {"start_date": "2027-02-10"})
    alembic("upgrade", "head")
    assert _times(db)["a1"] == (MIDNIGHT_IN_NEW_YORK, MIDNIGHT_IN_NEW_YORK)


def test_end_time_has_its_own_offset(alembic):
    """Clocks change on 14 March 2027, so start and end are shifted differently."""
    start, end = "2027-03-12 09:00:00.000000", "2027-03-16 17:00:00.000000"
    raw = {"startDate": "2027-03-12T09:00:00-05:00", "endDate": "2027-03-16T17:00:00-04:00"}
    db = alembic("upgrade", "0002")
    _insert(db, "a1", start, end, None, raw)
    _insert(db, "a2", start, end, None, {"startDate": raw["startDate"]})  # end known from the LLM only
    _insert(db, "a3", None, end)
    _insert(db, "a5", "0001-01-01 00:00:00.000000", end, None, {"startDate": raw["startDate"]})
    # an evening event that ends at midnight is not a date without a time
    _insert(db, "a4", "2027-02-10 18:00:00.000000", "2027-02-11 00:00:00.000000", "America/Los_Angeles")
    alembic("upgrade", "head")
    got = _times(db)
    assert got["a1"] == got["a2"] == got["a5"] == ("2027-03-12 14:00:00.000000", "2027-03-16 21:00:00.000000")
    assert got["a3"] == (None, "2027-03-16 21:00:00.000000")
    assert got["a4"] == ("2027-02-11 02:00:00.000000", "2027-02-11 08:00:00.000000")


@pytest.mark.parametrize("bad", ["0001-01-01 00:00:00.000000", "9999-12-31 23:00:00.000000",
                                 "1969-07-20 20:17:00.000000", "soon"])
def test_impossible_date_is_reported_and_does_not_stop_the_rest(alembic, bad):
    db = alembic("upgrade", "0002")
    _insert(db, "a1", bad)
    _insert(db, "a2", "2027-02-10 18:00:00.000000")
    alembic("upgrade", "head")
    assert _times(db) == {"a1": (None, None), "a2": ("2027-02-10 23:00:00.000000", None)}
    assert bad in alembic.log


def test_downgrade_restores_the_old_times_and_upgrade_can_run_again(alembic):
    db = alembic("upgrade", "0002")
    _insert(db, "a1", "2027-02-10 18:00:00.000000", "2027-02-10 20:00:00.000000")
    _insert(db, "a2", MIDNIGHT, None, "UTC", {"start_date": "2027-02-10"})
    _insert(db, "a3", "0001-01-01 00:00:00.000000")
    _insert(db, "a4", "2027-02-10T23:00:00+00:00")
    _insert(db, "a5", "2027-02-10 15:00:00.000000", None, "America/Los_Angeles")
    before = _times(db)
    alembic("upgrade", "head")
    after = _times(db)

    alembic("downgrade", "0002")
    assert _times(db) == before
    alembic("upgrade", "head")
    assert _times(db) == after

    # Rows added or moved since the update have no old value; they get the event's own clock time
    _insert(db, "b1", "2027-02-10 23:00:00.000000", None, "America/Los_Angeles")
    _insert(db, "b2", MIDNIGHT_IN_NEW_YORK, None, "America/Los_Angeles")
    with sqlite3.connect(db) as con:
        con.execute("UPDATE events SET start_datetime = '2027-03-01 23:00:00.000000' WHERE source_id = 'a1'")
    con.close()
    changed = _times(db)
    alembic("downgrade", "0002")
    got = _times(db)
    assert got["b1"][0] == "2027-02-10 15:00:00.000000"
    assert got["b2"][0] == MIDNIGHT
    assert got["a1"][0] == "2027-03-01 18:00:00.000000"
    alembic("upgrade", "head")
    assert _times(db) == changed


def test_rescheduled_event_keeps_its_new_date_after_a_downgrade_and_upgrade(alembic):
    """raw_data still holds the first date; a later run stores only the new one."""
    raw = {"startDate": "2027-02-10T18:00:00-05:00", "endDate": "2027-02-10T20:00:00-05:00"}
    luma = {"event": {"start_at": "2027-02-10T23:00:00.000Z"}}
    db = alembic("upgrade", "0002")
    _insert(db, "a1", "2027-02-10 18:00:00.000000", "2027-02-10 20:00:00.000000", None, raw)
    _insert(db, "a2", "2027-02-10 23:00:00.000000", "2027-02-11 01:00:00.000000", None, luma)
    _insert(db, "a3", "2027-02-10 18:00:00.000000", None, "America/Los_Angeles", raw)
    alembic("upgrade", "head")
    with sqlite3.connect(db) as con:
        con.execute("UPDATE events SET start_datetime = '2027-02-09 23:00:00.000000'")
        # midnight in the event's zone, which is a real time here and not a date without a time
        con.execute("UPDATE events SET start_datetime = '2027-03-02 08:00:00.000000' WHERE source_id = 'a3'")
    con.close()
    moved = _times(db)

    for _ in range(2):
        alembic("downgrade", "0002")
        old = _times(db)
        assert old["a1"] == ("2027-02-09 18:00:00.000000", "2027-02-10 20:00:00.000000")
        assert old["a3"] == ("2027-03-02 00:00:00.000000", None)
        alembic("upgrade", "head")
        assert _times(db) == moved


def test_upgrade_continues_after_it_was_interrupted(alembic):
    """SQLite adds columns at once but saves converted rows only at the end."""
    db = alembic("upgrade", "0002")
    _insert(db, "a1", "2027-02-10 18:00:00.000000")
    with sqlite3.connect(db) as con:
        con.execute("ALTER TABLE events ADD COLUMN start_datetime_old VARCHAR(64)")
    con.close()
    alembic("upgrade", "head")
    assert _times(db)["a1"][0] == "2027-02-10 23:00:00.000000"
