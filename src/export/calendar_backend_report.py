"""Read data/calendar_backend_events.jsonl into the figures the calendar gate is judged on.

calendar_shadow.py writes one line per event compared. The gate to leave Shadow is 14 days
with no mismatch. Reads only; a line it cannot parse is counted, never fatal.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from src.export.mail_backend_report import _parse_at


def summarise(path: Path, since: datetime | None = None) -> dict:
    outcomes: Counter[str] = Counter()
    fields: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    absent: dict[str, Counter[str]] = {}
    settled = unreadable = 0
    first = last = None
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                e = None
            at = _parse_at(e.get("at")) if isinstance(e, dict) else None
            if at is None:
                unreadable += 1
                continue
            if since and at < since:
                continue
            first = at if first is None or at < first else first
            last = at if last is None or at > last else last
            outcome = str(e.get("outcome"))
            outcomes[outcome] += 1
            settled += bool(e.get("settled"))
            if e.get("not_comparable"):
                verb = absent.setdefault(str(e.get("verb")), Counter())
                verb.update(e["not_comparable"])
            if outcome == "mismatch":
                fields.update(e.get("fields") or ["unknown"])
            elif outcome == "graph_error":
                errors[str(e.get("reason") or "unknown")] += 1
            elif outcome == "skipped":
                skipped[str(e.get("reason") or "unknown")] += 1
    return {
        "path": str(path),
        "since": since.isoformat() if since else None,
        "first": first.isoformat() if first else None,
        "last": last.isoformat() if last else None,
        "compared": outcomes["match"] + outcomes["mismatch"],
        "matches": outcomes["match"],
        "settled": settled,
        "mismatches": outcomes["mismatch"],
        "mismatches_by_field": dict(sorted(fields.items())),
        "graph_errors": dict(sorted(errors.items())),
        "vanished": outcomes["vanished"],
        "skipped": dict(sorted(skipped.items())),
        "not_comparable": {v: dict(sorted(n.items())) for v, n in sorted(absent.items())},
        "unreadable_lines": unreadable,
    }


def render(s: dict) -> str:
    def named(counts: dict) -> str:
        return ", ".join(f"{k} {v}" for k, v in counts.items()) or "none"

    lines = [
        s["path"],
        f"window: {s['first'] or '-'} .. {s['last'] or '-'}"
        + (f" (since {s['since']})" if s["since"] else ""),
        "",
        f"shadow: {s['compared']} compared, {s['matches']} match, {s['mismatches']} mismatch"
        f" ({s['settled']} of the matches settled by a second read)",
        f"mismatches by field: {named(s['mismatches_by_field'])}",
        f"graph errors: {named(s['graph_errors'])}",
        f"changed while being read: {s['vanished']} (not counted as mismatches)",
        f"not compared: {named(s['skipped'])}",
    ]
    lines += [f"{verb} not comparable: {named(n)}" for verb, n in s["not_comparable"].items()]
    if s["unreadable_lines"]:
        lines.append(f"unreadable lines: {s['unreadable_lines']}")
    return "\n".join(lines)
