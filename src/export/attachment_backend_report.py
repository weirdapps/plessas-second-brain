"""Read data/attachment_backend_events.jsonl into the numbers the download gate is judged on.

The download shadow (src/export/attachment_shadow.py) writes one line per message it
compared. This counts the messages, the identical ones and the differing ones by kind, and
the comparisons that failed or
had no other backend to ask, which prove nothing. Reads only; a line it cannot parse is counted, never fatal.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from src.export.attachment_shadow import KINDS
from src.export.mail_backend_report import _parse_at


def summarise(path: Path, since: datetime | None = None) -> dict:
    outcomes: Counter[str] = Counter()
    messages: Counter[str] = Counter()
    files: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    unavailable: Counter[str] = Counter()
    served: Counter[str] = Counter()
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
        outcome = str(e.get("outcome"))
        outcomes[outcome] += 1
        served[str(e.get("served_by"))] += 1
        kinds = Counter(str(d.get("kind")) for d in e.get("diffs") or [])
        files.update(kinds)
        messages.update(kinds.keys())
        why = f"{e.get('repeated_on')} {e.get('reason')}"
        if outcome == "error":
            errors[why] += 1
        elif outcome == "unavailable":
            unavailable[why] += 1
    return {
        "path": str(path),
        "since": since.isoformat() if since else None,
        "first": first.isoformat() if first else None,
        "last": last.isoformat() if last else None,
        "unreadable_lines": unreadable,
        "messages": outcomes.total(),
        "compared": outcomes["match"] + outcomes["mismatch"],
        "identical": outcomes["match"],
        "differing": outcomes["mismatch"],
        "kinds": {k: {"messages": messages[k], "files": files[k]} for k in KINDS},
        "errors": dict(sorted(errors.items())),
        "unavailable": dict(sorted(unavailable.items())),
        "vanished": outcomes["vanished"],
        "served_by": dict(sorted(served.items())),
    }


def render(s: dict) -> str:
    lines = [
        s["path"],
        f"window: {s['first'] or '-'} .. {s['last'] or '-'}"
        + (f" (since {s['since']})" if s["since"] else ""),
        "",
        f"messages: {s['compared']} compared, {s['identical']} identical,"
        f" {s['differing']} differing",
        f"{s['compared']} really compared of {s['messages']} tried"
        + ("" if s["compared"] else ": NOTHING COMPARED, this window proves nothing"),
        "",
        f"{'difference':<18} {'messages':>8} {'files':>6}",
    ]
    lines += [f"{k:<18} {n['messages']:>8} {n['files']:>6}" for k, n in s["kinds"].items()]
    lines.append("")
    lines.append("errors: " + (", ".join(f"{k} {n}" for k, n in s["errors"].items()) or "none"))
    down = ", ".join(f"{k} {n}" for k, n in s["unavailable"].items())
    lines.append(
        f"shadow side unavailable: {sum(s['unavailable'].values())}"
        + (f" ({down})" if down else "")
        + " (not compared)"
    )
    lines.append(f"vanished: {s['vanished']} messages gone before the repeat (not compared)")
    if s["unreadable_lines"]:
        lines.append(f"unreadable lines: {s['unreadable_lines']}")
    return "\n".join(lines)
