"""Adapter that answers teams-cli's read verbs through the Graph CLI.

graph_cli.py does this for mail; teams_shadow.py is the only caller of this one. The
Graph CLI's commands, as version 2.8.1 answers them:

    teams list --top N --json                        -> {"data": [{"id", "name"}]}
    teams channels list --team T --top N --json      -> {"data": [{"id", "name"}]}
    teams chats list --top N --json                  -> {"data": [{"id", "type", "title",
                                                        "members": <count>, "lastMessage"}]}
    teams chats read <id> --json                     -> that row plus "membersDetail"
    teams chats messages <id> --top N --format html  -> {"data": [{"id", "createdUtc", "from",
                                                        "fromId", "type", "body", "edited"}]}
    teams channels messages --team T --channel C ... -> the same rows, each with "replies"
    "nextSkip" beside "data" says that more rows follow.
    config get timezone                              -> a zone's name, or "(not set)"

"createdUtc" is in UTC on every host. "lastMessage" and "edited" name no zone: they are in
the CLI's configured one, which TZ does not override, or in TZ when none is configured.

Chat, channel and message ids are teams-cli's. The rest is translated here, except what
the Graph CLI does not give, which a live mode would have to settle first:

  - a quoted reply's quote, and the whole text of a forwarded message: the body holds an
    empty <attachment> in its place;
  - the content of a system message (who joined, who was on a call): its event name only;
  - the sender of a system message or of an app;
  - the files sent with a message (properties.files): their names, no address;
  - when a message was deleted, its version and its reactions;
  - some notices: no row at all for FileAdd and TopicTopicUpdated, and now and then none
    for a member added or removed;
  - the title, the members and the messages of a chat whose type it calls "other";
  - a chat's members in the listing: a count, so their MRIs cost one read a chat.
"""

from __future__ import annotations

import os
import re
import subprocess
from datetime import UTC, datetime, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from src.export.graph_cli import GraphCliUnsupported, _binary, _flags, _run, _spawn
from src.export.teams_export import _holds_markup

# Each event name seen on both sides, and the type the chat service gives the same
# message. Another name becomes ThreadActivity/<Name>: still a system message, and a
# message_type mismatch in the shadow, which is how it gets its line here.
EVENT_TYPES = {
    "callEnded": "Event/Call",
    "callStarted": "Event/Call",
    "callRecording": "RichText/Media_CallRecording",
    "callTranscript": "RichText/Media_CallTranscript",
    "channelDescriptionUpdated": "ThreadActivity/TopicDescriptionUpdated",
    "channelRenamed": "ThreadActivity/SpaceThreadChannelRenamed",
    "channelSetAsFavoriteByDefault": "ThreadActivity/UpdateFavDefault",
    "chatRenamed": "ThreadActivity/TopicUpdate",
    "conversationMemberRoleUpdated": "ThreadActivity/RoleUpdate",
    "meetingPolicyUpdated": "ThreadActivity/MeetingPolicyUpdated",
    "membersAdded": "ThreadActivity/AddMember",
    "membersDeleted": "ThreadActivity/DeleteMember",
    "membersJoined": "ThreadActivity/MemberJoined",
    "membersLeft": "ThreadActivity/MemberLeft",
    "messagePinned": "ThreadActivity/PinnedItemsUpdate",
    "teamArchived": "ThreadActivity/ThreadArchivalUpdate",
    "teamDescriptionUpdated": "ThreadActivity/SpaceDescriptionUpdated",
    "teamJoiningEnabled": "ThreadActivity/JoiningEnabledUpdate",
    "teamRenamed": "ThreadActivity/SpaceTopicUpdated",
    "teamsAppInstalled": "ThreadActivity/AddCustomApp",
    "teamsAppRemoved": "ThreadActivity/DeleteCustomApp",
}

_EVERY = "500"  # teams, and channels of a team: one call takes them all

_EMOJI = re.compile(r"<emoji\b([^>]*)>(?:\s*</emoji>)?", re.IGNORECASE)
_CODE_BLOCK = re.compile(r"<(/?)codeblock\b[^>]*>", re.IGNORECASE)
_ALT = re.compile(r'\balt="([^"]*)"', re.IGNORECASE)


def _emoji_as_image(tag: re.Match[str]) -> str:
    """The chat service writes an emoji as an image whose alt text is the character,
    which html_text shows; an <emoji> element would show nothing."""
    alt = _ALT.search(tag.group(1))
    return f'<img alt="{alt.group(1)}">' if alt else ""


def seven_digits(stamp: str) -> str:
    """A UTC time with the seven fraction digits the chat service writes."""
    whole, _, fraction = stamp.rstrip("Z").partition(".")
    return f"{whole}.{fraction:0<7}Z"


def configured_zone(timeout_sec: int) -> tzinfo:
    """The zone the Graph CLI writes its zone-less times in. With none configured, or one
    that cannot be read, that is UTC, which _run sets as TZ."""
    try:
        cmd = [_binary(), "config", "get", "timezone"]
        res = _spawn(cmd, timeout_sec=timeout_sec, env={**os.environ, "TZ": "UTC"})
        return ZoneInfo(res.stdout.strip()) if res.returncode == 0 else UTC
    except (GraphCliUnsupported, OSError, subprocess.SubprocessError, KeyError, ValueError):
        return UTC  # "(not set)" is no zone's name either


def _minute(stamp: str, zone: tzinfo) -> datetime:
    """A 'YYYY-MM-DD HH:mm' of the Graph CLI, in UTC. In the hour that the clocks repeat in
    autumn it can mean two times, and the first is taken."""
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=zone).astimezone(UTC)


def _message(row: dict, zone: tzinfo, *, post: bool = False) -> dict:
    kind = row.get("type")
    body = row.get("body") or ""
    properties: dict[str, str] = {}
    if row.get("edited"):
        properties["edittime"] = str(int(_minute(row["edited"], zone).timestamp() * 1000))
    if kind == "event":
        message_type = EVENT_TYPES.get(body, f"ThreadActivity/{body[:1].upper()}{body[1:]}")
    elif kind == "deleted":
        # No time of deletion is given, so the message's own stands in: enough to say
        # that it is deleted, not to say that this copy is later than a stored one.
        message_type = "RichText/Html"
        properties["deletetime"] = str(row["id"])
        body = ""
    else:
        message_type = "RichText/Html" if _holds_markup(body) else "Text"
        body = _CODE_BLOCK.sub(r"<\1pre>", _EMOJI.sub(_emoji_as_image, body))
    created = row.get("createdUtc") or ""
    return {
        "id": row["id"],
        "messagetype": message_type,
        "content": body,
        "imdisplayname": row.get("from") or None,
        "from": f"8:orgid:{row['fromId']}" if row.get("fromId") else None,
        # The channel service gives a post's time as it is; every other one is padded.
        "composetime": created if post or not created else seven_digits(created),
        "properties": properties,
    }


def _post(row: dict, zone: tzinfo) -> dict:
    replies = [_message(r, zone) for r in row.get("replies") or []]
    message = _message(row, zone, post=True)
    times = [message["composetime"], *(r["composetime"] for r in replies)]
    return {
        "id": row["id"],
        "latestMessageTime": max(seven_digits(t) for t in times),
        "message": message,
        "replies": {"messages": replies},
    }


def _chat(row: dict, zone: tzinfo) -> dict:
    last = row.get("lastMessage")
    kind = row.get("type")
    return {
        "id": row["id"],
        # The Graph CLI titles a one-on-one chat with the other person's name.
        "title": None if kind == "1:1" else (row.get("title") or None),
        # "other" is a kind the Graph CLI does not know: meetings to teams-cli, listed
        # without members or title, and refused (403) when read.
        "chatType": "meeting" if kind in ("meeting", "other") else "chat",
        "isOneOnOne": kind == "1:1",
        "isOther": kind == "other",
        "members": [],
        "memberCount": row.get("members"),
        "lastMessage": {"composeTime": _minute(last, zone).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")}
        if last
        else None,
    }


def read_chat(chat_id: str, timeout_sec: int, zone: tzinfo = UTC) -> dict:
    """One chat as teams-cli lists it, with the MRIs of its members who are people."""
    row = _run(["teams", "chats", "read", chat_id], timeout_sec, unwrap=False)["data"]
    members = [
        {"mri": f"8:orgid:{m['userId']}"} for m in row.get("membersDetail") or [] if m.get("userId")
    ]
    return {**_chat(row, zone), "members": members}


def translate(args: list[str], timeout_sec: int = 60, zone: tzinfo = UTC) -> Any:
    """Answer one teams-cli read through the Graph CLI, in teams-cli's shape.

    `zone` is configured_zone(). `complete` is False when more rows follow the ones returned. --until is refused: the
    Graph CLI filters by a date to the minute in its own zone, and no caller needs it.
    """
    verb = args[0] if args else ""
    _, flags = _flags(args[1:])
    if "until" in flags or "max-pages" in flags:
        raise GraphCliUnsupported(f"{verb} --until")

    def rows(*command: str) -> tuple[list[dict], bool]:
        out = _run(["teams", *command], timeout_sec, unwrap=False)
        return out["data"], not out.get("nextSkip")

    def named(*command: str) -> list[dict]:
        found, _ = rows(*command, "--top", _EVERY)
        return [{"id": r["id"], "displayName": r.get("name") or ""} for r in found]

    size = str(flags.get("page-size") or 50)
    if verb == "list-teams":
        return {"teams": named("list")}
    if verb == "list-channels" and flags.get("team-id"):
        return {"channels": named("channels", "list", "--team", str(flags["team-id"]))}
    if verb == "list-chats":
        found, complete = rows("chats", "list", "--top", str(flags.get("limit") or 100))
        return {"chats": [_chat(r, zone) for r in found], "complete": complete}
    if verb == "list-messages" and flags.get("chat"):
        found, complete = rows(
            "chats", "messages", str(flags["chat"]), "--top", size, "--format", "html"
        )
        return {"messages": [_message(r, zone) for r in found], "complete": complete}
    if verb == "list-messages" and flags.get("team") and flags.get("channel"):
        where = ["--team", str(flags["team"]), "--channel", str(flags["channel"])]
        found, complete = rows("channels", "messages", *where, "--top", size, "--format", "html")
        return {"posts": [_post(r, zone) for r in found], "complete": complete}
    raise GraphCliUnsupported(verb or "no verb")
