"""SB_CAL_BACKEND=shadow: repeat each calendar read through the Graph CLI and compare.

outlook-cli answers the sync as it always has; calendar_export hands its answer here
afterwards. Both answers go through calendar_export.parse_event, so what is compared is
the row each would store, and nothing is written to the store. Each event leaves one line
in data/calendar_backend_events.jsonl: its id, the fields that differ and hashes, never a
title, a person, an address or a text. `brain calendar-backend-report` counts them.

Outcomes: `match` (`settled` when a second outlook-cli read agreed), `mismatch`,
`vanished` (created, moved or deleted while the two reads ran), `graph_error` with its
reason, `skipped` (nothing compared, with the reason).

A field is compared when both answers carry it, and named in `not_comparable` otherwise:
outlook-cli's listing has few fields, and the Graph CLI may send no change key, response
status or created and modified times (calendar_graph.py).

There is no live `graph` or `auto` yet: the sync needs the change key to leave unchanged
events alone. Either name, like any unknown one, is refused with a warning and the sync
runs on outlook-cli alone.

The shadow never raises, and adds at most SB_CAL_SHADOW_BUDGET_SEC seconds (default 120)
to one process. A lost Graph sign-in ends it for the run.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from src.export.outlook_cli import _fallback_reason, run_outlook_cli

logger = logging.getLogger(__name__)

EVENTS_FILE = "calendar_backend_events.jsonl"
DEFAULT_BUDGET_SEC = 120
CALL_TIMEOUT_SEC = 30

# Each compared field, and where an answer must carry it for the field to be compared.
_FIELDS: dict[str, tuple[str, ...]] = {
    "event_id": ("Id",),
    "start_at": ("Start",),
    "end_at": ("End",),
    "is_all_day": ("IsAllDay",),
    "is_cancelled": ("IsCancelled",),
    "is_recurring": ("Type",),
    "recurrence_master_id": ("SeriesMasterId",),
    "subject": ("Subject",),
    "organizer_email": ("Organizer",),
    "organizer_name": ("Organizer", "EmailAddress", "Name"),
    "location": ("Location",),
    "attendee_count": ("Attendees",),
    "attendees": ("Attendees",),
    "body": ("Body",),
    "response_status": ("ResponseStatus",),
    "created_at": ("CreatedDateTime",),
    "modified_at": ("LastModifiedDateTime",),
    "change_key": ("@odata.etag",),
}

# An event changed this long before the listing began still counts as changed during it:
# Exchange's clock and this host's are not the same one.
_CLOCK_SKEW = timedelta(minutes=1)

_clock = time.monotonic
_spent = 0.0
_stopped = False
_warned = False


def reset() -> None:
    """A new run: the whole budget again."""
    global _spent, _stopped, _warned
    _spent, _stopped, _warned = 0.0, False, False


def enabled() -> bool:
    global _warned
    name = (os.environ.get("SB_CAL_BACKEND") or "outlook-cli").strip().lower()
    if name not in ("outlook-cli", "shadow") and not _warned:
        _warned = True
        logger.warning(
            f"SB_CAL_BACKEND={name} is not available (outlook-cli or shadow); using outlook-cli"
        )
    return name == "shadow"


class _OutOfTime(Exception):
    pass


class _Budget:
    """Counts the time a comparison takes, and gives each call what is left of it."""

    def __init__(self) -> None:
        try:
            self.total = float(os.environ.get("SB_CAL_SHADOW_BUDGET_SEC") or DEFAULT_BUDGET_SEC)
        except ValueError:
            self.total = float(DEFAULT_BUDGET_SEC)
        self.began = _clock()

    def call_timeout(self) -> int:
        left = int(self.total - _spent - (_clock() - self.began))
        if left < 1:
            raise _OutOfTime
        return min(left, CALL_TIMEOUT_SEC)

    def close(self) -> None:
        global _spent
        _spent += _clock() - self.began


def _record(events: list[dict]) -> None:
    from src import config

    at = datetime.now(UTC).isoformat(timespec="seconds")
    path = config.DATA_ROOT / EVENTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"at": at, "backend": "shadow", **event}) + "\n" for event in events]
    with path.open("a", encoding="utf-8") as fh:
        fh.write("".join(lines))


def _guarded(verb: str, compare: Callable[[_Budget], list[dict]], event_id: str | None) -> None:
    """Run one comparison and record it. Nothing it does may cost the real sync."""
    global _stopped
    if _stopped:
        return
    budget = _Budget()
    about = {"event_id": event_id} if event_id else {}
    try:
        events = compare(budget)
    except _OutOfTime:
        _stopped = True
        events = [{**about, "outcome": "skipped", "reason": "budget"}]
    except Exception as e:
        # The reason and the exit code only: an error's text can carry an address.
        reason = _fallback_reason(e)
        _stopped = reason == "auth"
        event = {**about, "outcome": "graph_error", "reason": reason, "error": type(e).__name__}
        events = [{**event, "exit_code": getattr(e, "exit_code", None)}]
    budget.close()
    try:
        _record([{"verb": verb, **event} for event in events])
    except Exception as e:
        logger.warning(f"Could not record the calendar shadow: {type(e).__name__}")


def _carries(raw: Any, path: tuple[str, ...]) -> bool:
    for key in path:
        if not isinstance(raw, dict) or key not in raw:
            return False
        raw = raw[key]
    return True


def _moment(value: Any) -> Any:
    """One spelling per moment: the two sides may write a fraction or a zone differently."""
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return value
    return (when if when.tzinfo else when.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _row(raw: dict) -> dict:
    """The row this answer would store, with what the sync derives from the rest of it."""
    from src.export.calendar_export import parse_event
    from src.extract.calendar_extractor import event_body_text

    row = parse_event(raw)
    row["event_id"] = row["outlook_event_id"]
    for key in ("created_at", "modified_at"):
        row[key] = _moment(row[key])
    row["is_all_day"] = bool(raw.get("IsAllDay"))
    row["attendees"] = sorted(
        (a["email"], a["name"], a["response_status"]) for a in row["attendees"]
    )
    row["attendee_count"] = len(row["attendees"])
    row["body"] = event_body_text((raw.get("Body") or {}).get("Content") or "")
    return row


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()[:16]


def _differing(ours: dict, theirs: dict, fields: list[str]) -> dict[str, list[str]]:
    """{field: [outlook-cli's hash, the Graph CLI's]} for the fields that differ."""
    a, b = _row(ours), _row(theirs)
    return {f: [_hash(a[f]), _hash(b[f])] for f in fields if a[f] != b[f]}


def _again(event_id: str, budget: _Budget) -> dict | None:
    """The event as outlook-cli gives it now, or None when it cannot."""
    args = ["get-event", event_id, "--body", "html"]
    timeout = budget.call_timeout()
    try:
        raw = run_outlook_cli(args, timeout_sec=timeout)
    except Exception:
        return None
    return raw if isinstance(raw, dict) else None


def _verdict(ours: dict, theirs: dict, budget: _Budget) -> dict:
    """One event both sides gave. A difference is settled when outlook-cli, asked again,
    agrees with the Graph CLI: the event was edited between the two reads."""
    event_id = str(ours.get("Id"))
    fields = [f for f, path in _FIELDS.items() if _carries(ours, path) and _carries(theirs, path)]
    event = {"event_id": event_id, "not_comparable": [f for f in _FIELDS if f not in fields]}
    hashes = _differing(ours, theirs, fields)
    if not hashes:
        return {**event, "outcome": "match"}
    now = _again(event_id, budget)
    if now is not None and not _differing(now, theirs, fields):
        return {**event, "outcome": "match", "settled": True}
    return {**event, "outcome": "mismatch", "fields": list(hashes), "hashes": hashes}


def _deleted(event_id: str, budget: _Budget) -> bool:
    """Whether an event only outlook-cli listed is gone by now, on both sides."""
    from src.export import calendar_graph, graph_cli

    timeout = budget.call_timeout()
    try:
        calendar_graph.read_event(event_id, timeout)
    except graph_cli.GraphCliAuthRequired:
        raise
    except graph_cli.GraphCliError as e:
        return graph_cli._gone(e) and _again(event_id, budget) is None
    return False


def _changed(event_id: str, began: datetime, budget: _Budget) -> bool:
    """Whether an event only one side listed was created or moved since ``began``."""
    modified = (_again(event_id, budget) or {}).get("LastModifiedDateTime")
    try:
        when = datetime.fromisoformat(str(modified))
    except ValueError:
        return False
    when = when if when.tzinfo else when.replace(tzinfo=UTC)
    return when >= began - _CLOCK_SKEW


def _utc(moment: datetime) -> str:
    """A window bound with its zone; a naive one is local time, as outlook-cli reads it."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def compare_listing(
    since: datetime, until: datetime, ours: list[dict], complete: bool, began: datetime
) -> None:
    """Compare a listing outlook-cli has answered, begun at ``began``."""
    from src.export import calendar_graph

    def compare(budget: _Budget) -> list[dict]:
        if not complete:
            return [{"outcome": "skipped", "reason": "outlook-cli listing incomplete"}]
        window = _utc(since), _utc(until)
        theirs = {e["Id"]: e for e in calendar_graph.list_events(*window, budget.call_timeout())}
        events: list[dict] = []
        try:
            for raw in ours:
                event_id = str(raw.get("Id"))
                other = theirs.pop(event_id, None)
                if other is not None:
                    events.append(_verdict(raw, other, budget))
                elif _deleted(event_id, budget) or _changed(event_id, began, budget):
                    events.append({"event_id": event_id, "outcome": "vanished"})
                else:
                    events.append(_one_sided(event_id, "outlook-cli"))
            for event_id in theirs:
                if _changed(event_id, began, budget):
                    events.append({"event_id": event_id, "outcome": "vanished"})
                else:
                    events.append(_one_sided(event_id, "graph"))
        except _OutOfTime:
            # What was compared stays on record; the rest of the run is not shadowed.
            global _stopped
            _stopped = True
            events.append({"outcome": "skipped", "reason": "budget"})
        return events

    _guarded("list-calendar", compare, None)


def _one_sided(event_id: str, side: str) -> dict:
    return {"event_id": event_id, "outcome": "mismatch", "fields": ["event_id"], "only": side}


def compare_event(event_id: str, ours: Any) -> None:
    """Compare one event outlook-cli has answered in full."""
    from src.export import calendar_graph

    def compare(budget: _Budget) -> list[dict]:
        theirs = calendar_graph.read_event(event_id, budget.call_timeout())
        return [_verdict(ours, theirs, budget)]

    if isinstance(ours, dict):
        _guarded("get-event", compare, event_id)
