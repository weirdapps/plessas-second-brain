"""brain teams-backend-report reads the Teams shadow's gate figures off its events file."""

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from src.export.teams_backend_report import render, summarise

ROOT = Path(__file__).resolve().parents[2]


def _event(day, verb="chat-messages", outcome="match", **over):
    at = f"2026-12-{day:02d}T10:00:00+00:00"
    return {"at": at, "backend": "shadow", "verb": verb, "outcome": outcome, **over}


EVENTS = [
    _event(1, count=4, known={"quoted_text": 1}),
    _event(1, outcome="mismatch", count=3, fields={"content_text": 2, "sender_mri": 1}),
    _event(2, verb="list-chats", outcome="mismatch", count=9, only_graph=["a", "b"]),
    _event(2, outcome="graph_error", reason="access"),
    {"at": "2026-12-02T10:00:09+00:00", "backend": "adapter", "verb": "run", "outcome": "done"},
    _event(3, count=5),
]


def _write(path):
    path.write_text("".join(json.dumps(e) + "\n" for e in EVENTS) + "not json\n[]\n")
    return path


def test_it_counts_matches_mismatches_by_field_and_errors(tmp_path):
    s = summarise(_write(tmp_path / "ev.jsonl"))
    assert s["compared"] == 4 and s["matches"] == 2 and s["mismatches"] == 2
    assert s["items_compared"] == 21
    assert s["mismatch_fields"] == {"content_text": 2, "only_graph": 2, "sender_mri": 1}
    assert s["known_differences"] == {"quoted_text": 1}
    assert s["graph_errors"] == {"access": 1}
    assert s["runs"] == 1 and s["days_compared"] == 3
    assert s["last_mismatch"] == "2026-12-02T10:00:00+00:00"
    assert s["unreadable_lines"] == 2
    text = render(s)
    assert "4 compared, 2 matches, 2 mismatches" in text
    assert "content_text 2" in text and "quoted_text 1" in text and "access 1" in text


def test_since_drops_older_events(tmp_path):
    s = summarise(_write(tmp_path / "ev.jsonl"), since=datetime(2026, 12, 3, tzinfo=UTC))
    assert s["compared"] == 1 and s["mismatches"] == 0 and s["last_mismatch"] is None


def test_a_missing_file_is_an_empty_report(tmp_path):
    s = summarise(tmp_path / "none.jsonl")
    assert s["compared"] == 0
    assert "0 compared" in render(s)


def test_the_cli_prints_it_as_json(tmp_path):
    out = subprocess.run(
        [
            sys.executable,
            "-m",
            "src.cli",
            "teams-backend-report",
            "--path",
            str(_write(tmp_path / "ev.jsonl")),
            "--json",
            "--since",
            "2026-12-02",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(out.stdout)["compared"] == 2
