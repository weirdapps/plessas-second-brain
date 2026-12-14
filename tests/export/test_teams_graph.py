"""teams_graph answers teams-cli's read verbs from the Graph CLI, in teams-cli's shape.

The shapes are those both CLIs gave on 2026-12-14 (Graph CLI 2.12.0); every id, name and
text here is invented.
"""

import json
import subprocess
from datetime import UTC
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from src.export import teams_graph
from src.export.graph_cli import GraphCliUnsupported
from src.export.teams_export import _classify_chat_kind
from tests.patching import unset_env

CHAT = "19:invented@thread.v2"
USER = "aaaaaaaa-0000-4000-8000-000000000001"


def _row(**over):
    row = {
        "created": "2026-12-01 09:00",
        "createdUtc": "2026-12-01T09:00:00.12Z",
        "from": "Alpha, Al",
        "fromId": USER,
        "type": "message",
        "body": "<p>hello</p>",
        "edited": "",
        "deletedDateTime": "",
        "lastModifiedDateTime": "2026-12-01T09:00:00.12Z",
        "files": [],
        "attachments": "",
        "images": 0,
        "importance": "normal",
        "id": "1796115600120",
    }
    return {**row, **over}


def _answer(args, out):
    """translate(args) with the Graph CLI answering `out`; (result, the CLI's arguments)."""
    with patch.object(teams_graph, "_run", return_value=out) as run:
        result = teams_graph.translate(args, 9)
    assert run.call_args.args[1] == 9
    return result, run.call_args.args[0]


def _chat_message(**over):
    result, _ = _answer(["list-messages", "--chat", CHAT], {"data": [_row(**over)]})
    return result["messages"][0]


def test_a_chat_message_takes_teams_clis_keys_sender_form_and_seven_digit_time():
    msg = _chat_message()
    assert msg["id"] == "1796115600120"
    assert msg["from"] == f"8:orgid:{USER}"
    assert msg["imdisplayname"] == "Alpha, Al"
    assert msg["composetime"] == "2026-12-01T09:00:00.1200000Z"
    assert msg["messagetype"] == "RichText/Html"
    assert msg["content"] == "<p>hello</p>"
    assert msg["properties"] == {}


@pytest.mark.parametrize(
    ("given", "padded"),
    [
        ("2026-12-01T09:00:00Z", "2026-12-01T09:00:00.0000000Z"),
        ("2026-12-01T09:00:00.1Z", "2026-12-01T09:00:00.1000000Z"),
        ("2026-12-01T09:00:00.123Z", "2026-12-01T09:00:00.1230000Z"),
    ],
)
def test_times_are_padded_to_seven_digits(given, padded):
    assert _chat_message(createdUtc=given)["composetime"] == padded


def test_keys_a_later_graph_cli_adds_change_nothing():
    assert _chat_message(somethingNew={"a": [1]}) == _chat_message()
    row = _listed(somethingNew="x")
    with patch.object(teams_graph, "_run", return_value={"data": [row], "page": 1}):
        (chat,) = teams_graph.translate(["list-chats"], 9)["chats"]
    assert "somethingNew" not in chat


def test_a_message_with_no_markup_is_text():
    assert _chat_message(body="a < b")["messagetype"] == "Text"


def test_a_sender_that_is_not_a_user_has_no_mri():
    assert _chat_message(fromId="")["from"] is None


def test_an_emoji_keeps_its_character():
    msg = _chat_message(body='<p>ok <emoji id="smile" alt="🙂" title="Smile"></emoji></p>')
    assert msg["content"] == '<p>ok <img alt="🙂"></p>'


def test_a_custom_emoji_keeps_its_name():
    msg = _chat_message(
        body='<p>ok <customemoji id="x1" alt="party" source="https://x.invalid"></customemoji></p>'
    )
    assert msg["content"] == '<p>ok <img alt="party"></p>'


def test_a_quoted_reply_takes_the_chat_services_shape():
    msg = _chat_message(
        body="<blockquote><div>[quote from Beta, Bo]</div><div>earlier\nwords</div></blockquote>\n"
        "<p>agreed</p>"
    )
    assert msg["content"] == (
        "<blockquote><strong>Beta, Bo</strong><p>earlier\nwords</p></blockquote>\n<p>agreed</p>"
    )


@pytest.mark.parametrize("marker", ["[forwarded, 2026-11-30 08:15]", "[forwarded]"])
def test_a_forwarded_message_is_its_text_without_the_graph_clis_line(marker):
    msg = _chat_message(
        body=f"<blockquote><div>{marker}</div><div><p>passed on</p></div></blockquote><p>see</p>"
    )
    assert msg["content"] == "<blockquote><div><p>passed on</p></div></blockquote><p>see</p>"


def test_an_image_in_a_forwarded_message_is_an_image():
    head = "<blockquote><div>[forwarded, 2026-11-30 08:15]</div>"
    msg = _chat_message(body=f"{head}<div><p>[image]</p></div></blockquote><p>[image]</p>")
    assert msg["content"] == (
        '<blockquote><div><p><img alt="image"></p></div></blockquote><p>[image]</p>'
    )


def test_an_emojis_skin_tone_is_given_once():
    msg = _chat_message(body='<p><emoji alt="\U0001f44d\U0001f3fb\U0001f3fb"></emoji></p>')
    assert msg["content"] == '<p><img alt="\U0001f44d\U0001f3fb"></p>'


def test_a_line_someone_typed_is_not_taken_for_the_graph_clis():
    typed = "<p>[forwarded, 2026-11-30 08:15]</p><blockquote>[quote from Beta, Bo]</blockquote>"
    assert _chat_message(body=typed)["content"] == typed


def test_a_file_keeps_its_name_and_address_and_leaves_nothing_in_the_text():
    msg = _chat_message(
        body='here<attachment id="aaaa-1"></attachment>',
        files=[{"name": "plan.xlsx", "contentUrl": "https://files.invalid/plan.xlsx"}],
    )
    assert json.loads(msg["properties"]["files"]) == [
        {"title": "plan.xlsx", "objectUrl": "https://files.invalid/plan.xlsx"}
    ]
    assert msg["content"] == "here"


def test_the_last_change_is_the_version():
    assert _chat_message(lastModifiedDateTime="2026-12-01T09:00:00.05Z")["version"] == (
        "1796115600050"
    )
    assert _chat_message(lastModifiedDateTime="")["version"] is None


def test_a_code_block_stays_a_block_of_its_own():
    msg = _chat_message(body='see<codeblock class="3">x = 1</codeblock>')
    assert msg["content"] == "see<pre>x = 1</pre>"


@pytest.mark.parametrize(
    ("event", "message_type"),
    [
        ("callEnded", "Event/Call"),
        ("callRecording", "RichText/Media_CallRecording"),
        ("membersAdded", "ThreadActivity/AddMember"),
        ("somethingNew", "ThreadActivity/SomethingNew"),
    ],
)
def test_an_event_takes_the_services_system_type(event, message_type):
    msg = _chat_message(type="event", body=event, fromId="", **{"from": ""})
    assert msg["messagetype"] == message_type
    assert msg["content"] == event


def test_an_edit_and_a_delete_are_marked_in_properties():
    edited = _chat_message(edited="2026-12-01 09:05")
    assert edited["properties"] == {"edittime": "1796115900000"}
    deleted = _chat_message(type="deleted", body="", deletedDateTime="2026-12-01T09:07:00.5Z")
    assert deleted["properties"] == {"deletetime": "1796116020500"}
    assert deleted["content"] == ""
    # With no time it is deleted all the same.
    assert _chat_message(type="deleted", body="")["properties"]["deletetime"] == "1796115600120"


def test_a_chat_read_asks_for_html_and_says_when_more_follows():
    result, args = _answer(
        ["list-messages", "--page-size", "5", "--chat", CHAT], {"data": [_row()], "nextSkip": 5}
    )
    assert args == ["teams", "chats", "messages", CHAT, "--top", "5", "--format", "html"]
    assert result["complete"] is False
    result, _ = _answer(["list-messages", "--chat", CHAT], {"data": []})
    assert result == {"messages": [], "complete": True}


def test_paging_back_is_refused_rather_than_answered_short():
    with pytest.raises(GraphCliUnsupported):
        teams_graph.translate(["list-messages", "--until", "x", "--chat", CHAT], 9)


def test_a_channel_post_is_wrapped_and_carries_its_replies():
    reply = _row(id="1796119200000", createdUtc="2026-12-01T10:00:00.5Z", body="yes")
    post = _row(
        subject="", lastActivity="2026-12-01 10:00", replyCount=1, webUrl="", replies=[reply]
    )
    result, args = _answer(
        ["list-messages", "--team", "team-1", "--channel", "19:c@thread.tacv2"], {"data": [post]}
    )
    assert args[:7] == [
        "teams",
        "channels",
        "messages",
        "--team",
        "team-1",
        "--channel",
        "19:c@thread.tacv2",
    ]
    (item,) = result["posts"]
    assert item["id"] == "1796115600120"
    # The channel service gives a post's time as it is and pads a reply's.
    assert item["message"]["composetime"] == "2026-12-01T09:00:00.12Z"
    assert item["latestMessageTime"] == "2026-12-01T10:00:00.5000000Z"
    (said,) = item["replies"]["messages"]
    assert said["id"] == "1796119200000" and said["content"] == "yes"
    assert said["composetime"] == "2026-12-01T10:00:00.5000000Z"


def test_teams_and_channels():
    result, args = _answer(["list-teams"], {"data": [{"id": "t", "name": "Team T"}]})
    assert result == {"teams": [{"id": "t", "displayName": "Team T"}]}
    assert args[:2] == ["teams", "list"]
    result, args = _answer(
        ["list-channels", "--team-id", "t"], {"data": [{"id": "c", "name": "C"}]}
    )
    assert result == {"channels": [{"id": "c", "displayName": "C"}]}
    assert args[:5] == ["teams", "channels", "list", "--team", "t"]


def _listed(**over):
    return {
        "title": "Plan",
        "type": "group",
        "members": 3,
        "lastMessage": "2026-12-01 09:00",
        "id": CHAT,
        **over,
    }


def test_the_chat_listing_gives_kind_title_and_last_message():
    rows = [
        _listed(),
        _listed(type="1:1", title="Beta, Bo", members=2),
        _listed(type="meeting", title="", lastMessage=""),
        _listed(type="other"),
    ]
    result, args = _answer(["list-chats", "--limit", "4"], {"data": rows})
    assert args == ["teams", "chats", "list", "--top", "4"]
    group, one, meeting, other = result["chats"]
    assert group["title"] == "Plan"
    assert group["lastMessage"] == {"composeTime": "2026-12-01T09:00:00.0000000Z"}
    # The listing only counts members; their MRIs take one read a chat (read_chat).
    assert group["members"] == [] and group["memberCount"] == 3
    # teams-cli gives a one-on-one chat no title; the Graph CLI names the other person.
    assert one["title"] is None and one["isOneOnOne"] is True
    assert meeting["title"] is None and meeting["lastMessage"] is None
    assert meeting["chatType"] == "meeting" and other["chatType"] == "meeting"


def test_read_chat_gives_the_members_the_classifier_needs():
    detail = [{"name": "n", "email": "", "userId": f"u{i}", "role": "owner"} for i in range(3)]
    detail.append({"name": "app", "email": "", "userId": "", "role": ""})
    with patch.object(teams_graph, "_run", return_value={"data": _listed(membersDetail=detail)}):
        chat = teams_graph.read_chat(CHAT, 9)
    assert [m["mri"] for m in chat["members"]] == ["8:orgid:u0", "8:orgid:u1", "8:orgid:u2"]
    assert _classify_chat_kind(chat) == "group"


def test_other_verbs_are_refused():
    for args in ([], ["send-message"], ["resolve-mri", "8:orgid:x"]):
        with pytest.raises(GraphCliUnsupported):
            teams_graph.translate(args, 9)


ATHENS = ZoneInfo("Europe/Athens")


@pytest.mark.parametrize(
    ("zone", "given", "utc"),
    [
        (UTC, "2026-12-01 09:00", "2026-12-01T09:00"),
        (ATHENS, "2026-12-01 09:00", "2026-12-01T07:00"),
        (ATHENS, "2026-07-01 00:30", "2026-06-30T21:30"),
        # The clocks go forward at 03:00 and back at 04:00.
        (ATHENS, "2026-03-29 02:59", "2026-03-29T00:59"),
        (ATHENS, "2026-03-29 04:00", "2026-03-29T01:00"),
        (ATHENS, "2026-10-25 02:59", "2026-10-24T23:59"),
        (ATHENS, "2026-10-25 04:00", "2026-10-25T02:00"),
    ],
)
def test_a_listing_time_is_read_in_the_graph_clis_zone(zone, given, utc):
    with patch.object(teams_graph, "_run", return_value={"data": [_listed(lastMessage=given)]}):
        (chat,) = teams_graph.translate(["list-chats"], 9, zone)["chats"]
    assert chat["lastMessage"]["composeTime"] == f"{utc}:00.0000000Z"


def test_an_edit_is_in_the_graph_clis_zone_and_created_utc_is_not():
    row = _row(edited="2026-12-01 11:05")
    with patch.object(teams_graph, "_run", return_value={"data": [{**row, "replies": [row]}]}):
        (msg,) = teams_graph.translate(["list-messages", "--chat", CHAT], 9, ATHENS)["messages"]
        (post,) = teams_graph.translate(
            ["list-messages", "--team", "team-1", "--channel", "c"], 9, ATHENS
        )["posts"]
    for message in (msg, post["message"], *post["replies"]["messages"]):
        assert message["properties"]["edittime"] == "1796115900000"
        assert message["composetime"].startswith("2026-12-01T09:00:00.12")


@pytest.mark.parametrize(
    ("printed", "code", "name"),
    [
        ("Europe/Athens\n", 0, "Europe/Athens"),
        ("(not set)\n", 0, "UTC"),  # 2.8.1
        ("", 0, "UTC"),
        ("No/Such_Zone\n", 0, "UTC"),
        ("Europe\n", 0, "UTC"),
        ("Europe/Athens\n", 1, "UTC"),
    ],
)
def test_the_configured_zone_and_utc_when_there_is_none(monkeypatch, printed, code, name):
    monkeypatch.setenv("GRAPH_CLI_PATH", "/opt/graph-cli")
    done = MagicMock(returncode=code, stdout=printed, stderr="")
    with patch.object(teams_graph, "_spawn", return_value=done) as spawn:
        assert str(teams_graph.configured_zone(9)) == name
    assert spawn.call_args.args[0] == ["/opt/graph-cli", "config", "get", "timezone"]


@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("x", 9)])
def test_a_zone_that_cannot_be_read_is_utc(monkeypatch, failure):
    monkeypatch.setenv("GRAPH_CLI_PATH", "/opt/graph-cli")
    with patch.object(teams_graph, "_spawn", side_effect=failure):
        assert teams_graph.configured_zone(9) is UTC


def test_without_a_graph_cli_the_zone_is_utc_and_the_first_read_says_why(monkeypatch):
    unset_env(monkeypatch, "GRAPH_CLI_PATH")
    assert teams_graph.configured_zone(9) is UTC
    with pytest.raises(GraphCliUnsupported):
        teams_graph.translate(["list-teams"], 9)
