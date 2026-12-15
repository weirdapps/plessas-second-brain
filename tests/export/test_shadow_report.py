"""brain sharepoint-backend-report and directory-backend-report count what their shadows found."""

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from src.export.shadow_report import render, summarise

ROOT = Path(__file__).resolve().parents[2]


def _event(day, verb, outcome, **extra):
    return {"at": f"2026-01-{day:02d}T00:00:00+00:00", "verb": verb, "outcome": outcome, **extra}


SHAREPOINT = [
    _event(1, "get", "match", diffs=[]),
    _event(2, "get", "mismatch", diffs=["size", "hash"]),
    _event(2, "page", "match", diffs=[]),
    _event(3, "page", "mismatch", diffs=["text"]),
    _event(3, "page", "mismatch", diffs=["text", "title"]),
    _event(4, "get", "error", reason="access", exit_code=1),
    _event(4, "page", "unavailable", reason="auth", exit_code=2),
]

DIRECTORY = [
    _event(1, "lookup-users", "match", fields=[], known=["manager_title_absent_on_graph"]),
    _event(1, "lookup-users", "match", fields=[]),
    _event(2, "lookup-users", "mismatch", fields=["department"]),
    _event(2, "resolve-mri", "match", fields=[]),
    _event(3, "lookup-users", "error", reason="no_answer"),
    _event(3, "lookup-users", "error", reason="temporary", items=4, exit_code=4),
]


def _write(path, events):
    path.write_text("".join(json.dumps(e) + "\n" for e in events) + "not json\n[]\n")


def test_sharepoint_counts_reads_by_verb_and_kind(tmp_path):
    _write(p := tmp_path / "ev.jsonl", SHAREPOINT)
    s = summarise(p, "diffs")
    assert (s["compared"], s["identical"], s["differing"], s["tried"]) == (5, 2, 3, 7)
    assert s["verbs"]["get"] == {
        "compared": 2,
        "identical": 1,
        "differing": 1,
        "differences": {"size": 1, "hash": 1},
    }
    assert s["verbs"]["page"]["differences"] == {"text": 2, "title": 1}
    assert s["errors"] == {"get access": 1}
    assert s["unavailable"] == {"page auth": 1}
    assert s["unreadable_lines"] == 2
    text = render(s)
    assert "5 compared, 2 identical, 3 differing" in text
    assert "page: 3 compared, 1 identical, 2 differing (text 2, title 1)" in text
    assert "errors: get access 1" in text and "graph side unavailable: 1" in text


def test_directory_counts_fields_and_known_differences(tmp_path):
    _write(p := tmp_path / "ev.jsonl", DIRECTORY)
    s = summarise(p, "fields")
    assert (s["compared"], s["identical"], s["differing"]) == (4, 3, 1)
    assert s["verbs"]["lookup-users"]["differences"] == {"department": 1}
    assert s["verbs"]["resolve-mri"]["identical"] == 1
    assert s["known"] == {"manager_title_absent_on_graph": 1}
    assert s["errors"] == {"lookup-users no_answer": 1, "lookup-users temporary": 1}
    assert "known: manager_title_absent_on_graph 1" in render(s)


def test_a_window_with_nothing_compared_does_not_read_as_clean(tmp_path):
    p = tmp_path / "ev.jsonl"
    p.write_text(json.dumps(_event(1, "page", "unavailable", reason="missing")) + "\n")
    s = summarise(p, "diffs")
    assert s["compared"] == 0
    assert "NOTHING COMPARED" in render(s)


def test_since_and_a_missing_file(tmp_path):
    _write(p := tmp_path / "ev.jsonl", SHAREPOINT)
    s = summarise(p, "diffs", since=datetime(2026, 1, 3, tzinfo=UTC))
    assert (s["compared"], s["differing"]) == (2, 2)
    assert "0 compared" in render(summarise(tmp_path / "none.jsonl", "diffs"))


def _cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "src.cli", *args], cwd=ROOT, capture_output=True, text=True
    )


def test_the_commands_print_json(tmp_path):
    _write(sp := tmp_path / "sp.jsonl", SHAREPOINT)
    _write(dr := tmp_path / "dir.jsonl", DIRECTORY)
    out = _cli("sharepoint-backend-report", "--path", str(sp), "--json", "--since", "2026-01-02")
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["compared"] == 4
    out = _cli("directory-backend-report", "--path", str(dr), "--json")
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["verbs"]["lookup-users"]["differing"] == 1


def test_the_commands_read_only():
    from src.cli import READ_ONLY_COMMANDS

    assert {"sharepoint-backend-report", "directory-backend-report"} <= READ_ONLY_COMMANDS
