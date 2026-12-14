"""SB_TEAMS_BACKEND=shadow: teams-cli answers, and a sample is read again through the
Graph CLI after the sync's own work, compared as the store would hold it, and logged.

Every id, name and text here is invented.
"""

import json
import subprocess
from datetime import UTC
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from src import config
from src.export import teams_cli, teams_graph, teams_shadow
from src.export.graph_cli import GraphCliAuthRequired, GraphCliError
from tests.patching import unset_env

CHAT = "19:invented@thread.v2"
USER = "aaaaaaaa-0000-4000-8000-000000000001"
EVENTS = config.DATA_ROOT / "teams_backend_events.jsonl"
CHAT_ARGS = ["list-messages", "--page-size", "200", "--chat", CHAT]


def _events():
    if not EVENTS.exists():
        return []
    return [json.loads(line) for line in EVENTS.read_text().splitlines()]


def _units():
    return [e for e in _events() if e["backend"] == "shadow"]


@pytest.fixture(autouse=True)
def shadow(monkeypatch):
    EVENTS.unlink(missing_ok=True)
    monkeypatch.setenv("SB_TEAMS_BACKEND", "shadow")
    monkeypatch.setenv("SB_TEAMS_SHADOW_EVERY", "1")
    monkeypatch.setattr(teams_graph, "configured_zone", lambda timeout_sec: UTC)
    teams_shadow.reset()
    yield
    teams_shadow.reset()
    EVENTS.unlink(missing_ok=True)


def _old(n=1, **over):
    """A chat message as teams-cli gives it."""
    return {
        "id": f"179611560000{n}",
        "messagetype": "RichText/Html",
        "content": f"<p>secret text {n}</p>",
        "imdisplayname": "Alpha, Al",
        "from": f"https://example.invalid/v1/users/ME/contacts/8:orgid:{USER}",
        "composetime": f"2026-12-01T09:0{n}:00.1000000Z",
        "version": str(1796115600100 + 60_000 * n),
        "properties": {},
        **over,
    }


def _new(n=1, **over):
    """The same message as the Graph CLI gives it."""
    return {
        "id": f"179611560000{n}",
        "createdUtc": f"2026-12-01T09:0{n}:00.1Z",
        "from": "Alpha, Al",
        "fromId": USER,
        "type": "message",
        "body": f"<p>secret text {n}</p>",
        "edited": "",
        "deletedDateTime": "",
        "lastModifiedDateTime": f"2026-12-01T09:0{n}:00.1Z",
        "files": [],
        **over,
    }


def _compare(old, new, *, again=None, args=CHAT_ARGS, more=False):
    """One sampled read through the whole shadow; the one line it left."""
    teams_shadow.note(args, old)
    answer = {"data": new, **({"nextSkip": len(new)} if more else {})}
    with (
        patch.object(teams_graph, "_run", return_value=answer),
        patch.object(teams_cli, "run_teams_cli", return_value=again if again else old),
    ):
        teams_shadow.run(30)
    (event,) = _units()
    return event


def test_agreement_is_a_match():
    event = _compare({"messages": [_old(1), _old(2)]}, [_new(2), _new(1)])
    assert event["outcome"] == "match" and event["count"] == 2
    assert event["verb"] == "chat-messages" and event["unit"] == CHAT
    assert "known" not in event


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"fromId": "bbbbbbbb-0000-4000-8000-000000000002"}, "sender_mri"),
        ({"from": "Beta, Bo"}, "sender_name"),
        ({"createdUtc": "2026-12-01T09:01:00.2Z"}, "composed_at"),
        ({"type": "event", "body": "callEnded"}, "is_system"),
        ({"body": "<p>other words</p>"}, "content_text"),
        ({"type": "deleted", "body": ""}, "deleted"),
        ({"edited": "2026-12-01 09:05"}, "edited"),
        ({"lastModifiedDateTime": "2026-12-01T09:01:00.2Z"}, "version"),
        ({"files": [{"name": "a.pdf", "contentUrl": "https://files.invalid/a.pdf"}]}, "files"),
    ],
)
def test_each_field_that_differs_is_named(change, field):
    event = _compare({"messages": [_old()]}, [_new(**change)])
    assert event["outcome"] == "mismatch"
    assert event["fields"][field] == 1


def test_the_log_holds_no_text_and_no_name():
    _compare({"messages": [_old()]}, [_new(body="<p>other words</p>", **{"from": "Beta, Bo"})])
    written = EVENTS.read_text()
    for private in ("secret", "other words", "Alpha", "Beta", USER):
        assert private not in written
    (diff, _) = _units()[0]["diffs"]
    assert set(diff) == {"id", "field", "teams_cli", "graph"}
    assert diff["teams_cli"] != diff["graph"]


def test_a_message_only_one_side_has_is_a_mismatch():
    event = _compare({"messages": [_old(1), _old(2)]}, [_new(1), _new(3)])
    assert event["outcome"] == "mismatch"
    assert event["only_teams_cli"] == ["1796115600002"]
    assert event["only_graph"] == ["1796115600003"]


def test_a_message_that_arrived_after_the_first_read_is_not_a_mismatch():
    late = _new(3, createdUtc="2999-01-01T00:00:00Z")
    event = _compare({"messages": [_old(1)]}, [late, _new(1)])
    assert event["outcome"] == "match" and event["newer"] == 1


def test_only_the_span_both_reads_cover_is_compared():
    # The Graph CLI's page ends at message 2, so message 1 is past it, not missing.
    event = _compare({"messages": [_old(1), _old(2), _old(3)]}, [_new(3), _new(2)], more=True)
    assert event["outcome"] == "match" and event["count"] == 1


def test_a_change_between_the_two_reads_settles_on_a_second_read():
    edit = {"edittime": "1796115912345"}
    changed = {
        "messages": [_old(content="<p>edited</p>", properties=edit, version="1796115912345")]
    }
    new = [
        _new(
            body="<p>edited</p>",
            edited="2026-12-01 09:05",
            lastModifiedDateTime="2026-12-01T09:05:12.345Z",
        )
    ]
    event = _compare({"messages": [_old()]}, new, again=changed)
    assert event["outcome"] == "match" and event["settled"] is True


FORWARD = '<blockquote itemtype="http://example.invalid/Forward">\n<p>passed on</p>\n</blockquote>'
NEW_FORWARD = (
    "<blockquote><div>[forwarded, 2026-11-30 08:15]</div><div><p>passed on</p>\n</div></blockquote>"
)
QUOTE = (
    '<blockquote itemscope itemtype="http://example.invalid/Reply" itemid="77">'
    '<strong itemprop="mri">Beta, Bo</strong><span itemprop="time" itemid="77"></span>'
    '<p itemprop="preview">earlier</p></blockquote>\n'
)
NEW_QUOTE = "<blockquote><div>[quote from Beta, Bo]</div><div>earlier</div></blockquote>\n"
FILE = {"name": "a.pdf", "contentUrl": "https://files.invalid/a.pdf"}


def _old_files(*files):
    return {"properties": {"files": json.dumps(list(files))}}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ({"content": QUOTE + "<p>agreed</p>"}, {"body": NEW_QUOTE + "<p>agreed</p>"}),
        ({"content": FORWARD}, {"body": NEW_FORWARD}),
        (
            _old_files({"title": "a.pdf", "objectUrl": "https://files.invalid/a.pdf"}),
            {"files": [FILE], "body": '<p>secret text 1</p><attachment id="x"></attachment>'},
        ),
        # A link to a message elsewhere, and a recording: in teams-cli's list, with no address.
        (_old_files({"title": "x", "fileType": "deeplink"}, {"fileName": "y"}), {}),
        (
            {"properties": {"deletetime": "1796116020500"}, "version": "1796116020500"},
            {
                "type": "deleted",
                "body": "",
                "deletedDateTime": "2026-12-01T09:07:00.5Z",
                "lastModifiedDateTime": "2026-12-01T09:07:00.5Z",
            },
        ),
        (
            # The edit is given to the minute; a later reaction moves the version alone.
            {"properties": {"edittime": "1796115912345"}, "version": "1796115999000"},
            {"edited": "2026-12-01 09:05", "lastModifiedDateTime": "2026-12-01T09:06:39Z"},
        ),
    ],
)
def test_quotes_forwards_files_and_times_agree_with_nothing_excused(old, new):
    event = _compare({"messages": [_old(**old)]}, [_new(**new)])
    assert event["outcome"] == "match" and "known" not in event


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [
        ({"content": QUOTE}, {"body": NEW_QUOTE.replace("earlier", "earl")}, "content_text"),
        ({"content": QUOTE}, {"body": NEW_QUOTE.replace("Beta", "Gamma")}, "content_text"),
        ({"content": FORWARD}, {"body": NEW_FORWARD.replace("passed", "handed")}, "content_text"),
        # What version 2.8.1 gave for both.
        ({"content": QUOTE}, {"body": '<attachment id="77"></attachment>'}, "content_text"),
        ({"content": FORWARD}, {"body": '<attachment id="77"></attachment>'}, "content_text"),
        (
            _old_files({"title": "a.pdf", "objectUrl": "https://files.invalid/b.pdf"}),
            {"files": [FILE]},
            "files",
        ),
        (
            {"properties": {"deletetime": "1796116020500"}},
            {"type": "deleted", "body": "", "deletedDateTime": "2026-12-01T09:07:00.4Z"},
            "deleted",
        ),
        ({"properties": {"edittime": "1796115912345"}}, {"edited": "2026-12-01 09:06"}, "edited"),
    ],
)
def test_a_difference_in_a_quote_a_forward_a_file_or_a_time_is_a_mismatch(old, new, field):
    event = _compare({"messages": [_old(**old)]}, [_new(**new)])
    assert event["outcome"] == "mismatch" and event["fields"][field] == 1
    assert "known" not in event


@pytest.mark.parametrize(
    ("old", "new", "known"),
    [
        ({"from": "28:app-1"}, {"fromId": ""}, {"app_sender": 1}),
        ({"messagetype": "Text"}, {}, {"text_or_html": 1}),
        (
            {"messagetype": "Event/Call", "content": "<ended/><partlist></partlist>"},
            {"type": "event", "body": "callEnded", "fromId": "", "from": ""},
            {"event_content": 1, "event_sender": 1},
        ),
    ],
)
def test_what_the_graph_cli_cannot_give_is_counted_apart(old, new, known):
    event = _compare({"messages": [_old(**old)]}, [_new(**new)])
    assert event["outcome"] == "match" and event["known"] == known


TOKEN_NAME = {"imdisplayname": None, "fromDisplayNameInToken": "Alpha, Al"}


def test_a_name_teams_cli_has_in_the_token_alone_may_be_blank():
    event = _compare({"messages": [_old(**TOKEN_NAME)]}, [_new(**{"from": ""})])
    assert event["outcome"] == "match" and event["known"] == {"sender_name_blank_on_graph": 1}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ({}, {"from": ""}),  # teams-cli's message names the sender itself
        (TOKEN_NAME, {"from": "Beta, Bo"}),
        (TOKEN_NAME, {"from": "", "fromId": "bbbbbbbb-0000-4000-8000-000000000002"}),
        (TOKEN_NAME, {"from": "", "fromId": ""}),
    ],
)
def test_any_other_missing_or_different_name_is_a_mismatch(old, new):
    event = _compare({"messages": [_old(**old)]}, [_new(**new)])
    assert event["outcome"] == "mismatch" and event["fields"]["sender_name"] == 1
    assert "known" not in event


CHANNEL_ARGS = ["list-messages", "--team", "t", "--channel", "19:c@thread.tacv2"]


def _page(args, rows):
    """The Graph CLI's page of `rows`, as long as it was asked for."""
    size = int(args[args.index("--top") + 1])
    return {"data": rows[:size], **({"nextSkip": size} if len(rows) > size else {})}


def _compare_channel(found):
    """20 posts of teams-cli's against a Graph page of 60, whose place 25 is `found`."""

    def minute(n):
        return {"createdUtc": f"2026-12-01T0{n // 60}:{n % 60:02}:00Z", "id": str(1000 + n)}

    posts = [
        {"id": p["id"], "message": p, "replies": {"messages": []}}
        for p in (
            _old(id=str(1000 + n), composetime=f"2026-12-01T01:{n - 60:02}:00Z", content="<p>x</p>")
            for n in range(99, 79, -1)
        )
    ]
    rows = [_new(**minute(n), body="<p>x</p>") for n in range(99, 39, -1)]
    moved = rows.pop(10)
    if found:
        rows.insert(25, moved)
    teams_shadow.note(CHANNEL_ARGS, {"posts": posts})
    with (
        patch.object(teams_graph, "_run", side_effect=lambda args, *a, **k: _page(args, rows)),
        patch.object(teams_cli, "run_teams_cli", return_value={"posts": posts}),
    ):
        teams_shadow.run(30)
    (event,) = _units()
    return event, moved["id"]


def test_a_thread_further_down_the_graph_clis_page_is_found():
    event, _ = _compare_channel(found=True)
    assert event["outcome"] == "match" and event["count"] == 20


def test_a_thread_the_graph_cli_does_not_give_is_still_a_mismatch():
    event, gone = _compare_channel(found=False)
    assert event["outcome"] == "mismatch" and event["only_teams_cli"] == [gone]


@pytest.mark.parametrize(
    ("message_type", "outcome"),
    [("ThreadActivity/FileAdd", "match"), ("Event/Call", "mismatch")],
)
def test_only_a_notice_may_be_absent_from_the_graph_cli(message_type, outcome):
    notice = _old(2, messagetype=message_type, content="<x></x>")
    event = _compare({"messages": [_old(1), notice]}, [_new(1)])
    assert event["outcome"] == outcome
    assert event.get("known", {}) == ({"event_absent": 1} if outcome == "match" else {})


def test_a_channel_is_compared_with_its_replies():
    post = _old(1)
    reply = {**_old(2), "composeTime": "2026-12-01T09:02:00.1000000Z"}
    post["composetime"] = "2026-12-01T09:01:00.1Z"
    old = {"posts": [{"id": post["id"], "message": post, "replies": {"messages": [reply]}}]}
    args = ["list-messages", "--team", "t", "--channel", "19:c@thread.tacv2"]
    event = _compare(old, [{**_new(1), "replies": [_new(2)]}], args=args)
    assert event["verb"] == "channel-messages" and event["outcome"] == "match"
    assert event["count"] == 2


def _old_chat(i, **over):
    return {
        "id": f"19:c{i}@thread.v2",
        "title": f"Topic {i}",
        "chatType": "chat",
        "isOneOnOne": False,
        "members": [{"mri": f"8:orgid:u{n}"} for n in range(3)],
        "lastMessage": {"composeTime": f"2026-12-0{i}T09:00:30.1230000Z"},
        **over,
    }


def _new_chat(i, **over):
    return {
        "id": f"19:c{i}@thread.v2",
        "title": f"Topic {i}",
        "type": "group",
        "members": 3,
        "lastMessage": f"2026-12-0{i} 09:00",
        **over,
    }


def _discover(old, new, members=3):
    teams_shadow.note(["list-chats"], {"chats": old})
    detail = [{"userId": f"u{n}"} for n in range(members)]

    def answer(args, timeout_sec, unwrap=True):
        if args[2] == "read":
            row = {**_new_chat(1), "id": args[3]}
            return {"data": {**row, "membersDetail": detail}}
        return {"data": new, "nextSkip": len(new)}

    with (
        patch.object(teams_graph, "_run", side_effect=answer),
        patch.object(teams_cli, "run_teams_cli", return_value={"chats": old}),
    ):
        teams_shadow.run(30)
    return {e["verb"]: e for e in _units()}


def test_the_chat_listing_and_a_members_list_match():
    got = _discover([_old_chat(1), _old_chat(2), _old_chat(3)], [_new_chat(3), _new_chat(2)])
    assert got["list-chats"]["outcome"] == "match" and got["list-chats"]["count"] == 2
    assert got["chat-members"]["outcome"] == "match"


def test_the_chat_listing_names_what_differs():
    got = _discover([_old_chat(3)], [_new_chat(3, title="Renamed", lastMessage="2026-12-03 08:00")])
    assert got["list-chats"]["fields"] == {"topic": 1, "last_message_at": 1}
    assert "Renamed" not in EVENTS.read_text()


def test_listing_times_in_the_hosts_zone_match_and_the_zone_is_read_once():
    zone = MagicMock(return_value=ZoneInfo("Europe/Athens"))
    with patch.object(teams_graph, "configured_zone", zone):
        got = _discover(
            [_old_chat(2), _old_chat(3)],
            [
                _new_chat(3, lastMessage="2026-12-03 11:00"),
                _new_chat(2, lastMessage="2026-12-02 11:00"),
            ],
        )
    assert got["list-chats"]["outcome"] == "match" and got["list-chats"]["count"] == 2
    assert zone.call_count == 1
    assert _events()[-1]["zone"] == "Europe/Athens"


def test_a_chat_the_graph_cli_only_lists_may_lack_its_title():
    got = _discover(
        [_old_chat(3, chatType="meeting")], [_new_chat(3, type="other", title="", members=0)]
    )
    assert got["list-chats"]["outcome"] == "match"
    assert got["list-chats"]["known"] == {"other_chat_topic": 1}


def test_a_chat_missing_from_either_listing_is_a_mismatch():
    got = _discover([_old_chat(2), _old_chat(3)], [_new_chat(4), _new_chat(2), _new_chat(1)])
    assert got["list-chats"]["only_teams_cli"] == ["19:c3@thread.v2"]
    assert got["list-chats"]["only_graph"] == ["19:c1@thread.v2", "19:c4@thread.v2"]


def test_a_member_one_side_lacks_is_a_mismatch():
    got = _discover([_old_chat(3)], [_new_chat(3)], members=2)
    assert got["chat-members"]["fields"] == {"member_mris": 1}


def test_teams_and_channels_are_compared():
    teams_shadow.note(["list-teams"], {"teams": [{"id": "t", "displayName": "T"}]})
    teams_shadow.note(
        ["list-channels", "--team-id", "t"], {"channels": [{"id": "c", "displayName": "C"}]}
    )
    answers = [{"data": [{"id": "t", "name": "T"}]}, {"data": [{"id": "c", "name": "Other"}]}]
    with (
        patch.object(teams_graph, "_run", side_effect=answers),
        patch.object(
            teams_cli,
            "run_teams_cli",
            return_value={"channels": [{"id": "c", "displayName": "C"}]},
        ),
    ):
        teams_shadow.run(30)
    teams, channels = _units()
    assert teams["outcome"] == "match"
    assert channels["outcome"] == "mismatch" and channels["fields"] == {"name": 1}


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (GraphCliError(1, 'No access to team "Private Name" (403)'), "access"),
        (GraphCliError(4, "Teams is throttling (429)"), "throttled"),
        (GraphCliError(1, "boom"), "error"),
        (ValueError("bad shape"), "unexpected"),
    ],
)
def test_a_graph_failure_is_logged_by_reason_without_its_message(failure, reason):
    teams_shadow.note(CHAT_ARGS, {"messages": [_old()]})
    with patch.object(teams_graph, "_run", side_effect=failure):
        teams_shadow.run(30)
    (event,) = _units()
    assert event["outcome"] == "graph_error" and event["reason"] == reason
    assert "Private Name" not in EVENTS.read_text()


def test_a_lost_sign_in_ends_the_shadow_at_once():
    for n in range(5):
        teams_shadow.note([*CHAT_ARGS[:-1], f"19:{n}@thread.v2"], {"messages": [_old()]})
    with patch.object(teams_graph, "_run", side_effect=GraphCliAuthRequired("expired")) as graph:
        teams_shadow.run(30)
    assert graph.call_count == 1
    assert [e["reason"] for e in _units()] == ["auth"]


def test_a_failing_graph_cli_is_not_asked_for_ever():
    for n in range(10):
        teams_shadow.note([*CHAT_ARGS[:-1], f"19:{n}@thread.v2"], {"messages": [_old()]})
    with patch.object(teams_graph, "_run", side_effect=GraphCliError(4, "down")) as graph:
        teams_shadow.run(30)
    assert graph.call_count == 3


def test_every_call_is_bounded_by_what_is_left_of_the_budget(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(teams_shadow.time, "monotonic", lambda: clock[0])
    for n in range(10):
        teams_shadow.note([*CHAT_ARGS[:-1], f"19:{n}@thread.v2"], {"messages": [_old()]})
    given = []

    def slow(args, timeout_sec, unwrap=True):
        given.append(timeout_sec)
        clock[0] += timeout_sec
        raise subprocess.TimeoutExpired("graph", timeout_sec)

    with patch.object(teams_graph, "_run", side_effect=slow):
        teams_shadow.run(30)
    assert sum(given) <= 30
    # The call the budget cut short says nothing about the Graph CLI.
    assert [e["reason"] for e in _units()] == ["timeout"]


def test_the_units_of_a_run_are_capped(monkeypatch):
    monkeypatch.setenv("SB_TEAMS_SHADOW_UNITS", "2")
    for n in range(10):
        teams_shadow.note([*CHAT_ARGS[:-1], f"19:{n}@thread.v2"], {"messages": [_old()]})
    with patch.object(teams_graph, "_run", return_value={"data": [_new()]}) as graph:
        teams_shadow.run(30)
    assert graph.call_count == 2


def test_one_run_in_three_is_sampled_by_default(monkeypatch):
    unset_env(monkeypatch, "SB_TEAMS_SHADOW_EVERY")
    hours = [teams_shadow.sampled(1_796_000_000 + 3600 * h) for h in range(24)]
    assert sum(hours) == 8
    # The sampled hours move from one day to the next.
    assert hours != [teams_shadow.sampled(1_796_000_000 + 3600 * (24 + h)) for h in range(24)]


def test_an_unsampled_run_keeps_and_calls_nothing(monkeypatch):
    monkeypatch.setattr(teams_shadow, "sampled", lambda now=None: False)
    teams_shadow.note(CHAT_ARGS, {"messages": [_old()]})
    with patch.object(teams_graph, "_run") as graph:
        teams_shadow.run(30)
    graph.assert_not_called()
    assert _events() == []


def test_nothing_raises_out_of_the_shadow():
    teams_shadow.note(["list-chats"], None)
    teams_shadow.note(CHAT_ARGS, {"messages": "not a list"})
    with patch.object(teams_shadow, "_units", side_effect=RuntimeError("bug")):
        teams_shadow.run(30)


def _teams_cli_says(payload):
    return patch.object(
        teams_cli.subprocess,
        "run",
        return_value=MagicMock(returncode=0, stdout=json.dumps(payload), stderr=""),
    )


@pytest.mark.parametrize("backend", [None, "", "teams-cli", "graph", "auto", "shadwo"])
def test_any_other_backend_is_teams_cli_alone(monkeypatch, backend):
    if backend is None:
        unset_env(monkeypatch, "SB_TEAMS_BACKEND")
    else:
        monkeypatch.setenv("SB_TEAMS_BACKEND", backend)
    with _teams_cli_says({"messages": [_old()]}), patch.object(teams_graph, "_run") as graph:
        assert teams_cli.run_teams_cli(CHAT_ARGS) == {"messages": [_old()]}
        teams_shadow.run(30)
    graph.assert_not_called()
    assert _events() == []


def test_under_shadow_teams_cli_still_answers_and_its_read_is_sampled():
    with _teams_cli_says({"messages": [_old()]}) as binary:
        assert teams_cli.run_teams_cli(CHAT_ARGS) == {"messages": [_old()]}
        with patch.object(teams_graph, "_run", return_value={"data": [_new()]}):
            teams_shadow.run(30)
    assert binary.call_count == 1
    assert [e["outcome"] for e in _units()] == ["match"]


def test_a_broken_note_never_costs_the_read():
    with (
        _teams_cli_says({"teams": []}),
        patch.object(teams_shadow, "_keep", side_effect=RuntimeError("bug")),
    ):
        assert teams_cli.run_teams_cli(["list-teams"]) == {"teams": []}
