"""A gcloud restore re-runs every job that skipped on needs_gcloud_reauth, news and conversations included.

On 2026-12-17 the Mac's ADC lapsed from 14:33 to 14:47. News sync (14:51) and conversation
sync (14:45) ended 69 on the sentinel like calendar sync did, but when it cleared at 14:53 the
restore re-ran only calendar, mail, Teams, the daily sync and attachments. News waited for its
next timer slot, 4h 1m after its last good run against a 3h allowance, and the health check
reported it STALE. Both wrappers gate on the same sentinel, so both are owed a run.
"""

from pathlib import Path

from tests.test_audit_wrappers_auth_watch import _restoration_home, _run_watcher


def _gcloud_restoration_home(home: Path) -> Path:
    home = _restoration_home(home, systemctl_ok=True, systemd_run_ok=True)
    sb = home / ".second-brain"
    (sb / "needs_reauth").unlink()  # mail was never blocked: gcloud alone was
    (sb / "needs_gcloud_reauth").touch()
    return home


def test_a_gcloud_restore_queues_news_and_conversation_sync(tmp_path):
    home = _gcloud_restoration_home(tmp_path / "home")

    log = _run_watcher(home)

    assert "gcloud ADC restored" in log, log
    args = (home / "systemd-run-args").read_text().splitlines()
    units = args[args.index("--restore") + 3 :]
    assert "sb-news-sync.service" in units, units
    assert "sb-conversation-sync.service" in units, units


def test_the_restore_waits_for_news_and_conversation_sync_before_starting_the_next_job():
    """RESTORE_UNITS is the set the restore waits to go quiet; a job it starts must be in it,
    or the next one starts beside it (news sync peaks at 3.2 GB on a 7.7 GB host)."""
    watcher = Path(__file__).parent.parent / "scripts" / "wrappers" / "systemd" / "sb-auth-watch.sh"
    line = next(ln for ln in watcher.read_text().splitlines() if ln.startswith("RESTORE_UNITS=("))
    assert "sb-news-sync.service" in line
    assert "sb-conversation-sync.service" in line
