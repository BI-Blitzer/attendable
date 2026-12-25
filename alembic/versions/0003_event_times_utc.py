"""Convert stored event times to UTC (SQLite only).

SQLite dropped the time zone, so rows held whatever clock time the source used.
The exact time is still in raw_data; without it, use the event's zone or local time.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-25
"""
import json
import re
from datetime import datetime, timedelta, timezone

from alembic import op
from dateutil import tz
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def _scraped_start(raw_data) -> datetime | None:
    """The start time as the source gave it, if it had a UTC offset."""
    try:
        raw = json.loads(raw_data or "{}") or {}
        value = (
            raw.get("startDate") or raw.get("startDt") or raw.get("start_date")
            or raw.get("event", {}).get("start_at")
        )
        start = datetime.fromisoformat(re.sub(r"\[[^\]]*\]$", "", value))
    except (AttributeError, TypeError, ValueError):
        return None
    return start if start.tzinfo else None


def _utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def upgrade() -> None:
    if op.get_context().dialect.name != "sqlite":
        return
    # Plain strings, so SQLAlchemy does not interpret the dates
    events = sa.table("events", *[
        sa.column(name, sa.String)
        for name in ("id", "start_datetime", "end_datetime", "timezone", "raw_data")
    ])
    con = op.get_bind()
    for row in con.execute(sa.select(events).where(events.c.start_datetime.isnot(None))).all():
        stored = datetime.fromisoformat(row.start_datetime)
        end = datetime.fromisoformat(row.end_datetime) if row.end_datetime else None
        if stored.tzinfo is None:
            zone = tz.gettz(row.timezone) if row.timezone else None
            shift = _utc(_scraped_start(row.raw_data) or stored.replace(tzinfo=zone)) - stored
        else:  # copied from PostgreSQL with an offset
            stored, shift = _utc(stored), timedelta(0)
        new = {"start_datetime": stored + shift}
        if end:
            new["end_datetime"] = _utc(end) if end.tzinfo else end + shift
        con.execute(sa.update(events).where(events.c.id == row.id).values(
            {k: v.strftime("%Y-%m-%d %H:%M:%S.%f") for k, v in new.items()}
        ))


def downgrade() -> None:
    pass  # the original clock times are not kept
