"""Which job is this process, on a Mac that builds the store.

There is no cgroup to read there, so every job ran as "no unit": no model-call deadline,
the hourly extraction slice in the daily sync, and no nightly entity seeding. The script
launchd starts around each job now says its name, when the current attempt started and how
long it may run; launchd's own XPC_SERVICE_NAME is the second source for the name.
"""

import logging

import pytest

from src import llm_deadline as ld
from tests.patching import unset_env

NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def bare(monkeypatch, tmp_path):
    """No job, no cgroup, and no systemctl that answers."""
    for name in (
        "LAUNCHD_JOB_NAME",
        "LAUNCHD_JOB_START",
        "LAUNCHD_JOB_TIMEOUT",
        "XPC_SERVICE_NAME",
    ):
        unset_env(monkeypatch, name)
    # Set then deleted, so that what the code exports is undone after the test.
    monkeypatch.setenv("PTS_LLM_DEADLINE", "0")
    monkeypatch.delenv("PTS_LLM_DEADLINE")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(ld, "_CGROUP_PATH", tmp_path / "absent")


def _detect(tmp_path):
    return ld._detect_systemd_unit(tmp_path / "absent")


def _as_job(monkeypatch, name="sb-daily-sync", start=NOW - 600, timeout=3600):
    monkeypatch.setenv("LAUNCHD_JOB_NAME", name)
    monkeypatch.setenv("LAUNCHD_JOB_START", f"{start:.0f}")
    monkeypatch.setenv("LAUNCHD_JOB_TIMEOUT", str(timeout))


def test_the_wrapper_names_the_job(monkeypatch, tmp_path):
    assert _detect(tmp_path) is None
    _as_job(monkeypatch)
    assert _detect(tmp_path) == "sb-daily-sync"


@pytest.mark.parametrize(
    ("label", "unit"),
    [
        ("com.example.sb-daily-sync", "sb-daily-sync"),
        ("com.example.sb-daily-sync-old", None),
        ("application.com.example.terminal.1.2", None),
        ("0", None),  # a login shell
    ],
)
def test_launchds_own_label_is_the_second_source(monkeypatch, tmp_path, label, unit):
    monkeypatch.setenv("XPC_SERVICE_NAME", label)
    assert _detect(tmp_path) == unit


def test_the_wrappers_name_wins_over_the_label(monkeypatch, tmp_path):
    _as_job(monkeypatch, name="sb-noon-catchup")
    monkeypatch.setenv("XPC_SERVICE_NAME", "com.example.sb-daily-sync")
    assert _detect(tmp_path) == "sb-noon-catchup"


def test_a_job_outside_the_table_gets_no_guess(monkeypatch, tmp_path):
    _as_job(monkeypatch, name="sb-new")
    assert _detect(tmp_path) is None


def test_the_cgroup_wins_where_there_is_one(monkeypatch, tmp_path):
    _as_job(monkeypatch)
    cgroup = tmp_path / "cgroup"
    cgroup.write_text("0::/user.slice/app.slice/sb-teams-sync.service\n")
    assert ld._detect_systemd_unit(cgroup) == "sb-teams-sync"


def test_the_deadline_counts_from_the_jobs_start(monkeypatch):
    _as_job(monkeypatch)
    expected = NOW - 600 + 3600 - ld._deadline_reserve_seconds(ld.MAX_CALL_SECONDS)
    assert ld.install_llm_deadline("sb-daily-sync", now=NOW) == expected


def test_a_shorter_timeout_in_the_wrapper_wins_over_the_table(monkeypatch):
    _as_job(monkeypatch, timeout=1800)
    expected = NOW - 600 + 1800 - ld._deadline_reserve_seconds(ld.MAX_CALL_SECONDS)
    assert ld.install_llm_deadline("sb-daily-sync", now=NOW) == expected


@pytest.mark.parametrize(("start", "timeout"), [("", ""), ("soon", "long"), ("-5", "0")])
def test_unusable_values_fall_back_to_the_table_and_this_process(monkeypatch, start, timeout):
    _as_job(monkeypatch)
    monkeypatch.setenv("LAUNCHD_JOB_START", start)
    monkeypatch.setenv("LAUNCHD_JOB_TIMEOUT", timeout)
    expected = NOW + 3600 - ld._deadline_reserve_seconds(ld.MAX_CALL_SECONDS)
    assert ld.install_llm_deadline("sb-daily-sync", now=NOW) == expected


@pytest.mark.parametrize(
    ("platform", "role", "warned"),
    [("darwin", "producer", 1), ("darwin", "replica", 0), ("linux", "producer", 0)],
)
def test_a_mac_producer_with_no_job_name_says_so_once(monkeypatch, caplog, platform, role, warned):
    monkeypatch.setattr(ld.sys, "platform", platform)
    monkeypatch.setenv("BRAIN_ROLE", role)
    with caplog.at_level(logging.INFO, logger=ld.__name__):
        assert ld.install_llm_deadline(None) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == warned
    assert all("LAUNCHD_JOB_NAME" in r.getMessage() for r in warnings)
