"""The directory shadow: ask the Graph CLI's directory what teams-cli's directory just answered.

Two reads go to the organisation's directory, both through teams-cli today:

  lookup-users  `brain directory-sync` (src/pipeline/directory_sync.py) hands each chunk's
                answer to `after_lookup`. A sample of its addresses is asked again with one
                `org users <address>...` call and compared field by field, as
                src/store/directory.py store_lookups would keep them: the status (found or
                not), the object id, name, title, department, office, company, whether the
                account is enabled, and the manager's address and name. Graph CLI 2.12.0
                does not give the manager's job title, so a title teams-cli gives is counted
                apart, under `known`.
  resolve-mri   The Teams sync's step 4 (src/extract/teams_mri.py) hands the MRIs it resolved
                in a run to `after_mris`. A sample of their object ids is asked again with one
                `org users <object id>...` call; compared: the status, address and name.

teams-cli still answers every call. Nothing here opens brain.db and nothing raises. With
SB_DIR_SHADOW on, a process compares at most SB_DIR_SHADOW_MAX addresses (default 20) and
SB_DIR_SHADOW_MRI_MAX resolutions (default 5), in one Graph call per chunk or run, and none
after a lost login, a missing Graph CLI or a timeout. teams-cli's own failures are not asked
again.

One line per compared entry goes to data/directory_backend_events.jsonl: the verb, outcome,
the names of the fields that differ and the statuses. An address, an object id and a name are
personal data, so the entry is named by a short hash, and a failure by its kind alone.
`brain directory-backend-report` counts the lines.
"""

from __future__ import annotations

import hashlib
import logging
import os
import random
import threading
from typing import Any

logger = logging.getLogger(__name__)

EVENTS = "directory_backend_events.jsonl"
DEFAULT_MAX = 20
DEFAULT_MRI_MAX = 5
CALL_TIMEOUT_S = 20
GRAPH, TEAMS = "graph", "teams-cli"

LOOKUP_FIELDS = (
    "status",
    "directory_id",
    "display_name",
    "job_title",
    "department",
    "office",
    "company",
    "account_enabled",
    "manager_email",
    "manager_name",
)
MRI_FIELDS = ("status", "email", "display_name")
KNOWN = ("manager_title_absent_on_graph",)
# What the Graph CLI's org users says of an input, as teams-cli says it.
_GRAPH_STATUS = {"found": "ok", "not found": "not_found"}

_LOCK = threading.Lock()
_used: dict[str, int] = {}


def enabled() -> bool:
    return (os.environ.get("SB_DIR_SHADOW") or "").strip().lower() in {"1", "true", "yes", "on"}


def _cap(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name) or default))
    except ValueError:
        return default


def reset() -> None:
    """Start the process's counts again (tests)."""
    _used.clear()


def _take(verb: str, cap: int, wanted: int) -> int:
    """How many of `wanted` entries this process may still compare for `verb`."""
    with _LOCK:
        n = max(0, min(wanted, cap - _used.get(verb, 0)))
        _used[verb] = _used.get(verb, 0) + n
        return n


def _stop() -> None:
    """No more comparisons in this process, of either verb."""
    with _LOCK:
        _used["lookup-users"] = _used["resolve-mri"] = 1 << 30


def key_hash(text: str) -> str:
    return hashlib.sha256(text.lower().encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _text(value) -> str | None:
    """A field as the store keeps it: trimmed, and None for empty (directory._text)."""
    from src.store.directory import _text

    return _text(value)


def _lower(value) -> str | None:
    value = _text(value)
    return value.lower() if value else None


def _from_teams(user: dict) -> dict:
    manager = user.get("manager") or {}
    enabled = user.get("accountEnabled")
    return {
        "status": user.get("status"),
        "directory_id": _text(user.get("id")),
        "display_name": _text(user.get("displayName")),
        "job_title": _text(user.get("jobTitle")),
        "department": _text(user.get("department")),
        "office": _text(user.get("officeLocation")),
        "company": _text(user.get("companyName")),
        "account_enabled": None if enabled is None else bool(enabled),
        "manager_email": _lower(manager.get("mail")),
        "manager_name": _text(manager.get("displayName")),
        "manager_title": _text(manager.get("jobTitle")),
    }


def _from_graph(row: dict) -> dict:
    enabled = row.get("accountEnabled")
    return {
        "status": _GRAPH_STATUS.get(str(row.get("status"))),
        "directory_id": _text(row.get("id")),
        "display_name": _text(row.get("displayName")),
        "email": _lower(row.get("email")),
        "job_title": _text(row.get("jobTitle")),
        "department": _text(row.get("department")),
        "office": _text(row.get("officeLocation")),
        "company": _text(row.get("companyName")),
        "account_enabled": None if enabled is None else bool(enabled),
        "manager_email": _lower(row.get("managerEmail")),
        "manager_name": _text(row.get("managerName")),
    }


def _verdict(fields, ours: dict, theirs: dict) -> dict:
    """Compare two entries. A found entry is compared on every field, a missing one on its
    status alone."""
    if ours["status"] != "ok" or theirs["status"] != "ok":
        fields = ("status",)
    diffs = [f for f in fields if ours.get(f) != theirs.get(f)]
    return {
        "outcome": "mismatch" if diffs else "match",
        "fields": diffs,
        "status": {GRAPH: theirs["status"], TEAMS: ours["status"]},
    }


def _compare(verb: str, entries: dict[str, dict], fields, known) -> None:
    """Ask the Graph CLI about `entries` (input -> teams-cli's entry, as compared) in one call
    and log one line per entry. Never raises."""
    from src.export import graph_cli
    from src.export.outlook_cli import _record

    try:
        rows = graph_cli._run(["org", "users", *entries], CALL_TIMEOUT_S) or []
        answers = {str(r.get("input") or "").lower(): r for r in rows if isinstance(r, dict)}
    except Exception as e:  # a shadow must never cost the real read
        failed = {"verb": verb, "items": len(entries)} | graph_cli.failure(e)
        if failed["outcome"] == "unavailable" or failed["reason"] == "timeout":
            _stop()  # the next one would end the same way, and a timeout costs its whole wait
        logger.info("directory shadow: no comparison (%s)", failed["reason"])
        _record(failed, EVENTS)
        return
    for key, ours in entries.items():
        event: dict[str, Any] = {"verb": verb, "key_hash": key_hash(key)}
        row = answers.get(key.lower())
        theirs = _from_graph(row) if row else None
        if theirs is None:
            event |= {"outcome": "error", "reason": "no_answer"}
        elif theirs["status"] is None:
            event |= {"outcome": "error", "reason": "status"}
        else:
            event |= _verdict(fields, ours, theirs)
            gaps = known(ours) if theirs["status"] == "ok" else []
            if gaps:
                event["known"] = gaps
        _record(event, EVENTS)


def _lookup_known(ours: dict) -> list[str]:
    return ["manager_title_absent_on_graph"] if ours.get("manager_title") else []


def after_lookup(users) -> None:
    """Compare a sample of one `teams-cli lookup-users` answer with the Graph CLI's. Never
    raises."""
    try:
        if not enabled():
            return
        entries = {
            (u.get("query") or "").strip().lower(): _from_teams(u)
            for u in users or []
            if isinstance(u, dict)
            and (u.get("query") or "").strip()
            and u.get("status") in ("ok", "not_found")
        }
        n = _take("lookup-users", _cap("SB_DIR_SHADOW_MAX", DEFAULT_MAX), len(entries))
        if n:
            picked = random.sample(sorted(entries), n)
            _compare("lookup-users", {k: entries[k] for k in picked}, LOOKUP_FIELDS, _lookup_known)
    except Exception:  # a shadow must never cost the real read
        logger.info("directory shadow: stopped", exc_info=True)


def after_mris(resolved) -> None:
    """Compare a sample of a run's MRI resolutions, (mri, teams-cli's answer) pairs, with the
    Graph CLI's. Never raises."""
    try:
        if not enabled():
            return
        entries = {}
        for mri, payload in resolved or []:
            oid = str(mri).rsplit(":", 1)[-1]
            if str(mri).startswith("8:orgid:") and oid and isinstance(payload, dict):
                entries[oid] = {
                    "status": "ok",
                    "email": _lower(payload.get("email")),
                    "display_name": _text(payload.get("displayName")),
                }
        n = _take("resolve-mri", _cap("SB_DIR_SHADOW_MRI_MAX", DEFAULT_MRI_MAX), len(entries))
        if n:
            picked = random.sample(sorted(entries), n)
            _compare("resolve-mri", {k: entries[k] for k in picked}, MRI_FIELDS, lambda _o: [])
    except Exception:  # a shadow must never cost the real read
        logger.info("directory shadow: stopped", exc_info=True)
