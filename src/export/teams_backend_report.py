"""Read data/teams_backend_events.jsonl into the numbers the Teams shadow is judged on.

teams_shadow.py writes one `shadow` line per comparison (`match`, `mismatch`,
`graph_error`) and one `adapter` line per run. Reads only; a line it cannot parse is
counted, never fatal.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from src.export.mail_backend_report import _parse_at


def summarise(path: Path, since: datetime | None = None) -> dict:
    counts: Counter[tuple[str, str]] = Counter()
    fields: Counter[str] = Counter()
    known: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    items = runs = unreadable = 0
    days = set()
    first = last = last_mismatch = None
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.exists() else []
    for line in lines:
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            e = None
        at = _parse_at(e.get("at")) if isinstance(e, dict) else None
        if not isinstance(e, dict) or at is None:
            unreadable += 1
            continue
        if since and at < since:
            continue
        first = at if first is None or at < first else first
        last = at if last is None or at > last else last
        if e.get("backend") != "shadow":
            runs += 1
            continue
        outcome = str(e.get("outcome"))
        counts[(str(e.get("verb")), outcome)] += 1
        if outcome == "graph_error":
            reasons[str(e.get("reason") or "unknown")] += 1
            continue
        days.add(at.date())
        items += int(e.get("count") or 0)
        known.update(e.get("known") or {})
        if outcome == "mismatch":
            last_mismatch = at if last_mismatch is None or at > last_mismatch else last_mismatch
            fields.update(e.get("fields") or {})
            for side in ("only_teams_cli", "only_graph"):
                if e.get(side):
                    fields[side] += len(e[side])

    def total(outcome: str) -> int:
        return sum(n for (_, o), n in counts.items() if o == outcome)

    return {
        "path": str(path),
        "since": since.isoformat() if since else None,
        "first": first.isoformat() if first else None,
        "last": last.isoformat() if last else None,
        "unreadable_lines": unreadable,
        "runs": runs,
        "days_compared": len(days),
        "compared": total("match") + total("mismatch"),
        "items_compared": items,
        "matches": total("match"),
        "mismatches": total("mismatch"),
        "last_mismatch": last_mismatch.isoformat() if last_mismatch else None,
        "mismatch_fields": dict(sorted(fields.items())),
        "known_differences": dict(sorted(known.items())),
        "graph_errors": dict(sorted(reasons.items())),
        "counts": [{"verb": v, "outcome": o, "n": n} for (v, o), n in sorted(counts.items())],
    }


def render(s: dict) -> str:
    def listed(counts: dict) -> str:
        return ", ".join(f"{k} {v}" for k, v in counts.items()) or "none"

    lines = [
        s["path"],
        f"window: {s['first'] or '-'} .. {s['last'] or '-'}"
        + (f" (since {s['since']})" if s["since"] else ""),
        "",
        f"{'verb':<18} {'outcome':<12} {'n':>6}",
        *(f"{c['verb']:<18} {c['outcome']:<12} {c['n']:>6}" for c in s["counts"]),
        "",
        f"shadow: {s['compared']} compared, {s['matches']} matches, {s['mismatches']} mismatches"
        f" ({s['items_compared']} items, {s['runs']} runs, {s['days_compared']} days)",
        f"mismatches by field: {listed(s['mismatch_fields'])}"
        + (f" (last {s['last_mismatch']})" if s["last_mismatch"] else ""),
        f"known differences, not counted as mismatches: {listed(s['known_differences'])}",
        f"graph errors: {listed(s['graph_errors'])}",
    ]
    if s["unreadable_lines"]:
        lines.append(f"unreadable lines: {s['unreadable_lines']}")
    return "\n".join(lines)
