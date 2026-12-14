"""The Graph CLI's calendar answers, turned into the shape calendar_export reads.

Every payload here is invented; only the keys and formats are the Graph CLI's.
"""

from unittest.mock import patch

import pytest

from src.export import calendar_graph
from src.export.calendar_export import parse_event
from src.export.graph_cli import GraphCliUnsupported


def list_row(**over):
    return {
        "id": "ev-1",
        "subject": "Widget review",
        "start": "2026-01-12T09:00:00.0000000",
        "end": "2026-01-12T10:00:00.0000000",
        "location": "Room A",
        "online": "no",
        "organizer": "olive@example.com",
        "timeZone": "UTC",
        "isAllDay": False,
        "isCancelled": False,
        "type": "occurrence",
        "seriesMasterId": "master-1",
        **over,
    }


def read_event(**over):
    return {
        "id": "ev-1",
        "subject": "Widget review",
        "isAllDay": False,
        "isCancelled": False,
        "seriesMasterId": "master-1",
        "type": "occurrence",
        "body": {"contentType": "html", "content": "<p>Agenda</p>"},
        "start": {"dateTime": "2026-01-12T09:00:00.0000000", "timeZone": "UTC"},
        "end": {"dateTime": "2026-01-12T10:00:00.0000000", "timeZone": "UTC"},
        "location": {"displayName": "Room A", "locationType": "default"},
        "attendees": [
            {
                "type": "required",
                "status": {"response": "tentativelyAccepted", "time": "0001-01-01T00:00:00Z"},
                "emailAddress": {"name": "Pat Sample", "address": "pat@example.com"},
            }
        ],
        "organizer": {"emailAddress": {"name": "Olive Sample", "address": "olive@example.com"}},
        "onlineMeeting": None,
        **over,
    }


def test_a_read_becomes_the_row_the_old_cli_gives():
    with patch("src.export.graph_cli._run", return_value=read_event()) as run:
        raw = calendar_graph.read_event("ev-1", 30)
    assert run.call_args.args[0] == ["calendar", "read", "ev-1", "--full"]
    row = parse_event(raw)
    assert row["outlook_event_id"] == "ev-1"
    assert row["start_at"] == "2026-01-12T09:00:00.0000000Z"
    assert row["end_at"] == "2026-01-12T10:00:00.0000000Z"
    assert (row["is_recurring"], row["recurrence_master_id"]) == (True, "master-1")
    assert row["attendees"] == [
        {
            "email": "pat@example.com",
            "name": "Pat Sample",
            "response_status": "TentativelyAccepted",
        }
    ]
    assert raw["Type"] == "Occurrence"
    assert raw["Body"]["Content"] == "<p>Agenda</p>"


@pytest.mark.parametrize("stamp,utc", [("2026-01-12T11", "09"), ("2026-07-12T11", "08")])
def test_a_local_time_is_moved_to_utc_with_its_own_offset(stamp, utc):
    when = {"dateTime": f"{stamp}:00:00.0000000", "timeZone": "Europe/Athens"}
    with patch("src.export.graph_cli._run", return_value=read_event(start=when)):
        raw = calendar_graph.read_event("ev-1", 30)
    assert raw["Start"] == {"DateTime": f"{stamp[:11]}{utc}:00:00.0000000", "TimeZone": "UTC"}


def test_an_all_day_event_keeps_its_midnight():
    # The old CLI gives an all-day event as a floating midnight labelled UTC.
    row = list_row(isAllDay=True, start="2026-01-12T00:00:00.0000000", timeZone="Europe/Athens")
    with patch("src.export.graph_cli._run", return_value={"data": [row]}):
        (raw,) = calendar_graph.list_events("a", "b", 30)
    assert raw["Start"] == {"DateTime": "2026-01-12T00:00:00.0000000", "TimeZone": "UTC"}


def test_a_zone_it_cannot_name_is_refused_not_guessed():
    with patch(
        "src.export.graph_cli._run", return_value={"data": [list_row(timeZone="Nowhere Time")]}
    ):
        with pytest.raises(GraphCliUnsupported):
            calendar_graph.list_events("a", "b", 30)


def test_a_listing_follows_every_page():
    pages = [
        {"data": [list_row()], "nextSkip": 1000},
        {"data": [list_row(id="ev-2", type="singleInstance", seriesMasterId=None)]},
    ]
    with patch("src.export.graph_cli._run", side_effect=pages) as run:
        raws = calendar_graph.list_events("2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z", 30)
    assert [r["Id"] for r in raws] == ["ev-1", "ev-2"]
    assert raws[1]["Type"] == "SingleInstance" and parse_event(raws[1])["is_recurring"] is False
    assert raws[0]["Organizer"]["EmailAddress"]["Address"] == "olive@example.com"
    assert raws[0]["Location"]["DisplayName"] == "Room A"
    first, second = (c.args[0] for c in run.call_args_list)
    assert first == [
        "calendar",
        "list",
        "--start",
        "2026-01-01T00:00:00Z",
        "--end",
        "2026-02-01T00:00:00Z",
        "--top",
        "1000",
    ]
    assert second == [*first, "--skip", "1000"]


@pytest.mark.parametrize("field", ["isCancelled", "isAllDay", "type", "seriesMasterId", "timeZone"])
def test_a_graph_cli_too_old_to_send_a_field_is_refused(field):
    row = list_row()
    del row[field]
    with patch("src.export.graph_cli._run", return_value={"data": [row]}):
        with pytest.raises(GraphCliUnsupported, match=field):
            calendar_graph.list_events("a", "b", 30)


def test_a_listing_that_is_not_one_is_refused():
    with patch("src.export.graph_cli._run", return_value={"error": "x"}):
        with pytest.raises(GraphCliUnsupported):
            calendar_graph.list_events("a", "b", 30)


LATER = {
    "responseStatus": {"response": "tentativelyAccepted", "time": "2026-01-02T00:00:00Z"},
    "createdDateTime": "2026-01-01T00:00:00Z",
    "lastModifiedDateTime": "2026-01-02T00:00:00Z",
    "changeKey": "abc==",
}


def _raw_of(verb, extra):
    if verb == "read":
        with patch("src.export.graph_cli._run", return_value=read_event(**extra)):
            return calendar_graph.read_event("ev-1", 30)
    with patch("src.export.graph_cli._run", return_value={"data": [list_row(**extra)]}):
        return calendar_graph.list_events("a", "b", 30)[0]


def _row_of(verb, extra):
    row = parse_event(_raw_of(verb, extra))
    return row["response_status"], row["created_at"], row["change_key"]


@pytest.mark.parametrize("verb", ["list", "read"])
def test_a_field_a_later_graph_cli_sends_is_picked_up(verb):
    assert _row_of(verb, LATER) == ("TentativelyAccepted", "2026-01-01T00:00:00Z", 'W/"abc=="')


@pytest.mark.parametrize("verb", ["list", "read"])
def test_an_etag_is_taken_as_it_is_and_a_flat_response_is_read(verb):
    sent = {**LATER, "@odata.etag": 'W/"abc=="', "responseStatus": "accepted"}
    del sent["changeKey"]
    assert _row_of(verb, sent) == ("Accepted", "2026-01-01T00:00:00Z", 'W/"abc=="')


@pytest.mark.parametrize("verb", ["list", "read"])
@pytest.mark.parametrize("sent", [{}, dict.fromkeys(LATER)])
def test_a_field_it_does_not_send_is_absent_not_null(verb, sent):
    raw = _raw_of(verb, sent)
    for key in ("ResponseStatus", "CreatedDateTime", "LastModifiedDateTime", "@odata.etag"):
        assert key not in raw
