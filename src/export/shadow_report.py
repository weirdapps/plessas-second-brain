"""Read a read shadow's events file into the numbers its gate is judged on.

Used by `brain sharepoint-backend-report` (data/sharepoint_backend_events.jsonl, written by
src/export/sharepoint_shadow.py, differences under "diffs") and `brain
directory-backend-report` (data/directory_backend_events.jsonl, src/export/directory_shadow.py,
differences under "fields"). Counts the reads compared, identical and differing per verb and
per kind of difference, the known differences, and apart from them the comparisons that
failed or had no Graph CLI to ask, which prove nothing. Reads only; a line it cannot parse is
counted, never fatal.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from src.export.mail_backend_report import _parse_at


def summarise(path: Path, differences: str, since: datetime | None = None) -> dict:
    """`differences`: the key under which an event lists what differs."""
    outcomes: Counter[str] = Counter()
    verbs: dict[str, Counter[str]] = {}
    kinds: dict[str, Counter[str]] = {}
    known: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    unavailable: Counter[str] = Counter()
    unreadable = 0
    first = last = None
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            unreadable += 1
            continue
        at = _parse_at(e.get("at")) if isinstance(e, dict) else None
        if at is None:
            unreadable += 1
            continue
        if since and at < since:
            continue
        first = at if first is None or at < first else first
        last = at if last is None or at > last else last
        verb, outcome = str(e.get("verb")), str(e.get("outcome"))
        outcomes[outcome] += 1
        if outcome in ("match", "mismatch"):
            verbs.setdefault(verb, Counter())[outcome] += 1
            kinds.setdefault(verb, Counter()).update(str(k) for k in e.get(differences) or [])
            known.update(str(k) for k in e.get("known") or [])
        elif outcome == "unavailable":
            unavailable[f"{verb} {e.get('reason')}"] += 1
        else:
            errors[f"{verb} {e.get('reason')}"] += 1
    return {
        "path": str(path),
        "since": since.isoformat() if since else None,
        "first": first.isoformat() if first else None,
        "last": last.isoformat() if last else None,
        "unreadable_lines": unreadable,
        "tried": outcomes.total(),
        "compared": outcomes["match"] + outcomes["mismatch"],
        "identical": outcomes["match"],
        "differing": outcomes["mismatch"],
        "verbs": {
            v: {
                "compared": c["match"] + c["mismatch"],
                "identical": c["match"],
                "differing": c["mismatch"],
                "differences": dict(kinds[v].most_common()),
            }
            for v, c in sorted(verbs.items())
        },
        "known": dict(sorted(known.items())),
        "errors": dict(sorted(errors.items())),
        "unavailable": dict(sorted(unavailable.items())),
    }


def _counts(counter: dict) -> str:
    return ", ".join(f"{k} {n}" for k, n in counter.items())


def render(s: dict) -> str:
    lines = [
        s["path"],
        f"window: {s['first'] or '-'} .. {s['last'] or '-'}"
        + (f" (since {s['since']})" if s["since"] else ""),
        "",
        f"{s['compared']} compared, {s['identical']} identical, {s['differing']} differing",
        f"{s['compared']} really compared of {s['tried']} tried"
        + ("" if s["compared"] else ": NOTHING COMPARED, this window proves nothing"),
        "",
    ]
    for verb, v in s["verbs"].items():
        kinds = f" ({_counts(v['differences'])})" if v["differences"] else ""
        lines.append(
            f"{verb}: {v['compared']} compared, {v['identical']} identical,"
            f" {v['differing']} differing{kinds}"
        )
    if s["verbs"]:
        lines.append("")
    lines.append("known: " + (_counts(s["known"]) or "none") + " (not mismatches)")
    lines.append("errors: " + (_counts(s["errors"]) or "none"))
    down = _counts(s["unavailable"])
    lines.append(
        f"graph side unavailable: {sum(s['unavailable'].values())}"
        + (f" ({down})" if down else "")
        + " (not compared)"
    )
    if s["unreadable_lines"]:
        lines.append(f"unreadable lines: {s['unreadable_lines']}")
    return "\n".join(lines)
