"""brain attachment-backend-report counts what the download shadow found."""

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from src.export.attachment_backend_report import render, summarise

ROOT = Path(__file__).resolve().parents[2]


def _event(day, outcome, kinds=(), **extra):
    return {
        "at": f"2026-01-{day:02d}T00:00:00+00:00",
        "outcome": outcome,
        "diffs": [{"kind": k} for k in kinds],
        **extra,
    }


EVENTS = [
    _event(1, "match"),
    _event(2, "match"),
    _event(3, "mismatch", ["name", "name", "missing_on_graph"]),
    _event(4, "mismatch", ["name"]),
    _event(5, "error", reason="timeout", repeated_on="outlook-cli"),
    _event(5, "unavailable", reason="auth", repeated_on="outlook-cli"),
    _event(5, "unavailable", reason="auth", repeated_on="outlook-cli"),
    _event(6, "vanished"),
]


def _write(path):
    path.write_text("".join(json.dumps(e) + "\n" for e in EVENTS) + "not json\n[]\n")


def test_counts_messages_kinds_and_errors(tmp_path):
    _write(p := tmp_path / "ev.jsonl")
    s = summarise(p)
    assert (s["compared"], s["identical"], s["differing"]) == (4, 2, 2)
    # messages with that kind, and files
    assert s["kinds"]["name"] == {"messages": 2, "files": 3}
    assert s["kinds"]["missing_on_graph"] == {"messages": 1, "files": 1}
    assert s["kinds"]["hash"] == {"messages": 0, "files": 0}
    assert s["errors"] == {"outlook-cli timeout": 1}
    assert s["unavailable"] == {"outlook-cli auth": 2} and s["messages"] == 8
    assert s["vanished"] == 1 and s["unreadable_lines"] == 2
    text = render(s)
    assert "4 compared, 2 identical, 2 differing" in text and "outlook-cli timeout 1" in text
    assert "4 really compared of 8" in text and "shadow side unavailable: 2" in text


def test_days_with_nothing_compared_do_not_read_as_clean(tmp_path):
    p = tmp_path / "ev.jsonl"
    p.write_text(json.dumps(_event(1, "unavailable", reason="auth", repeated_on="outlook-cli")))
    s = summarise(p)
    assert s["compared"] == 0 and s["identical"] == 0
    assert "NOTHING COMPARED" in render(s)


def test_since_and_a_missing_file(tmp_path):
    _write(p := tmp_path / "ev.jsonl")
    s = summarise(p, since=datetime(2026, 1, 4, tzinfo=UTC))
    assert (s["compared"], s["identical"]) == (1, 0)
    assert "0 compared" in render(summarise(tmp_path / "none.jsonl"))


def test_the_command_prints_json(tmp_path):
    _write(p := tmp_path / "ev.jsonl")
    cmd = [sys.executable, "-m", "src.cli", "attachment-backend-report"]
    out = subprocess.run(
        [*cmd, "--path", str(p), "--json", "--since", "2026-01-02"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(out.stdout)["compared"] == 3
