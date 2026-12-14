"""The health check on a Mac that builds the store (BRAIN_ROLE=producer on macOS).

Every Mac used to be taken for a replica: "the jobs run on the producer". On a Mac
producer launchd runs the sb-* jobs as system daemons and keeps no end time, so the script
around each job leaves "<exit code> <epoch>" of its last run in ~/.local/state/jobctl/<job>.
A job with no such record is a problem, never N/A. launchctl and sudo are stubs; every
value is invented.
"""

import importlib.util
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

HEALTH_CHECK_PATH = Path(__file__).parent.parent / "scripts" / "health_check.py"
NOW = datetime(2026, 12, 14, 21, 50, tzinfo=UTC)
PREFIX = "com.example"


@pytest.fixture
def hc(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("health_check", HEALTH_CHECK_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("BRAIN_ROLE", "producer")
    monkeypatch.setattr(module, "IS_MACOS", True)
    monkeypatch.setattr(module, "JOB_RECORD_DIR", tmp_path / "jobctl")
    monkeypatch.setattr(module, "RESTIC_LOG", tmp_path / "restic-backup.log")
    (tmp_path / "jobctl").mkdir()
    return module


def _launchd(hc, monkeypatch, pids, rc=0):
    """launchctl answers with these jobs, {job: pid}; every command is recorded."""
    rows = "".join(f"\t\t{pid:>8}      - \t{PREFIX}.{job}\n" for job, pid in pids.items())
    text = (
        "system = {\n\tservices = {\n\t\t     77      - \tcom.example.other\n"
        + rows
        + f'\t}}\n\tdisabled services = {{\n\t\t"{PREFIX}.sb-gone" => disabled\n\t}}\n}}\n'
    )
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, rc, stdout=text if rc == 0 else "", stderr="")

    monkeypatch.setattr(hc.subprocess, "run", run)
    return calls


def _all_idle(hc):
    return {unit.removesuffix(".service"): 0 for unit in hc.SYSTEMD_UNITS}


def _record(hc, job, rc=0, age=timedelta(minutes=30)):
    (hc.JOB_RECORD_DIR / job).write_text(f"{rc} {int((NOW - age).timestamp())}\n")


def test_the_role_is_explicit(hc, monkeypatch):
    assert hc.mac_producer()
    monkeypatch.delenv("BRAIN_ROLE")
    assert not hc.mac_producer()
    monkeypatch.setenv("BRAIN_ROLE", "replica")
    assert not hc.mac_producer()
    monkeypatch.setenv("BRAIN_ROLE", "producer")
    monkeypatch.setattr(hc, "IS_MACOS", False)
    assert not hc.mac_producer()


def test_jobs_are_judged_from_launchd_and_their_record(hc, monkeypatch):
    _launchd(
        hc,
        monkeypatch,
        {
            **_all_idle(hc),
            "sb-teams-sync": 812,
            "sb-extra": 0,
            "sb-mcp": 0,
            "telegram-brain": 900,
        },
    )
    _record(hc, "sb-daily-sync")
    _record(hc, "sb-news-sync", rc=1)
    _record(hc, "sb-extra")

    jobs = hc._check_jobs_mac_producer(now=NOW)

    assert jobs["sb-daily-sync.service"]["status"] == "OK"
    assert jobs["sb-teams-sync.service"]["status"] == "RUNNING"
    assert jobs["sb-news-sync.service"]["status"] == "FAIL(exit=1)"
    assert jobs["sb-calendar-sync.service"]["status"] == "NO RECORD"
    assert jobs["sb-extra.service"]["status"] == "OK"  # found in launchd, not in the list
    assert jobs["sb-mcp.service"]["status"] == "FAIL(not running)"
    assert jobs["telegram-brain.service"]["status"] == "RUNNING"
    assert "sb-gone.service" not in jobs


def test_a_job_launchd_does_not_hold_is_not_loaded_whatever_its_record(hc, monkeypatch):
    pids = _all_idle(hc)
    del pids["sb-daily-sync"]
    _launchd(hc, monkeypatch, pids)
    _record(hc, "sb-daily-sync")

    assert hc.check_jobs()["sb-daily-sync.service"]["status"] == "NOT_LOADED"


def test_a_launchd_that_does_not_answer_is_an_error_for_every_job(hc, monkeypatch):
    _launchd(hc, monkeypatch, {}, rc=1)

    jobs = hc.check_jobs()

    assert set(jobs) == set(hc.SYSTEMD_UNITS)
    assert all(j["status"].startswith("ERROR") for j in jobs.values())


def test_last_runs_name_the_missing_the_failed_the_skipped_and_the_late(hc, monkeypatch):
    _launchd(hc, monkeypatch, {**_all_idle(hc), "sb-mcp": 900})
    for unit in hc.SYSTEMD_UNITS:
        _record(hc, unit.removesuffix(".service"))
    (hc.JOB_RECORD_DIR / "sb-daily-sync").unlink()
    (hc.JOB_RECORD_DIR / "sb-attachments").write_text("garbage")
    _record(hc, "sb-news-sync", rc=1, age=timedelta(hours=1))
    _record(hc, "sb-calendar-sync", rc=69)
    _record(hc, "sb-teams-sync", age=timedelta(hours=9))

    recent = hc.check_recent_runs({}, now=NOW)
    jobs = recent["jobs"]
    said = {u: hc.recent_run_line(j) for u, j in jobs.items()}

    assert recent["status"] == "STALE"
    assert jobs["sb-daily-sync.service"]["status"] == "STALE"
    assert "no record" in said["sb-daily-sync.service"]
    assert "no record" in said["sb-attachments.service"]
    assert jobs["sb-news-sync.service"]["status"] == "FAIL"
    assert "exit 1" in said["sb-news-sync.service"] and "1h 0m" in said["sb-news-sync.service"]
    assert jobs["sb-calendar-sync.service"]["status"] == "WARN"
    assert "sentinel" in said["sb-calendar-sync.service"]
    assert jobs["sb-teams-sync.service"]["status"] == "STALE"
    assert "9h 0m" in said["sb-teams-sync.service"] and "7h 0m" in said["sb-teams-sync.service"]
    assert said["sb-outlook-sync.service"] == ""
    assert "sb-mcp.service" not in jobs  # always on: no runs to judge


def test_a_record_dated_in_the_future_is_no_record(hc, monkeypatch):
    _launchd(hc, monkeypatch, _all_idle(hc))
    _record(hc, "sb-daily-sync", age=-timedelta(days=2))

    job = hc.check_recent_runs({}, now=NOW)["jobs"]["sb-daily-sync.service"]

    assert job["status"] == "STALE"


def test_the_problems_reach_the_issue_list(hc, monkeypatch):
    _launchd(hc, monkeypatch, _all_idle(hc))

    text, issues = hc.build_report(
        [], hc.check_jobs(), {}, {}, [], recent=hc.check_recent_runs({}, now=NOW)
    )

    assert "LAST RUN OF EACH JOB" in text and "LAST 24 HOURS" not in text
    assert "Job Daily full sync: NO RECORD" in issues
    assert any(i.startswith("Daily full sync: no record") for i in issues)


def test_a_mac_replica_still_leaves_the_jobs_to_the_producer(hc, monkeypatch):
    monkeypatch.delenv("BRAIN_ROLE")

    assert hc.check_recent_runs({}, now=NOW)["status"] == "N/A"
    assert "db_pull" in hc.check_sync_logs()


def test_a_mac_producer_pulls_no_copy(hc):
    assert "db_pull" not in hc.check_sync_logs()


def test_kick_starts_the_system_daemon_by_the_label_launchd_has(hc, monkeypatch):
    calls = _launchd(hc, monkeypatch, _all_idle(hc))

    assert hc.kick_job("sb-daily-sync.service").returncode == 0

    assert calls[-1][:2] == ["/usr/bin/sudo", "-n"]
    assert calls[-1][-2:] == ["kickstart", f"system/{PREFIX}.sb-daily-sync"]


def test_kicking_a_job_that_is_not_loaded_says_so(hc, monkeypatch):
    _launchd(hc, monkeypatch, {})

    assert "not loaded" in hc._kick_outcome("sb-daily-sync.service", "Queued")


@pytest.mark.parametrize(("role", "flavour"), [("producer", "systemd"), (None, "launchd")])
def test_the_wrappers_compared_are_those_this_host_runs(hc, monkeypatch, tmp_path, role, flavour):
    monkeypatch.delenv("BRAIN_ROLE")
    if role:
        monkeypatch.setenv("BRAIN_ROLE", role)
    for name in ("systemd", "launchd"):
        archive = tmp_path / "repo" / "scripts" / "wrappers" / name
        archive.mkdir(parents=True)
        (archive / f"{name}.sh").write_text("#!/bin/bash\n")

    assert list(hc.check_wrapper_drift(tmp_path / "repo", tmp_path)) == [f"{flavour}.sh"]


def test_restic_is_read_from_its_log(hc):
    assert hc.check_restic(now=NOW)["status"] == "STALE"  # no log: a problem, not N/A

    done = (NOW - timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%S%z")
    hc.RESTIC_LOG.write_text(f"snapshot saved\nbackup completed {done}\n")
    row = hc.check_restic(now=NOW)
    assert (row["status"], row["age"]) == ("OK", timedelta(hours=20))

    assert hc.check_restic(now=NOW + timedelta(days=1))["status"] == "STALE"
    assert hc.check_restic(now=NOW + timedelta(days=30))["status"] == "STALE"
