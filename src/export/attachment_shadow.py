"""The download shadow: repeat a message's attachment download on the other backend and compare.

`run_outlook_cli` calls `after_download` once a download-attachments call has succeeded.
With SB_ATTACH_SHADOW on, the backend that did not serve it (outlook-cli when the Graph CLI
did, and the other way round) downloads the same message into a temporary directory, the two
sets of files are compared by name, size and sha256, and the directory is deleted. Nothing is
written to the attachments tree and nothing is registered.

A process compares at most SB_ATTACH_SHADOW_MAX messages (default 5), and none after a
lost login or a timeout. A shadow that fails or runs out of time leaves an `error` line, one whose other
backend is signed out or not installed an `unavailable` line, and changes nothing for the caller.

One line per message goes to data/attachment_backend_events.jsonl: the message id, counts,
sizes and hashes. File names are hashed, and an error is recorded by its kind alone, since
either can carry personal data. `brain attachment-backend-report` counts the lines.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from src.store.file_hashes import sha256_of_file

logger = logging.getLogger(__name__)

EVENTS = "attachment_backend_events.jsonl"
DEFAULT_MAX = 5
MAX_DIFFS = 50  # per line
GRAPH, OUTLOOK = "graph", "outlook-cli"

# What a difference can be, as the report names it. `name`: the same bytes under another
# name (the two CLIs number same-named attachments differently).
KINDS = ("missing_on_graph", "extra_on_graph", "size", "hash", "name")

_LOCK = threading.Lock()
_compared = 0


class File(NamedTuple):
    name: str
    size: int
    sha256: str


def enabled() -> bool:
    return (os.environ.get("SB_ATTACH_SHADOW") or "").strip().lower() in {"1", "true", "yes", "on"}


def cap() -> int:
    """Messages one process may compare; a value that is no number is the default."""
    try:
        return max(0, int(os.environ.get("SB_ATTACH_SHADOW_MAX") or DEFAULT_MAX))
    except ValueError:
        return DEFAULT_MAX


def reset() -> None:
    """Start the process's count again (tests)."""
    global _compared
    _compared = 0


def _take_slot() -> bool:
    global _compared
    with _LOCK:
        if _compared >= cap():
            return False
        _compared += 1
        return True


def _stop() -> None:
    """No more comparisons in this process."""
    global _compared
    with _LOCK:
        _compared = max(_compared, cap())


def name_hash(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _files(paths) -> list[File]:
    return [File(p.name, p.stat().st_size, sha256_of_file(p)) for p in sorted(paths)]


def _diff(kind: str, graph: File | None, outlook: File | None) -> dict:
    sides = {GRAPH: graph, OUTLOOK: outlook}
    return {
        "kind": kind,
        "name_hash": {k: f and name_hash(f.name) for k, f in sides.items()},
        "size": {k: f and f.size for k, f in sides.items()},
        "sha256": {k: f and f.sha256 for k, f in sides.items()},
    }


def differences(graph: list[File], outlook: list[File]) -> list[dict]:
    """How the two sets of files differ. The same bytes are paired first, under the same name
    and then under any, so copies numbered differently read as `name` and never as `hash`."""
    left, right = list(graph), list(outlook)
    out = []

    def pair(same: Callable[[File, File], bool], kind: Callable[[File, File], str | None]):
        for g in list(left):
            o = next((o for o in right if same(g, o)), None)
            if o is None:
                continue
            left.remove(g)
            right.remove(o)
            found = kind(g, o)
            if found:
                out.append(_diff(found, g, o))

    pair(lambda g, o: g == o, lambda g, o: None)
    pair(lambda g, o: g.sha256 == o.sha256, lambda g, o: "name")
    pair(lambda g, o: g.name == o.name, lambda g, o: "hash" if g.size == o.size else "size")
    out += [_diff("extra_on_graph", g, None) for g in left]
    out += [_diff("missing_on_graph", None, o) for o in right]
    return out


def _failure(e: Exception) -> dict:
    """An exception as the log may hold it: its kind and exit code, never its text.
    `unavailable`: the other backend cannot run at all (signed out, or no binary), so
    nothing was compared."""
    from src.export.graph_cli import (
        GraphCliAuthRequired,
        GraphCliError,
        GraphCliUnsupported,
        says_gone,
    )
    from src.export.outlook_cli import OutlookCliAuthRequired, OutlookCliError, not_found

    if isinstance(e, GraphCliError) and says_gone(e.stderr):
        return {"outcome": "vanished"}
    if isinstance(e, OutlookCliError) and not_found(e):
        return {"outcome": "vanished"}
    outcome = "error"
    if isinstance(e, (GraphCliAuthRequired, OutlookCliAuthRequired)):
        outcome, reason = "unavailable", "auth"
    elif isinstance(e, GraphCliUnsupported) or getattr(e, "exit_code", None) == 127:
        outcome, reason = "unavailable", "missing"
    elif isinstance(e, (GraphCliError, OutlookCliError)):
        reason = "error"
    elif isinstance(e, subprocess.TimeoutExpired):
        reason = "timeout"
    else:
        reason = "unexpected"
    event: dict[str, Any] = {"outcome": outcome, "reason": reason, "error": type(e).__name__}
    if isinstance(e, (GraphCliError, OutlookCliError)):
        event["exit_code"] = e.exit_code
    return event


def after_download(
    args: list[str],
    result: Any,
    served_by: str,
    other: Callable[[list[str], int], Any],
    timeout_sec: int,
) -> None:
    """Compare a download that has just succeeded with the same one through `other`.
    Never raises, and never touches the files `result` names."""
    if not enabled() or not _take_slot():
        return
    from src.export.outlook_cli import _record

    tmp = None
    event: dict[str, Any] = {
        "message_id": args[1],
        "served_by": served_by,
        "repeated_on": OUTLOOK if served_by == GRAPH else GRAPH,
        "include_inline": "--include-inline" in args,
    }
    try:
        served = _files({Path(s["path"]) for s in result["saved"]})
        tmp = tempfile.mkdtemp(prefix="sb-attach-shadow-")
        again = list(args)
        again[again.index("--out") + 1] = tmp
        other(again, timeout_sec)
        repeated = _files(p for p in Path(tmp).iterdir() if p.is_file())
        graph, outlook = (served, repeated) if served_by == GRAPH else (repeated, served)
        diffs = differences(graph, outlook)
        event |= {
            "outcome": "mismatch" if diffs else "match",
            "files": {GRAPH: len(graph), OUTLOOK: len(outlook)},
            "bytes": {GRAPH: sum(f.size for f in graph), OUTLOOK: sum(f.size for f in outlook)},
            "diffs": diffs[:MAX_DIFFS],
        }
    except Exception as e:  # a shadow must never cost the real download
        event |= _failure(e)
        if event["outcome"] == "unavailable" or event.get("reason") == "timeout":
            _stop()  # the next one would end the same way, and a timeout costs its whole wait
        logger.info("attachment shadow: no comparison (%s)", event.get("reason", "vanished"))
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    _record(event, EVENTS)
