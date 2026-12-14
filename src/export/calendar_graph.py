"""The Graph CLI's calendar reads in outlook-cli's shape, for the calendar shadow.

Beside graph_cli.py, which answers the mail verbs and holds the process handling used
here. The command shape, read from Graph CLI 2.8.1:

    calendar list --start S --end E --top N [--skip N] --json
        -> {"data": [{"id", "subject", "start", "end", "timeZone", "location", "organizer",
                      "isAllDay", "isCancelled", "type", "seriesMasterId", ...}],
            "nextSkip": N, on every page but the last}
    calendar read <id> --full --json   -> {"data": <Graph event, camelCase>}

The differences from outlook-cli, and where each is answered: key case (_pascal), enum
case (_enum), times given in the CLI's own zone (_utc_time), a listing row that is flat
(_listed). Event ids are the same on both sides.

That version gives no ResponseStatus of the owner, CreatedDateTime, LastModifiedDateTime or
change key. _optional takes each one as soon as it is sent, under Graph's own name for it,
and leaves it out otherwise, so the shadow knows what it cannot compare. The sync skips an
unchanged event by its change key, so it cannot run on the Graph CLI without that one.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from src.export import graph_cli
from src.export.graph_cli import GraphCliUnsupported

PAGE = 1000

_LISTED = (
    "id subject start end timeZone location organizer isAllDay isCancelled type seriesMasterId"
).split()
_READ = (
    "id subject start end location organizer isAllDay isCancelled type seriesMasterId"
    " attendees body"
).split()

_OPTIONAL = ("ResponseStatus", "CreatedDateTime", "LastModifiedDateTime", "@odata.etag")


def _require(event: dict, keys: list[str]) -> None:
    """An older Graph CLI leaves fields out; read as null they would pass for answers."""
    missing = [k for k in keys if k not in event]
    if missing:
        raise GraphCliUnsupported(f"calendar answer without {', '.join(missing)}")


def _enum(value: str) -> str:
    return value[:1].upper() + value[1:]


def _utc_time(value: str, zone: str, all_day: bool) -> dict:
    """outlook-cli's Start or End: UTC, and for an all-day event the bare midnight
    labelled UTC, which is not a moment to convert. graph_cli._run sets TZ=UTC, so a
    conversion is needed only where the Graph CLI's own configuration names a zone."""
    if zone != "UTC" and not all_day:
        head, dot, fraction = value.partition(".")
        try:
            moment = datetime.fromisoformat(head).replace(tzinfo=ZoneInfo(zone))
        except (ValueError, OSError) as e:
            raise GraphCliUnsupported(f"time in an unreadable zone: {zone}") from e
        except KeyError as e:  # ZoneInfoNotFoundError
            raise GraphCliUnsupported(f"unknown time zone: {zone}") from e
        value = f"{moment.astimezone(UTC):%Y-%m-%dT%H:%M:%S}{dot}{fraction}"
    return {"DateTime": value, "TimeZone": "UTC"}


def _optional(event: dict) -> dict:
    """The fields not every Graph CLI sends, in outlook-cli's shape; only those sent."""
    out: dict = {}
    response = event.get("responseStatus")
    if isinstance(response, dict):
        response = response.get("response")
    if response:
        out["ResponseStatus"] = {"Response": _enum(response)}
    for key in ("createdDateTime", "lastModifiedDateTime"):
        if event.get(key):
            out[_enum(key)] = event[key]
    etag = event.get("@odata.etag")
    if not etag and event.get("changeKey"):
        etag = f'W/"{event["changeKey"]}"'  # Exchange's etag is the change key, quoted
    if etag:
        out["@odata.etag"] = etag
    return out


def _listed(row: dict) -> dict:
    _require(row, _LISTED)
    zone, all_day = row["timeZone"], row["isAllDay"]
    return {
        "Id": row["id"],
        "Subject": row["subject"],
        "Start": _utc_time(row["start"], zone, all_day),
        "End": _utc_time(row["end"], zone, all_day),
        "Location": {"DisplayName": row["location"]},
        "Organizer": {"EmailAddress": {"Address": row["organizer"]}},
        "IsAllDay": all_day,
        "IsCancelled": row["isCancelled"],
        "Type": _enum(row["type"]),
        "SeriesMasterId": row["seriesMasterId"],
        **_optional(row),
    }


def list_events(start: str, end: str, timeout_sec: int) -> list[dict]:
    """Every event of the window, each once. ``start`` and ``end`` are UTC, with a Z."""
    base = ["calendar", "list", "--start", start, "--end", end, "--top", str(PAGE)]
    events: dict[str, dict] = {}
    skip = 0
    while True:
        args = [*base, "--skip", str(skip)] if skip else base
        out = graph_cli._run(args, timeout_sec, unwrap=False)
        rows = out.get("data") if isinstance(out, dict) else None
        if not isinstance(rows, list):
            raise GraphCliUnsupported("calendar list gave no list of events")
        for row in rows:
            event = _listed(row)
            events.setdefault(event["Id"], event)
        following = int(out.get("nextSkip") or 0)
        if not rows or following <= skip:
            return list(events.values())
        skip = following


def read_event(event_id: str, timeout_sec: int) -> dict:
    event = graph_cli._run(["calendar", "read", event_id, "--full"], timeout_sec)
    if not isinstance(event, dict):
        raise GraphCliUnsupported("calendar read gave no event")
    _require(event, _READ)
    out = graph_cli._pascal(event)
    for key in ("Start", "End"):
        when = out[key]
        out[key] = _utc_time(when["DateTime"], when["TimeZone"], event["isAllDay"])
    out["Type"] = _enum(out["Type"])
    out["Location"] = out["Location"] or {}
    out["Organizer"] = out["Organizer"] or {}
    out["Attendees"] = out["Attendees"] or []
    for attendee in out["Attendees"]:
        status = attendee.get("Status") or {}
        attendee["Status"] = {**status, "Response": _enum(status.get("Response") or "None")}
    for key in _OPTIONAL:
        out.pop(key, None)
    return {**out, **_optional(event)}
