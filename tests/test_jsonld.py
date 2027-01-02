"""schema.org parsing shared by the Eventbrite and Meetup scrapers. All pages here are made up."""
import json

import pytest

from event_agent.scrapers.jsonld import event_fields, find_event

EVENT = {
    "@context": "https://schema.org",
    "@type": "BusinessEvent",
    "name": "Data Night",
    "description": "Talks about data.",
    "startDate": "2027-02-10T18:00:00-05:00",
    "endDate": "2027-02-10T20:00:00-05:00",
    "location": {
        "@type": "Place", "name": "Town Hall",
        "address": {"@type": "PostalAddress", "addressLocality": "Newark", "addressRegion": "NJ"},
    },
}


def _page(*blocks) -> str:
    scripts = "".join(
        f'<script type="application/ld+json">{b if isinstance(b, str) else json.dumps(b)}</script>'
        for b in blocks
    )
    return f"<html><head>{scripts}</head><body></body></html>"


@pytest.mark.parametrize("block", [
    EVENT,
    [{"@type": "Organization", "name": "Org"}, EVENT],
    {"@context": "https://schema.org", "@graph": [{"@type": "WebPage"}, EVENT]},
    {**EVENT, "@type": ["Event", "Thing"]},
    {**EVENT, "@type": "ScreeningEvent"},
    {**EVENT, "@type": "Festival"},
], ids=["object", "list", "graph", "type-list", "other-event-type", "festival"])
def test_find_event_in_any_usual_shape(block):
    assert find_event(_page(block))["name"] == "Data Night"


def test_find_event_skips_broken_and_unrelated_blocks():
    page = _page("{broken", "null", {"@type": "BreadcrumbList"}, {**EVENT, "name": None}, EVENT)
    assert find_event(page)["startDate"] == "2027-02-10T18:00:00-05:00"
    assert find_event(_page({"@type": "Organization", "name": "Org"})) is None
    assert find_event("<html></html>") is None


def test_physical_event_fields():
    fields = event_fields(EVENT)
    assert fields["title"] == "Data Night"
    assert fields["location_text"] == "Town Hall, Newark, NJ"
    assert (fields["city"], fields["state"]) == ("Newark", "NJ")
    assert fields["is_virtual"] is False
    assert fields["start_datetime"] == "2027-02-10T18:00:00-05:00"


@pytest.mark.parametrize("change", [
    {"eventAttendanceMode": "https://schema.org/OnlineEventAttendanceMode"},
    {"location": {"@type": "VirtualLocation", "url": "https://example.com/live"}},
    {"location": [{"@type": "VirtualLocation"}]},
], ids=["attendance-mode", "virtual-location", "virtual-location-list"])
def test_online_event(change):
    fields = event_fields({**EVENT, **change})
    assert fields["is_virtual"] is True
    assert fields["location_text"] == "Online"
    assert fields["city"] is None


def test_mixed_event_keeps_its_venue():
    fields = event_fields({
        **EVENT,
        "eventAttendanceMode": "https://schema.org/MixedEventAttendanceMode",
        "location": [{"@type": "VirtualLocation"}, EVENT["location"]],
    })
    assert fields["is_virtual"] is False
    assert fields["location_text"] == "Town Hall, Newark, NJ"


@pytest.mark.parametrize("location, text", [
    ({"@type": "Place", "name": "Town Hall", "address": "1 Main St, Newark, NJ"}, "Town Hall, 1 Main St, Newark, NJ"),
    ("Newark, NJ", "Newark, NJ"),
    (None, None),
    ([], None),
], ids=["address-string", "location-string", "none", "empty-list"])
def test_odd_locations_do_not_crash(location, text):
    fields = event_fields({**EVENT, "location": location})
    assert fields["location_text"] == text
    assert fields["is_virtual"] is False
