"""sb-mcp-tunnel is an always-on daemon on a Mac producer, never a job with runs to judge.

The tunnel lets the readers still on the VPS reach this Mac's MCP server. It runs for ever, so it
never leaves a run record, and the first health check on the mini (2026-12-24) called it STALE,
"no record of a finished run", which failed sb-brain-freshness for a tunnel that was up.
launchctl is a stub; every value is invented.
"""

import importlib.util
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

HEALTH_CHECK_PATH = Path(__file__).parent.parent / "scripts" / "health_check.py"
NOW = datetime(2026, 12, 24, 9, 12, tzinfo=UTC)


@pytest.fixture
def hc(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("health_check", HEALTH_CHECK_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("BRAIN_ROLE", "producer")
    monkeypatch.setattr(module, "IS_MACOS", True)
    monkeypatch.setattr(module, "JOB_RECORD_DIR", tmp_path / "jobctl")
    (tmp_path / "jobctl").mkdir()
    return module


def _launchd(hc, monkeypatch, tunnel_pid):
    jobs = {unit.removesuffix(".service"): 0 for unit in hc.SYSTEMD_UNITS}
    jobs["sb-mcp-tunnel"] = tunnel_pid
    rows = "".join(f"\t\t{pid:>8}      - \tcom.example.{job}\n" for job, pid in jobs.items())
    text = "system = {\n\tservices = {\n" + rows + "\t}\n}\n"

    def run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=text, stderr="")

    monkeypatch.setattr(hc.subprocess, "run", run)
    for unit in hc.SYSTEMD_UNITS:
        stamp = int((NOW - timedelta(minutes=30)).timestamp())
        (hc.JOB_RECORD_DIR / unit.removesuffix(".service")).write_text(f"0 {stamp}\n")


def test_a_running_tunnel_has_no_runs_to_judge(hc, monkeypatch):
    _launchd(hc, monkeypatch, tunnel_pid=4242)
    recent = hc.check_recent_runs({}, now=NOW)
    assert "sb-mcp-tunnel.service" not in recent["jobs"]
    assert recent["status"] != "STALE"


def test_a_tunnel_that_is_not_running_is_a_failure(hc, monkeypatch):
    _launchd(hc, monkeypatch, tunnel_pid=0)
    jobs = hc._check_jobs_mac_producer(now=NOW)
    assert jobs["sb-mcp-tunnel.service"]["status"] == "FAIL(not running)"
