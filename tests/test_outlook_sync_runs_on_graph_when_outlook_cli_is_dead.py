"""The hourly mail sync runs on the Graph CLI while the outlook-cli session is dead.

`~/.second-brain/needs_reauth` is raised by sb-auth-watch when the outlook-cli bearer
has expired. Under SB_MAIL_BACKEND=auto (2026-12-08) the Graph CLI answers every call
the hourly sync makes (auth-check, list-mail, get-mail, attachment downloads; 3,043
calls and 2 fallbacks in the first six days) and outlook-cli is only the per-call
fallback. The wrapper still stopped on the sentinel, so the mail sync was skipped at
exactly the moments its primary backend was the only one working.

The rule now: the sentinel stops the run only when the run needs outlook-cli. With the
backend set to auto or graph and the Graph CLI answering `status`, the run goes on and
says so in the log. Every other case keeps the exit 69 that
tests/test_sync_wrapper_sentinel.py pins.
"""

import subprocess
from pathlib import Path

import pytest

_WRAPPER = Path(__file__).parent.parent / "scripts" / "wrappers" / "systemd" / "sb-outlook-sync.sh"


def _home(tmp_path: Path, graph_exit: int | None) -> Path:
    home = tmp_path / "home"
    (home / "SourceCode" / "plessas-second-brain").mkdir(parents=True)
    (home / ".second-brain").mkdir(parents=True)
    (home / ".second-brain" / "needs_reauth").touch()
    python = home / ".venvs" / "second-brain" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/bash\necho "$*" >> "$HOME/calls.log"\nexit 0\n')
    python.chmod(0o755)
    if graph_exit is not None:
        graph = home / "graph-cli"
        graph.write_text(f'#!/bin/bash\necho "$*" >> "$HOME/graph.log"\nexit {graph_exit}\n')
        graph.chmod(0o755)
    return home


def _run(home: Path, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/bin/bash", str(_WRAPPER)],
        env={"HOME": str(home), "PATH": "/usr/bin:/bin", "SHELL": "/bin/bash", **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


def _calls(home: Path) -> list[str]:
    log = home / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def _log(home: Path) -> str:
    return (home / ".second-brain" / "logs" / "outlook-sync.log").read_text()


@pytest.mark.parametrize("backend", ["auto", "graph", " Auto "])
def test_the_sync_runs_when_the_graph_cli_is_signed_in(tmp_path, backend):
    home = _home(tmp_path, graph_exit=0)

    result = _run(home, SB_MAIL_BACKEND=backend, GRAPH_CLI_PATH=str(home / "graph-cli"))

    calls = _calls(home)
    assert sum("src.export.outlook_export" in c for c in calls) == 3  # Inbox, Archive, Sent
    assert any("src.export.inbox_reconcile" in c for c in calls)
    assert result.returncode == 0
    assert (home / "graph.log").read_text().split()[0] == "status"
    log = _log(home)
    assert "sentinel" in log and "Graph CLI" in log
    # The sentinel is sb-auth-watch's to clear: outlook-cli is still signed out.
    assert (home / ".second-brain" / "needs_reauth").exists()


def test_a_signed_out_graph_cli_keeps_the_skip(tmp_path):
    home = _home(tmp_path, graph_exit=2)

    result = _run(home, SB_MAIL_BACKEND="auto", GRAPH_CLI_PATH=str(home / "graph-cli"))

    assert result.returncode == 69
    assert _calls(home) == []
    assert "skip" in _log(home)


@pytest.mark.parametrize("backend", ["", "outlook-cli", "shadow", "nonsense"])
def test_a_backend_that_reads_through_outlook_cli_keeps_the_skip(tmp_path, backend):
    """shadow reads through outlook-cli and only compares the Graph answer."""
    home = _home(tmp_path, graph_exit=0)

    result = _run(home, SB_MAIL_BACKEND=backend, GRAPH_CLI_PATH=str(home / "graph-cli"))

    assert result.returncode == 69
    assert _calls(home) == []
    assert not (home / "graph.log").exists()


@pytest.mark.parametrize("path", [None, "missing"])
def test_no_graph_cli_keeps_the_skip(tmp_path, path):
    home = _home(tmp_path, graph_exit=None)
    env = {"SB_MAIL_BACKEND": "auto"}
    if path:
        env["GRAPH_CLI_PATH"] = str(home / path)

    result = _run(home, **env)

    assert result.returncode == 69
    assert _calls(home) == []
