"""brain calendar-backend-report reads the calendar shadow's gate figures off its file."""

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from src.export.calendar_backend_report import render, summarise

ROOT = Path(__file__).resolve().parents[2]


def _event(day, outcome, verb="list-calendar", **extra):
    at = f"2026-01-{day:02}T08:00:00+00:00"
    return {"at": at, "backend": "shadow", "verb": verb, "outcome": outcome, **extra}


EVENTS = [
    _event(1, "mismatch", fields=["start_at"]),
    _event(2, "match", "get-event", not_comparable=["change_key"]),
    _event(2, "match", settled=True),
    _event(3, "mismatch", "get-event", fields=["start_at", "body"]),
    _event(3, "graph_error", "get-event", reason="timeout"),
    _event(3, "vanished"),
    _event(3, "skipped", reason="budget"),
]


def _write(path):
    path.write_text("".join(json.dumps(e) + "\n" for e in EVENTS) + "not json\n")
    return path


def test_the_figures_the_gate_needs(tmp_path):
    s = summarise(_write(tmp_path / "ev.jsonl"))
    assert (s["compared"], s["matches"], s["mismatches"]) == (4, 2, 2)
    assert s["mismatches_by_field"] == {"body": 1, "start_at": 2}
    assert s["graph_errors"] == {"timeout": 1}
    assert (s["settled"], s["vanished"], s["skipped"], s["unreadable_lines"]) == (
        1,
        1,
        {"budget": 1},
        1,
    )
    text = render(s)
    assert "4 compared, 2 match, 2 mismatch" in text
    assert "start_at 2" in text and "timeout 1" in text
    assert s["not_comparable"] == {"get-event": {"change_key": 1}}
    assert "get-event not comparable: change_key 1" in text


def test_since_drops_older_events(tmp_path):
    s = summarise(_write(tmp_path / "ev.jsonl"), since=datetime(2026, 1, 2, tzinfo=UTC))
    assert (s["compared"], s["mismatches"]) == (3, 1)


def test_a_missing_file_is_an_empty_report(tmp_path):
    s = summarise(tmp_path / "none.jsonl")
    assert s["compared"] == 0
    assert "0 compared" in render(s)


def test_the_cli_prints_it_as_json(tmp_path):
    p = _write(tmp_path / "ev.jsonl")
    cmd = [sys.executable, "-m", "src.cli", "calendar-backend-report"]
    cmd += ["--path", str(p), "--json", "--since", "2026-01-02"]
    out = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=True)
    assert json.loads(out.stdout)["compared"] == 3
