"""SB_CAL_BACKEND=shadow: the old CLI answers, the Graph CLI is compared beside it.

The shadow may cost the sync nothing but a bounded wait: its failures are recorded and
swallowed, and data/calendar_backend_events.jsonl holds ids, field names and hashes only.
Every event here is invented.
"""

import copy
import json
import subprocess
from datetime import datetime
from unittest.mock import patch

import pytest

from src import config
from src.export import calendar_export, calendar_shadow
from src.export.graph_cli import GraphCliAuthRequired, GraphCliError
from src.export.outlook_cli import OutlookCliAuthRequired, OutlookCliError
from tests.patching import unset_env

SINCE, UNTIL = datetime(2026, 1, 10), datetime(2026, 1, 20)
EVENTS = "calendar_backend_events.jsonl"


def listed(event_id="ev-1", **over):
    """A list-calendar entry: the old CLI's listing has these fields and no more."""
    return {
        "@odata.etag": 'W/"etag"',
        "Id": event_id,
        "Subject": "Widget review",
        "Start": {"DateTime": "2026-01-12T09:00:00.0000000", "TimeZone": "UTC"},
        "End": {"DateTime": "2026-01-12T10:00:00.0000000", "TimeZone": "UTC"},
        "Organizer": {"EmailAddress": {"Name": "Olive Sample", "Address": "olive@example.com"}},
        "Location": {"DisplayName": "Room A"},
        "IsAllDay": False,
        **over,
    }


def full(event_id="ev-1", **over):
    return listed(
        event_id,
        **{
            "IsCancelled": False,
            "Type": "Occurrence",
            "SeriesMasterId": "master-1",
            "ResponseStatus": {"Response": "Accepted"},
            "CreatedDateTime": "2026-01-01T00:00:00Z",
            "LastModifiedDateTime": "2026-01-02T00:00:00Z",
            "Attendees": [
                {
                    "EmailAddress": {"Name": "Pat Sample", "Address": "pat@example.com"},
                    "Status": {"Response": "None"},
                }
            ],
            "Body": {"ContentType": "HTML", "Content": "<p>Secret agenda</p>"},
            **over,
        },
    )


def graphed(raw):
    """The same event as the adapter gives it: without what the Graph CLI leaves out."""
    raw = copy.deepcopy(raw)
    for key in ("ResponseStatus", "CreatedDateTime", "LastModifiedDateTime", "@odata.etag"):
        raw.pop(key, None)
    return raw


def events():
    p = config.DATA_ROOT / EVENTS
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    p = config.DATA_ROOT / EVENTS
    p.unlink(missing_ok=True)
    monkeypatch.setenv("SB_CAL_BACKEND", "shadow")
    unset_env(monkeypatch, "SB_CAL_SHADOW_BUDGET_SEC")
    calendar_shadow.reset()
    yield
    calendar_shadow.reset()
    p.unlink(missing_ok=True)


@pytest.fixture
def old():
    with patch.object(calendar_export, "run_outlook_cli") as m:
        yield m


@pytest.fixture
def again():
    """The old CLI as the shadow asks it a second time, to settle a difference."""
    with patch.object(calendar_shadow, "run_outlook_cli") as m:
        yield m


@pytest.fixture
def graph_list():
    with patch("src.export.calendar_graph.list_events") as m:
        yield m


@pytest.fixture
def graph_read():
    with patch("src.export.calendar_graph.read_event") as m:
        yield m


@pytest.mark.parametrize("name", [None, "outlook-cli", "graph", "auto", "shadwo"])
def test_anything_but_shadow_is_the_old_cli_alone(
    monkeypatch, caplog, old, graph_list, graph_read, name
):
    if name is None:
        unset_env(monkeypatch, "SB_CAL_BACKEND")
    else:
        monkeypatch.setenv("SB_CAL_BACKEND", name)
    old.return_value = [listed()]
    assert calendar_export.list_events(SINCE, UNTIL) == [listed()]
    old.return_value = full()
    assert calendar_export.get_event_body("ev-1") == full()
    graph_list.assert_not_called()
    graph_read.assert_not_called()
    assert events() == []
    # A backend that does not exist yet is refused aloud, not taken for the default.
    assert ("SB_CAL_BACKEND" in caplog.text) == (name in ("graph", "auto", "shadwo"))


def test_a_listing_leaves_one_match_per_event(old, graph_list):
    old.return_value = [listed("ev-1"), listed("ev-2")]
    graph_list.return_value = [graphed(full("ev-1")), graphed(full("ev-2"))]
    assert calendar_export.list_events(SINCE, UNTIL) == old.return_value
    got = events()
    assert [(e["event_id"], e["outcome"], e["verb"]) for e in got] == [
        ("ev-1", "match", "list-calendar"),
        ("ev-2", "match", "list-calendar"),
    ]
    # The old listing has no IsCancelled or SeriesMasterId, so nothing is claimed of them.
    assert {"is_cancelled", "recurrence_master_id", "response_status"} <= set(
        got[0]["not_comparable"]
    )


def test_the_graph_window_is_the_old_one_in_utc(old, graph_list):
    old.return_value = graph_list.return_value = []
    calendar_export.list_events(SINCE, UNTIL)
    start, end = graph_list.call_args.args[:2]
    for text, moment in ((start, SINCE), (end, UNTIL)):
        assert text.endswith("Z")
        assert datetime.fromisoformat(text) == moment.astimezone()


def test_a_listed_field_that_differs_is_named(old, again, graph_list):
    old.return_value = [listed()]
    graph_list.return_value = [
        graphed(full(Start={"DateTime": "2026-01-12T11:00:00.0000000", "TimeZone": "UTC"}))
    ]
    again.return_value = full()
    calendar_export.list_events(SINCE, UNTIL)
    (e,) = events()
    assert (e["outcome"], e["fields"]) == ("mismatch", ["start_at"])
    a, b = e["hashes"]["start_at"]
    assert a != b


def test_an_edit_between_the_two_reads_is_settled(old, again, graph_list):
    moved = {"DateTime": "2026-01-12T11:00:00.0000000", "TimeZone": "UTC"}
    old.return_value = [listed()]
    graph_list.return_value = [graphed(full(Start=moved))]
    again.return_value = full(Start=moved)
    calendar_export.list_events(SINCE, UNTIL)
    (e,) = events()
    assert (e["outcome"], e["settled"]) == ("match", True)


def test_an_event_on_one_side_only_is_a_mismatch(old, again, graph_list):
    old.return_value = [listed("ev-old")]
    graph_list.return_value = [graphed(full("ev-new"))]
    again.side_effect = lambda args, timeout_sec: full(args[1])
    calendar_export.list_events(SINCE, UNTIL)
    got = {e["event_id"]: e for e in events()}
    assert got["ev-old"]["fields"] == got["ev-new"]["fields"] == ["event_id"]
    assert got["ev-old"]["only"] == "outlook-cli" and got["ev-new"]["only"] == "graph"


def test_an_event_created_during_the_listing_is_no_mismatch(old, again, graph_list):
    old.return_value = []
    graph_list.return_value = [graphed(full("ev-new"))]
    again.return_value = full("ev-new", LastModifiedDateTime="2999-01-01T00:00:00.1234567Z")
    calendar_export.list_events(SINCE, UNTIL)
    assert [e["outcome"] for e in events()] == ["vanished"]


def test_an_event_deleted_during_the_listing_is_no_mismatch(old, again, graph_list, graph_read):
    old.return_value = [listed()]
    graph_list.return_value = []
    again.side_effect = OutlookCliError(5, "gone", False)
    graph_read.side_effect = GraphCliError(1, "The specified object was not found in the store.")
    calendar_export.list_events(SINCE, UNTIL)
    assert [e["outcome"] for e in events()] == ["vanished"]


def test_an_event_moved_out_of_the_window_meanwhile_is_no_mismatch(
    old, again, graph_list, graph_read
):
    old.return_value = [listed()]
    graph_list.return_value = []
    again.return_value = full(LastModifiedDateTime="2999-01-01T00:00:00Z")
    graph_read.return_value = graphed(full())
    calendar_export.list_events(SINCE, UNTIL)
    assert [e["outcome"] for e in events()] == ["vanished"]


def test_a_read_that_gives_another_id_is_a_mismatch(old, again, graph_read):
    old.return_value = again.return_value = full("ev-1")
    graph_read.return_value = graphed(full("ev-2"))
    calendar_export.get_event_body("ev-1")
    (e,) = events()
    assert (e["event_id"], e["outcome"], e["fields"]) == ("ev-1", "mismatch", ["event_id"])


def test_an_incomplete_old_listing_is_not_compared(old, graph_list):
    old.side_effect = OutlookCliError(5, "upstream", True)
    failures: list[str] = []
    assert calendar_export.list_events(SINCE, UNTIL, failures=failures) == []
    assert failures
    graph_list.assert_not_called()
    assert [e["outcome"] for e in events()] == ["skipped"]


def test_a_read_compares_everything_the_graph_cli_sends(old, graph_read):
    old.return_value = full()
    graph_read.return_value = graphed(full())
    assert calendar_export.get_event_body("ev-1") == full()
    (e,) = events()
    assert (e["verb"], e["outcome"]) == ("get-event", "match")
    assert set(e["not_comparable"]) == {
        "response_status",
        "created_at",
        "modified_at",
        "change_key",
    }


@pytest.mark.parametrize(
    "change,fields",
    [
        ({"IsCancelled": True}, ["is_cancelled"]),
        ({"IsAllDay": True}, ["is_all_day"]),
        ({"SeriesMasterId": "master-2"}, ["recurrence_master_id"]),
        ({"Attendees": []}, ["attendee_count", "attendees"]),
        ({"Body": {"ContentType": "HTML", "Content": "<p>Other</p>"}}, ["body"]),
        ({"Subject": "Other title"}, ["subject"]),
    ],
)
def test_each_compared_field_is_seen_to_differ(old, again, graph_read, change, fields):
    old.return_value = again.return_value = full()
    graph_read.return_value = graphed(full(**change))
    calendar_export.get_event_body("ev-1")
    (e,) = events()
    assert (e["outcome"], sorted(e["fields"])) == ("mismatch", fields)


def test_a_field_is_compared_as_soon_as_the_graph_cli_sends_it(old, again, graph_read):
    old.return_value = again.return_value = full()
    graph_read.return_value = full(LastModifiedDateTime="2026-01-02T00:00:00.0000000Z")
    calendar_export.get_event_body("ev-1")
    graph_read.return_value = full(
        ResponseStatus={"Response": "Declined"},
        CreatedDateTime="2025-01-01T00:00:00Z",
        LastModifiedDateTime="2025-01-01T00:00:00Z",
        **{"@odata.etag": 'W/"other"'},
    )
    calendar_export.get_event_body("ev-1")
    same, other = events()
    assert (same["outcome"], same["not_comparable"]) == ("match", [])
    assert sorted(other["fields"]) == ["change_key", "created_at", "modified_at", "response_status"]


def test_a_listed_change_key_is_compared_when_both_listings_have_it(old, again, graph_list):
    old.return_value = [listed()]
    again.return_value = full()
    graph_list.return_value = [graphed(full()) | {"@odata.etag": 'W/"other"'}]
    calendar_export.list_events(SINCE, UNTIL)
    (e,) = events()
    assert (e["outcome"], e["fields"]) == ("mismatch", ["change_key"])


def test_attendees_in_another_order_match(old, graph_read):
    pat, sam = (
        {"EmailAddress": {"Name": n, "Address": f"{n}@example.com"}, "Status": {"Response": "None"}}
        for n in ("pat", "sam")
    )
    old.return_value = full(Attendees=[pat, sam])
    graph_read.return_value = graphed(full(Attendees=[sam, pat]))
    calendar_export.get_event_body("ev-1")
    assert events()[0]["outcome"] == "match"


def test_the_file_holds_no_content(old, again, graph_read):
    old.return_value = again.return_value = full()
    graph_read.return_value = graphed(
        full(Subject="Private title", Attendees=[], Body={"Content": "<p>Private text</p>"})
    )
    calendar_export.get_event_body("ev-1")
    graph_read.side_effect = GraphCliError(1, "Request to /users/pat@example.com failed")
    calendar_export.get_event_body("ev-1")
    text = (config.DATA_ROOT / EVENTS).read_text()
    for word in ("Widget", "Private", "Secret", "example.com", "Sample", "Room A"):
        assert word not in text


@pytest.mark.parametrize(
    "failure,reason",
    [
        (GraphCliError(1, "boom"), "error"),
        (subprocess.TimeoutExpired("g", 30), "timeout"),
        (ValueError("shape"), "unexpected"),
    ],
)
def test_a_graph_failure_never_reaches_the_sync(old, graph_list, graph_read, failure, reason):
    graph_list.side_effect = graph_read.side_effect = failure
    old.return_value = [listed()]
    assert calendar_export.list_events(SINCE, UNTIL) == [listed()]
    old.return_value = full()
    assert calendar_export.get_event_body("ev-1") == full()
    assert [(e["outcome"], e["reason"]) for e in events()] == [("graph_error", reason)] * 2


def test_an_unwritable_log_never_reaches_the_sync(old, graph_read, monkeypatch, tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("")
    monkeypatch.setattr(config, "DATA_ROOT", blocked)
    old.return_value = full()
    graph_read.return_value = graphed(full())
    assert calendar_export.get_event_body("ev-1") == full()


def test_a_lost_graph_sign_in_stops_the_shadow_for_the_run(old, graph_read):
    old.return_value = full()
    graph_read.side_effect = GraphCliAuthRequired("sign in")
    for _ in range(3):
        calendar_export.get_event_body("ev-1")
    assert graph_read.call_count == 1
    assert [(e["outcome"], e["reason"]) for e in events()] == [("graph_error", "auth")]


def test_the_shadow_stops_once_its_time_is_spent(old, graph_read, monkeypatch):
    monkeypatch.setenv("SB_CAL_SHADOW_BUDGET_SEC", "50")
    now = [0.0]
    monkeypatch.setattr(calendar_shadow, "_clock", lambda: now[0])

    def slow(event_id, timeout_sec):
        assert timeout_sec <= 50 - now[0]
        now[0] += timeout_sec
        raise subprocess.TimeoutExpired("g", timeout_sec)

    graph_read.side_effect = slow
    old.return_value = full()
    for _ in range(5):
        calendar_export.get_event_body("ev-1")
    assert now[0] == 50
    assert [e["outcome"] for e in events()] == ["graph_error", "graph_error", "skipped"]


def test_the_old_clis_lost_login_still_raises(old, graph_list, graph_read):
    old.side_effect = OutlookCliAuthRequired("x")
    with pytest.raises(OutlookCliAuthRequired):
        calendar_export.list_events(SINCE, UNTIL)
    with pytest.raises(OutlookCliAuthRequired):
        calendar_export.get_event_body("ev-1")
    graph_list.assert_not_called()
    graph_read.assert_not_called()
