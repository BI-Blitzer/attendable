"""API routes on top of a real SQLite database."""
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from event_agent.api.main import create_app
from event_agent.api.routes import events as events_route
from event_agent.config.settings import get_settings
from event_agent.db.engine import get_session
from event_agent.db.repository import EventRepository

START = datetime(2030, 2, 10, 18, 0, tzinfo=timezone(timedelta(hours=-5)))


@pytest.fixture
async def client(db):
    async with db() as session:
        for data in (
            {"source": "luma", "source_id": "1", "title": "Data Night", "event_type": "physical",
             "start_datetime": START, "city": "Newark", "state": "NJ", "distance_miles": 12.0,
             "cost_type": "free", "technology_tags": ["SQL"]},
            {"source": "eventbrite", "source_id": "2", "title": "Cloud; Costs, Explained", "event_type": "virtual",
             "start_datetime": START + timedelta(days=1), "cost_type": "paid", "cost_amount": 25.0,
             "organizer_data": {"name": "Acme"}},
        ):
            await EventRepository(session).upsert_event({"event_url": "https://example.com", **data})

    async def session_override():
        async with db() as session:
            yield session

    app = create_app()
    app.dependency_overrides[get_session] = session_override
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _titles(client, query="") -> list[str]:
    resp = await client.get(f"/events?{query}")
    assert resp.status_code == 200, resp.text
    return [e["title"] for e in resp.json()]


async def _id(client, title) -> str:
    return next(e["id"] for e in (await client.get("/events")).json() if e["title"] == title)


async def test_event_times_carry_their_zone(client):
    """Without a zone the browser would read the time as its own local time."""
    start = (await client.get("/events")).json()[0]["start_datetime"]
    assert datetime.fromisoformat(start) == START


@pytest.mark.parametrize("query, titles", [
    ("", ["Data Night", "Cloud; Costs, Explained"]),
    ("source=luma", ["Data Night"]),
    ("event_type=virtual", ["Cloud; Costs, Explained"]),
    ("free_only=true", ["Data Night"]),
    ("tag=sql", ["Data Night"]),
    ("q=cloud", ["Cloud; Costs, Explained"]),
    ("max_distance_miles=5", ["Cloud; Costs, Explained"]),
    ("from_date=2030-02-10T23:30:00Z", ["Cloud; Costs, Explained"]),
    ("to_date=2030-02-10T23:30:00Z", ["Data Night"]),
])
async def test_filters_and_count_agree(client, query, titles):
    assert await _titles(client, query) == titles
    assert (await client.get(f"/events/count?{query}")).json() == {"total": len(titles)}


async def test_interest_is_saved_dismissed_and_cleared(client):
    path = f"/events/{await _id(client, 'Data Night')}/interest"
    assert (await client.patch(path, json={"status": "attending"})).status_code == 204
    assert (await client.get("/events")).json()[0]["interest_status"] == "attending"

    await client.patch(path, json={"status": "noted"})
    assert await _titles(client) == ["Cloud; Costs, Explained"]
    assert len(await _titles(client, "hide_noted=false")) == 2

    await client.patch(path, json={"status": None})
    assert len(await _titles(client)) == 2


async def test_unknown_interest_is_a_client_error(client):
    path = f"/events/{await _id(client, 'Data Night')}/interest"
    assert (await client.patch(path, json={"status": "maybe"})).status_code == 422


async def test_calendar_export_uses_utc_and_escapes_text(client):
    text = (await client.get("/events/export.ics")).text
    assert "DTSTART:20300210T230000Z" in text
    assert "SUMMARY:Cloud\\; Costs\\, Explained" in text


async def test_detail_and_tags(client):
    detail = (await client.get(f"/events/{await _id(client, 'Cloud; Costs, Explained')}")).json()
    assert detail["organizers"][0]["name"] == "Acme"
    assert detail["cost_amount"] == 25.0
    assert (await client.get("/tags")).json() == [{"name": "sql", "tag_type": "technology", "count": 1}]


# ---------------------------------------------------------------------------
# Pipeline runs
# ---------------------------------------------------------------------------

async def test_run_reports_result_or_error(client):
    with patch.object(events_route, "AgentCrew") as crew:
        crew.return_value.run = AsyncMock(return_value={"discovered": 3})
        run_id = (await client.post("/run", json={})).json()["summary"]["run_id"]
        assert (await client.get(f"/run/{run_id}")).json()["status"] == "complete"

        crew.return_value.run = AsyncMock(side_effect=RuntimeError("no database"))
        run_id = (await client.post("/run", json={})).json()["summary"]["run_id"]
        result = (await client.get(f"/run/{run_id}")).json()
        assert (result["status"], result["summary"]["error"]) == ("error", "no database")


async def test_geocoding_does_not_freeze_the_web_server(db, monkeypatch):
    """Each lookup waits a second; on the server's own thread the UI would hang during a run."""
    from event_agent.agents.crew import AgentCrew
    from event_agent.scrapers.base import RawEvent

    monkeypatch.setenv("CENTER_LAT", "40.7")
    monkeypatch.setenv("CENTER_LON", "-74.0")
    get_settings.cache_clear()
    threads = []
    with (
        patch("event_agent.agents.crew.DiscoveryAgent") as discovery,
        patch("event_agent.agents.crew.get_session_factory", return_value=db),
        patch("event_agent.agents.location_agent._geocode", lambda text: threads.append(threading.get_ident())),
        patch("event_agent.agents.classifier_agent.ClassifierAgent.run", AsyncMock(return_value="{}")),
    ):
        discovery.return_value.fetch_all = AsyncMock(return_value=[
            RawEvent(source="luma", source_id="1", title="T", url="u", location_text="Newark, NJ")
        ])
        await AgentCrew(get_settings()).run()
    get_settings.cache_clear()
    assert threads and threading.get_ident() not in threads
