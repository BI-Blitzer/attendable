"""Convert stored event times to UTC (SQLite only) and keep the old values.

SQLite dropped the time zone, so rows held whatever clock time the source used.
The exact time is often still in raw_data; without it, use the event's zone or local time.
The old text stays in start_datetime_old / end_datetime_old, so downgrading restores it.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-25
"""
import json
import logging
import re
from datetime import datetime, time, timezone

from alembic import op
from dateutil import tz
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

COLUMNS = ("start_datetime", "end_datetime")
MIDNIGHT = time()


def _utc(dt: datetime) -> datetime:
    """Without a zone, dt is this computer's local time."""
    if not 1970 < dt.year < 3000:  # cannot be right, and Windows cannot convert it
        raise ValueError(f"year {dt.year} is out of range")
    return dt.astimezone(timezone.utc)


def _exact(raw_data, which: str) -> datetime | None:
    """The "start" or "end" time as the source gave it, if it had a UTC offset."""
    try:
        raw = json.loads(raw_data or "{}") or {}
        value = (
            raw.get(f"{which}Date") or raw.get(f"{which}Dt") or raw.get(f"{which}_date")
            or raw.get("event", {}).get(f"{which}_at")
        )
        exact = datetime.fromisoformat(re.sub(r"\[[^\]]*\]$", "", value))
        return _utc(exact) if exact.tzinfo else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _zone(name):
    return tz.gettz(name) if name else None


def _start_utc(text, zone, exact):
    stored = datetime.fromisoformat(text)
    if stored.tzinfo:  # copied from PostgreSQL
        return _utc(stored)
    if exact:
        return exact
    if stored.time() == MIDNIGHT:  # only the date is known: keep it on that day
        zone = None
    return _utc(stored.replace(tzinfo=zone))


def _end_utc(text, zone, exact, start_text, exact_start):
    stored = datetime.fromisoformat(text)
    if stored.tzinfo:
        return _utc(stored)
    if exact:
        return exact
    try:
        start = datetime.fromisoformat(start_text)
    except (TypeError, ValueError):
        start = None
    if exact_start and start and start.tzinfo is None:
        try:
            if _utc(start.replace(tzinfo=zone)) != exact_start:
                # The start was not in the event's zone (Luma stores UTC), so neither is the end
                zone = timezone(start - exact_start.replace(tzinfo=None))
        except (ValueError, OverflowError):
            pass  # the stored start is on another day, so it says nothing about the end
    elif stored.time() == MIDNIGHT and (start is None or start.time() == MIDNIGHT):
        zone = None
    return _utc(stored.replace(tzinfo=zone))


def _converted(start_text, end_text, zone_name, raw_data) -> tuple[dict, list[str]]:
    """UTC values for one row, plus the values that are not usable dates."""
    zone, exact = _zone(zone_name), _exact(raw_data, "start")
    new, bad = dict.fromkeys(COLUMNS), []
    for column, text, convert in (
        ("start_datetime", start_text, lambda t: _start_utc(t, zone, exact)),
        ("end_datetime", end_text, lambda t: _end_utc(t, zone, _exact(raw_data, "end"), start_text, exact)),
    ):
        if text is None:
            continue
        try:
            new[column] = _text(convert(text))
        except (ValueError, OverflowError, OSError):
            bad.append(text)
    return new, bad


def _text(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")


def _clock_time(text, zone_name) -> str | None:
    """UTC back to the event's clock time, for rows that have no old value."""
    if text is None:
        return None
    try:
        utc = _utc(datetime.fromisoformat(text).replace(tzinfo=timezone.utc))
    except (ValueError, OverflowError, OSError):
        return text
    local = utc.astimezone()
    return _text(local if local.time() == MIDNIGHT else utc.astimezone(_zone(zone_name)))


def _with_times(raw_data, row) -> str:
    """raw_data with the row's current times where _exact looks first, for the next upgrade."""
    try:
        raw = json.loads(raw_data or "{}")
    except ValueError:
        raw = None
    times = {"startDate": row.start_datetime, "endDate": row.end_datetime}
    return json.dumps({
        **(raw if isinstance(raw, dict) else {}),
        **{key: f"{text}+00:00" for key, text in times.items() if text},
    })


def _events_table():
    # Plain strings, so SQLAlchemy does not interpret the dates
    names = ("id", "title", "timezone", "raw_data", *COLUMNS, *(f"{c}_old" for c in COLUMNS))
    return sa.table("events", *[sa.column(name, sa.String) for name in names])


def upgrade() -> None:
    sqlite = op.get_context().dialect.name == "sqlite"
    con = op.get_bind()
    # SQLite saves new columns at once, so they are already there if an earlier try was interrupted
    existing = {c["name"] for c in sa.inspect(con).get_columns("events")} if sqlite else set()
    for column in COLUMNS:
        if f"{column}_old" not in existing:
            op.add_column("events", sa.Column(f"{column}_old", sa.String(64), nullable=True))
    if not sqlite:
        return  # PostgreSQL kept the time zone

    events = _events_table()
    unconverted = events.c.start_datetime_old.is_(None) & events.c.end_datetime_old.is_(None)
    for row in con.execute(sa.select(events).where(unconverted)).all():
        new, bad = _converted(row.start_datetime, row.end_datetime, row.timezone, row.raw_data)
        for value in bad:
            logger.warning("Event %s (%s): removed the impossible date %a", row.id, ascii(row.title), value)
        con.execute(sa.update(events).where(events.c.id == row.id).values(
            start_datetime_old=row.start_datetime, end_datetime_old=row.end_datetime, **new
        ))


def downgrade() -> None:
    con = op.get_bind()
    if op.get_context().dialect.name == "sqlite":
        events = _events_table()
        for row in con.execute(sa.select(events)).all():
            old = {"start_datetime": row.start_datetime_old, "end_datetime": row.end_datetime_old}
            converted, _ = _converted(*old.values(), row.timezone, row.raw_data)
            # A time that changed after the upgrade must not go back to the old one
            changed = [c for c in COLUMNS if converted[c] != getattr(row, c)]
            values = {**old, **{c: _clock_time(getattr(row, c), row.timezone) for c in changed}}
            if changed:  # raw_data still has the first date, which the next upgrade would use
                values["raw_data"] = _with_times(row.raw_data, row)
            con.execute(sa.update(events).where(events.c.id == row.id).values(values))
    for column in COLUMNS:
        op.drop_column("events", f"{column}_old")
