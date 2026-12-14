"""SB_TEAMS_BACKEND=shadow: read a sample of the Teams sync's reads again through the
Graph CLI and log how they compare. teams-cli still answers every call.

The sync is not touched. run_teams_cli hands each answer to note(), which keeps a random
few in memory; run(), after the sync's last stage and with the store closed, repeats them
through teams_graph.py within a time budget and appends one line per comparison to
data/teams_backend_events.jsonl. Nothing here opens brain.db, and nothing raises.

Messages are compared as the store would hold them: each side's payload goes through
teams_export's own _persist_messages into a database in memory, and the rows are
compared. raw_json is not: it is the payload, whose shape differs by design.

What the Graph CLI cannot give (teams_graph's list) would make every system message a
mismatch and bury the real ones. Such a difference is counted apart, under `known`. A quoted
or forwarded text, a file's address and the times of an edit or a delete are compared, and
need version 2.12.0.

The log holds ids, counts, field names and short hashes; never a text, name or address.

Settings, beside SB_TEAMS_BACKEND and GRAPH_CLI_PATH:
  SB_TEAMS_SHADOW_EVERY  compare in one hourly run out of this many (default 3)
  SB_TEAMS_SHADOW_UNITS  most chats and channels whose messages a run compares (default 12)
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import sqlite3
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from typing import Any

from src.export import teams_graph
from src.export.graph_cli import GraphCliAuthRequired, GraphCliError, GraphCliUnsupported
from src.export.teams_export import (
    _classify_chat_kind,
    _payload_message,
    _persist_messages,
    _version_stamp,
)

CALL_TIMEOUT_S = 20.0
MIN_CALL_S = 2.0
MAX_ERRORS_IN_A_ROW = 3
CHAT_MESSAGES = 50
# More than the 20 of teams-cli's page, which is ordered by last activity. The Graph CLI's is
# not quite, so a thread of the one can lie past the same length of the other.
CHANNEL_POSTS = 50
LISTED_CHATS = 100
MEMBER_READS = 2
CHANNEL_READS = 3
# A message composed this close to teams-cli's read, or after it, may have missed it.
LAG = timedelta(seconds=60)

# Both sides' rows, by id: {field: value}.
Rows = dict[str, dict[str, Any]]


@dataclass
class Unit:
    """One teams-cli answer kept for the comparison."""

    args: list[str]
    payload: Any
    read_at: datetime


_kept: dict[str, list[Unit]] = {}
_seen: Counter[str] = Counter()
_closed = False


def reset() -> None:
    """Forget what was kept, and keep again."""
    global _closed
    _kept.clear()
    _seen.clear()
    _closed = False


def _setting(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name) or default))
    except ValueError:
        return default


def enabled() -> bool:
    """Only `shadow` is a mode. graph and auto are not built, so they, like any unknown
    name, leave teams-cli alone."""
    return (os.environ.get("SB_TEAMS_BACKEND") or "").strip().lower() == "shadow"


def sampled(now: float | None = None) -> bool:
    """Whether the run of this hour compares. The day moves the pattern along, so every
    hour of the day has its turn."""
    hour = int((time.time() if now is None else now) // 3600)
    return (hour + hour // 24) % _setting("SB_TEAMS_SHADOW_EVERY", 3) == 0


def _keep(args: list[str], payload: Any) -> None:
    verb = args[0] if args else ""
    if verb == "list-messages":
        verb = "channel-messages" if "--channel" in args else "chat-messages"
    if verb == "list-chats":
        payload = _chats(payload)  # thousands of chats: keep what is compared
    size = {
        "list-teams": 1,
        "list-channels": 1,
        "list-chats": 1,
        "channel-messages": CHANNEL_READS,
        "chat-messages": _setting("SB_TEAMS_SHADOW_UNITS", 12),
    }.get(verb)
    if size is None:
        return
    unit = Unit(list(args), payload, datetime.now(UTC))
    kept = _kept.setdefault(verb, [])
    _seen[verb] += 1
    # Every read of the run is as likely to be kept as any other.
    if len(kept) < size:
        kept.append(unit)
    elif (slot := random.randrange(_seen[verb])) < size:
        kept[slot] = unit


def note(args: list[str], payload: Any) -> None:
    """Offer one teams-cli answer to the sample. Never raises."""
    try:
        if enabled() and not _closed and sampled():
            _keep(args, payload)
    except Exception:  # a shadow must never cost the real call
        pass


def _record(event: dict) -> None:
    from src import config

    event = {"at": datetime.now(UTC).isoformat(timespec="seconds"), **event}
    path = config.DATA_ROOT / "teams_backend_events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event) + "\n")


# --- What is compared -------------------------------------------------------


def _named(payload: Any, key: str) -> Rows:
    return {r["id"]: {"name": r.get("displayName") or ""} for r in payload[key]}


def _chats(payload: Any) -> Rows:
    """Chats as _discover_chat_chats would store them, the time to the minute: the Graph
    CLI gives no seconds."""
    rows: Rows = {}
    for chat in payload["chats"]:
        last = chat.get("lastMessage") or {}
        kind = _classify_chat_kind(chat)
        if kind is None and chat.get("memberCount"):
            # The Graph CLI's listing counts members instead of naming them.
            kind = "group" if chat["memberCount"] >= 3 else None
            kind = "oneOnOne" if chat["memberCount"] == 2 else kind
        mris = [str(m.get("mri", "")) for m in chat.get("members") or [] if isinstance(m, dict)]
        rows[chat["id"]] = {
            "chat_kind": kind,
            "topic": chat.get("title") or None,
            "last_message_at": (last.get("composeTime") or last.get("composetime") or "")[:16],
            "member_mris": sorted(m for m in mris if m.startswith("8:")),
            "_other": chat.get("isOther", False),
        }
    return rows


# The columns teams_export writes. tests/export/test_teams_shadow.py stores through them.
_TABLES = """
CREATE TABLE teams_chats (id INTEGER PRIMARY KEY, last_message_at TEXT, sync_state TEXT);
CREATE TABLE teams_messages (
    id INTEGER PRIMARY KEY, teams_message_id TEXT UNIQUE NOT NULL, chat_id INTEGER,
    thread_id INTEGER, sender_mri TEXT, sender_display_name TEXT, composed_at TEXT,
    message_type TEXT, content_text TEXT, content_html TEXT, parent_message_id TEXT,
    is_system INTEGER, raw_json TEXT
);
"""


def _files(message: dict) -> list[list[str]]:
    """The name and the address of each file sent with a message. teams-cli also lists links
    and recordings here, which have no address."""
    files = (message.get("properties") or {}).get("files") or "[]"
    files = json.loads(files) if isinstance(files, str) else files
    return [
        [f.get("title") or f.get("fileName"), f["objectUrl"]]
        for f in files or []
        if f.get("objectUrl")
    ]


def _messages(payload: Any) -> Rows:
    """The rows the sync would store for this payload, by upstream message id."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_TABLES)
        _persist_messages(conn, 0, payload)
        stored = conn.execute("SELECT * FROM teams_messages").fetchall()
    finally:
        conn.close()
    rows: Rows = {}
    for r in stored:
        message = _payload_message(r["raw_json"])
        properties = message.get("properties") or {}
        rows[r["teams_message_id"].split("::", 1)[1]] = {
            "sender_mri": r["sender_mri"],
            "sender_name": r["sender_display_name"] or None,
            "composed_at": r["composed_at"],
            "message_type": r["message_type"],
            "is_system": r["is_system"],
            "content_text": r["content_text"],
            "parent_message_id": r["parent_message_id"],
            "files": _files(message),
            "version": _version_stamp(message),
            "deleted": int(properties.get("deletetime") or 0),
            # To the minute: the Graph CLI gives no seconds.
            "edited": int(properties.get("edittime") or 0) // 60_000,
            "_name_in_token_only": not (
                message.get("imDisplayName") or message.get("imdisplayname")
            ),
        }
    return rows


_PERSON_TYPES = {"Text", "RichText/Html", "RichText/Media_Card"}


def _known(field: str, a: dict, b: dict) -> str | None:
    """The limit of the Graph CLI that explains this difference in full, or None."""
    if field == "topic":
        return "other_chat_topic" if b["_other"] and b[field] is None else None
    both_system = bool(a.get("is_system") and b.get("is_system"))
    if field == "sender_mri":
        old, new = a[field] or "", b[field]
        if old.startswith("8:teamsvisitor:") and (new or "").startswith("8:orgid:"):
            return "visitor_sender"
        if new is None and both_system:
            return "event_sender"
        return "app_sender" if new is None and old.startswith("28:") else None
    if field == "sender_name":
        if b[field] is not None:
            return None
        if both_system:
            return "event_sender"
        # The same person, whom teams-cli's message names in its token alone.
        same = a["sender_mri"] and a["sender_mri"] == b["sender_mri"]
        return "sender_name_blank_on_graph" if same and a["_name_in_token_only"] else None
    if field == "message_type":
        # Which of the two a message was sent as is not given; its markup decides here.
        return "text_or_html" if {a[field], b[field]} <= _PERSON_TYPES else None
    if field == "content_text":
        return "event_content" if both_system else None
    return None


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()[:12]


def _verdict(ours: Rows, theirs: Rows) -> dict:
    """How two sets of rows compare: ids, field names, hashes and counts."""
    fields: Counter[str] = Counter()
    known: Counter[str] = Counter()
    diffs: list[dict] = []
    for key in sorted(ours.keys() & theirs.keys()):
        a, b = ours[key], theirs[key]
        excused = set()
        for field in a:
            if field.startswith("_") or a[field] == b[field]:
                continue
            why = _known(field, a, b)
            if why:
                excused.add(why)
                continue
            fields[field] += 1
            diffs.append(
                {"id": key, "field": field, "teams_cli": _hash(a[field]), "graph": _hash(b[field])}
            )
        known.update(excused)
    only_ours = []
    for key in sorted(ours.keys() - theirs.keys()):
        # A notice, which no thread or extraction reads. A call or a message that is
        # absent is a mismatch.
        if str(ours[key].get("message_type")).startswith("ThreadActivity/"):
            known["event_absent"] += 1
        else:
            only_ours.append(key)
    only_theirs = sorted(theirs.keys() - ours.keys())
    out: dict[str, Any] = {
        "outcome": "mismatch" if fields or only_ours or only_theirs else "match",
        "count": len(ours.keys() & theirs.keys()),
    }
    if known:
        out["known"] = dict(sorted(known.items()))
    if fields:
        out["fields"] = dict(sorted(fields.items()))
        out["diffs"] = diffs[:20]
    if only_ours:
        out["only_teams_cli"] = only_ours[:50]
    if only_theirs:
        out["only_graph"] = only_theirs[:50]
    return out


def _compare_messages(unit: Unit, answer: dict) -> dict:
    ours, theirs = _messages(unit.payload), _messages(answer)
    recent = teams_graph.seven_digits((unit.read_at - LAG).strftime("%Y-%m-%dT%H:%M:%SZ"))

    def at(row: dict) -> str:
        return teams_graph.seven_digits(row["composed_at"])

    late = [k for k, r in theirs.items() if k not in ours and at(r) >= recent]
    for key in late:
        del theirs[key]

    def activity(rows: Rows) -> dict[str, str]:
        """Each message's place in its listing: its own time in a chat, the newest of
        its thread in a channel, which is listed by thread."""
        newest: dict[str, str] = {}
        for key, row in rows.items():
            thread = row["parent_message_id"] or key
            newest[thread] = max(newest.get(thread, ""), at(row))
        return {key: newest[row["parent_message_id"] or key] for key, row in rows.items()}

    # Compare the span both reads cover. teams-cli's read starts at its oldest row; the
    # Graph CLI's, when more rows follow, somewhere after its oldest.
    mine, yours = activity(ours), activity(theirs)
    start = min(mine.values(), default="")
    after = "" if answer["complete"] else min(yours.values(), default="")
    ours = {k: r for k, r in ours.items() if mine[k] > after}
    theirs = {k: r for k, r in theirs.items() if yours[k] >= start and yours[k] > after}
    verdict = _verdict(ours, theirs)
    return {**verdict, "newer": len(late)} if late else verdict


def _compare_chats(unit: Unit, answer: dict) -> dict:
    ours, theirs = dict(unit.payload), _chats(answer)
    recent = (unit.read_at - LAG).strftime("%Y-%m-%dT%H:%M")
    newer = 0
    for key in list(theirs):
        mine = ours.get(key)
        if theirs[key]["last_message_at"] >= recent and (
            mine is None or mine["last_message_at"] != theirs[key]["last_message_at"]
        ):
            newer += 1
            del theirs[key]
            ours.pop(key, None)
    after = (
        ""
        if answer["complete"]
        else min((r["last_message_at"] for r in theirs.values()), default="")
    )

    # The listing gives no member, and the rest of teams-cli's chats are past its end.
    def bare(row: dict) -> dict:
        return {k: v for k, v in row.items() if k != "member_mris"}

    verdict = _verdict(
        {k: bare(r) for k, r in ours.items() if k in theirs or r["last_message_at"] > after},
        {k: bare(r) for k, r in theirs.items()},
    )
    return {**verdict, "newer": newer} if newer else verdict


# --- Reading and logging ----------------------------------------------------


@dataclass
class Step:
    """One comparison: the Graph CLI's read, and how its answer compares with a unit."""

    verb: str
    name: str
    unit: Unit
    read: Callable[[int], Any]
    compare: Callable[[Unit, Any], dict]


def _messages_step(verb: str, unit: Unit, zone: tzinfo) -> Step:
    size = CHANNEL_POSTS if verb == "channel-messages" else CHAT_MESSAGES
    if verb == "channel-messages":
        name = unit.args[unit.args.index("--channel") + 1]
        where = ["--team", unit.args[unit.args.index("--team") + 1], "--channel", name]
    else:
        name = unit.args[unit.args.index("--chat") + 1]
        where = ["--chat", name]
    args = ["list-messages", "--page-size", str(size), *where]
    return Step(
        verb, name, unit, partial(teams_graph.translate, args, zone=zone), _compare_messages
    )


def _members_step(chat_id: str, unit: Unit, zone: tzinfo) -> Step:
    def compare(listing: Unit, chat: dict) -> dict:
        def members(rows: Rows) -> Rows:
            return {k: {"member_mris": r["member_mris"]} for k, r in rows.items() if k == chat_id}

        return _verdict(members(listing.payload), members(_chats({"chats": [chat]})))

    return Step(
        "chat-members", chat_id, unit, partial(teams_graph.read_chat, chat_id, zone=zone), compare
    )


def _units(zone: tzinfo) -> list[Step]:
    """The comparisons of this run, in order, for as long as its budget lasts."""
    steps = []
    for verb, key in (("list-teams", "teams"), ("list-channels", "channels")):
        for unit in _kept.get(verb, []):

            def named(u: Unit, answer: Any, key: str = key) -> dict:
                return _verdict(_named(u.payload, key), _named(answer, key))

            args = unit.args
            steps.append(
                Step(verb, args[-1], unit, partial(teams_graph.translate, args, zone=zone), named)
            )
    for unit in _kept.get("list-chats", []):
        args = ["list-chats", "--limit", str(LISTED_CHATS)]
        steps.append(
            Step(
                "list-chats",
                "newest",
                unit,
                partial(teams_graph.translate, args, zone=zone),
                _compare_chats,
            )
        )
        newest = sorted(unit.payload, key=lambda k: unit.payload[k]["last_message_at"])
        recent = newest[-LISTED_CHATS:]
        for chat_id in random.sample(recent, min(MEMBER_READS, len(recent))):
            steps.append(_members_step(chat_id, unit, zone))
    messages = [
        _messages_step(verb, unit, zone)
        for verb in ("channel-messages", "chat-messages")
        for unit in _kept.get(verb, [])
    ]
    return steps + messages[: _setting("SB_TEAMS_SHADOW_UNITS", 12)]


def _reason(e: Exception) -> str:
    """A word for the failure. Its message stays out of the log: it can name a team."""
    if isinstance(e, GraphCliAuthRequired):
        return "auth"
    if isinstance(e, GraphCliUnsupported):
        return "unsupported"
    if isinstance(e, subprocess.TimeoutExpired):
        return "timeout"
    if isinstance(e, GraphCliError):
        for mark, reason in (("403", "access"), ("429", "throttled"), ("not found", "not_found")):
            if mark in e.stderr:
                return reason
        return "error"
    return "unexpected"


def _settle(step: Step, answer: Any, verdict: dict, timeout_s: int) -> dict:
    """Read the unit through teams-cli once more when the two disagree.

    The Graph read comes minutes after teams-cli's, so an edit, a delete or a renamed
    chat in between differs although both are right. A failed second read settles
    nothing: the first verdict stands."""
    from src.export import teams_cli

    try:
        payload = teams_cli.run_teams_cli(step.unit.args, timeout_sec=timeout_s)
        if step.unit.args[0] == "list-chats":
            payload = _chats(payload)
        again = step.compare(Unit(step.unit.args, payload, datetime.now(UTC)), answer)
    except Exception:
        return verdict
    return {**again, "settled": True} if again["outcome"] == "match" else verdict


def _run(budget_s: float) -> None:
    started = time.monotonic()

    def left() -> float:
        return budget_s - (time.monotonic() - started)

    zone = teams_graph.configured_zone(int(min(CALL_TIMEOUT_S, budget_s)))
    errors = compared = 0
    for step in _units(zone):
        allowed = min(CALL_TIMEOUT_S, left())
        if allowed < MIN_CALL_S or errors >= MAX_ERRORS_IN_A_ROW:
            break
        event = {"backend": "shadow", "verb": step.verb, "unit": step.name}
        try:
            answer = step.read(int(allowed))
            verdict = step.compare(step.unit, answer)
        except Exception as e:
            if isinstance(e, subprocess.TimeoutExpired) and allowed < CALL_TIMEOUT_S:
                break  # the budget ended, which says nothing about the Graph CLI
            reason = _reason(e)
            _record({**event, "outcome": "graph_error", "reason": reason})
            if reason in ("auth", "unsupported"):
                break
            errors += 1
            continue
        errors = 0
        compared += 1
        spare = int(min(CALL_TIMEOUT_S, left()))
        if verdict["outcome"] == "mismatch" and spare >= MIN_CALL_S:
            verdict = _settle(step, answer, verdict, spare)
        _record({**event, **verdict})
    _record(
        {
            "backend": "adapter",
            "verb": "run",
            "outcome": "done",
            "compared": compared,
            "zone": str(zone),
            "seconds": round(time.monotonic() - started, 1),
        }
    )


def run(budget_s: float) -> None:
    """Compare what this process kept, within `budget_s` seconds. Never raises."""
    global _closed
    if not enabled() or not any(_kept.values()):
        return
    _closed = True  # the second reads of _settle are not new samples
    try:
        _run(budget_s)
    except Exception as e:  # a shadow must never cost the sync its exit code
        print(f"teams shadow stopped: {type(e).__name__}")
    finally:
        reset()
