#!/usr/bin/env python3
"""
Second Brain nightly health check.

Queries all data sources, detects staleness and failures, attempts auto-fixes,
and emails a status report. On the producer sb-health-check.timer runs it at
23:50 every night, through scripts/wrappers/systemd/sb-health-check.sh.

Usage:
    python3 scripts/health_check.py              # print to stdout
    python3 scripts/health_check.py --email      # also send via outlook-cli
    python3 scripts/health_check.py --fix        # auto-fix issues then report
    python3 scripts/health_check.py --email --fix # production mode
    python3 scripts/health_check.py --mcp-probe  # only ask the HTTP MCP server for stats (hourly)
"""

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.config import (  # noqa: E402
    ATTACHMENTS_DIR,
    DATA_ROOT,
    DEFAULT_DB,
    NEWS_DB_PATH,
    SHAREPOINT_DATA_DIR,
    SHAREPOINT_HOST,
    WHATSAPP_SNAPSHOT,
    declared_role,
    is_replica,
)
from src.export.outlook_attachments import (  # noqa: E402
    ORPHAN_GRACE_DAYS,
    is_abandoned_orphan,
)
from src.message_names import message_id_of  # noqa: E402
from src.store.attachment_backlog import attachment_backlog  # noqa: E402
from src.store.file_hashes import sha256_of_file  # noqa: E402
from src.store.schema import SUMMARISED_ATTACHMENT_IDS_SQL  # noqa: E402
from src.store.stamps import instant_sql, iso_sql  # noqa: E402

DB_PATH = DEFAULT_DB
LOG_DIR = Path.home() / ".second-brain/logs"
STATE_DIR = Path.home() / ".second-brain"
LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
SHAREPOINT_SESSION = Path.home() / ".sharepoint-cli" / "session.json"

# Written by sb-db-pull.sh after a copy passes its integrity check, and only
# then. Present on a host that RECEIVES brain.db, absent on the one that writes
# it, which is what makes it a reliable discriminator between the two. See
# corpus_lag for why brain.db's own mtime cannot serve here.
DB_PULL_STAMP = STATE_DIR / "db-pull.stamp"

# The WhatsApp push from the bridge's Mac (sync-whatsapp-to-vps.sh): a stamp per
# successful push and a failure marker per failed one, on both hosts (the failure marker
# is written when a run FAILS: line 1 ISO-8601 UTC, line 2 the reason, removed when one
# succeeds), and the snapshot it delivers. The stamp alone records only successes, so a
# job failing on every run would emit no signal until its window expired.
WHATSAPP_SYNC_STAMP = STATE_DIR / "whatsapp-sync.stamp"
WHATSAPP_SYNC_FAIL = STATE_DIR / "whatsapp-sync.fail"
DOCUMENT_PUSH_STAMP = STATE_DIR / "document-push.stamp"
DOCUMENT_PUSH_FAIL = STATE_DIR / "document-push.fail"
# The Mac's Teams transcript push (push-meeting-transcripts-to-vps.sh, since 2026-11-13).
MEETING_TRANSCRIPT_PUSH_STAMP = STATE_DIR / "meeting-transcript-push.stamp"
MEETING_TRANSCRIPT_PUSH_FAIL = STATE_DIR / "meeting-transcript-push.fail"
TRANSCRIPT_SENDER = "teams-transcript@documents.local"  # src/export/teams_transcripts.py
WHATSAPP_SNAPSHOT_PATH = WHATSAPP_SNAPSHOT

# Upstream news database — same path `brain news-sync` reads (honours BRAIN_NEWS_DB).
NEWS_DB = NEWS_DB_PATH

# launchd label prefix (macOS); override with BRAIN_LABEL_PREFIX. systemd units
# (VPS) use the sb-* names in SYSTEMD_UNITS below and are unaffected by this.
DEFAULT_LABEL_PREFIX = "com.secondbrain"

# Suffixes used to read the prefix off installed plists. Only unambiguous ones:
# ".teams-sync" and ".calendar-sync" also end in "-sync", so keying on that
# suffix would truncate the prefix to "<prefix>.teams".
_DISCOVERY_JOB_SUFFIXES = (
    ".noon-catchup",
    ".attachments",
    ".auth-watch",
    # The only one of these a MIGRATED Mac still has, and therefore the only one
    # left to read the prefix off once ingestion has moved. Without it discovery
    # found nothing on this host, fell back to the generic literal, and every
    # label derived from it named a job that had never existed here.
    ".db-pull",
)


def detect_label_prefix(agents_dir: Path = LAUNCH_AGENTS_DIR) -> str:
    """The launchd label prefix this machine actually uses.

    BRAIN_LABEL_PREFIX wins when set; otherwise the prefix is read off the
    installed plists. A hardcoded default cannot be right for both worlds: this
    script ships to a public repo, so the shipped literal is generic and matched
    nothing on the host that actually runs it — _is_migrated() then looked for
    filenames that do not exist and reported all 9 migrated jobs as NOT_LOADED.
    """
    env = os.environ.get("BRAIN_LABEL_PREFIX")
    if env:
        return env
    counts: Counter[str] = Counter()
    for suffix in _DISCOVERY_JOB_SUFFIXES:
        for path in agents_dir.glob(f"*{suffix}.plist*"):
            prefix = path.name.split(f"{suffix}.plist", 1)[0]
            if prefix:
                counts[prefix] += 1
    if not counts:
        return DEFAULT_LABEL_PREFIX
    return counts.most_common(1)[0][0]


LABEL_PREFIX = detect_label_prefix()

STALE_THRESHOLDS = {
    "emails": timedelta(hours=6),
    "teams": timedelta(hours=24),
    # How long the Teams sync may go without polling a single chat. The timer
    # runs at :30 from 07:00 to 22:00 plus 01:00, so the widest legitimate gap
    # is the 01:30 -> 07:30 overnight window; eight hours leaves two of slack.
    # This is the signal that means "we stopped listening" — see check_teams,
    # where message recency only means "nobody spoke".
    "teams_pull": timedelta(hours=8),
    "calendar": timedelta(days=2),
    # embeddings.npz is rewritten by every sync that loads new rows. Two days is
    # a couple of missed daily runs, not a quiet afternoon.
    "embeddings": timedelta(days=2),
    # SharePoint fetches ride the daily sync. Applied to links still inside
    # their retry budget, never to ones resting past MAX_SHAREPOINT_ATTEMPTS.
    "sharepoint": timedelta(days=2),
    "conversations": timedelta(days=2),
    "daily_sync": timedelta(hours=26),
    # sb-outlook-sync.timer is NOT hourly, despite the name. Its OnCalendar is
    # "01,07,08,...,22:00:00", so it skips 02:00 to 06:00 and the widest
    # legitimate gap is 01:00 -> 07:00, plus up to RandomizedDelaySec=300. Three
    # hours meant this log reported stale from roughly 04:00 to 07:00 EVERY
    # night with nothing wrong, on the host that actually sends the email. Seven
    # hours covers the real gap and still catches a genuinely dead sync inside
    # one working morning.
    "outlook_sync": timedelta(hours=7),
    # The WhatsApp push runs on a laptop, so a night asleep or a weekend away is
    # its normal state. A day without a push is a WARN in the report; a week is
    # STALE and fails the freshness ping.
    "whatsapp_push_warn": timedelta(hours=24),
    "whatsapp_push": timedelta(days=7),
    "document_push_warn": timedelta(days=2),
    "document_push": timedelta(days=7),
    "attachments_llm": timedelta(days=3),
    # The Mac's own pull. The plist fires 16x/day from 07:45 to 22:45, so the
    # widest legitimate gap is the 22:45 -> 07:45 overnight window; eleven hours
    # leaves two of slack. Under nine would report a false stale log every night.
    "db_pull": timedelta(hours=11),
    "news": timedelta(hours=12),
    # Vision runs inside the daily attachment job, so three days is three missed
    # runs. Measured against an image's own arrival, not against wall-clock
    # MAX(visioned_at): a quiet stretch with no eligible images must stay silent.
    "images_vision": timedelta(days=3),
    # The 02:00 attachment pass drains text and summaries, so at 23:50 the oldest
    # still waiting can be 22 hours old. Past a day it has missed a pass. WARN only.
    "attachment_text_warn": timedelta(hours=24),
    "attachment_summary_warn": timedelta(hours=24),
    # sb-daily-sync writes the snapshot and the encrypted archive once a day.
    "backup": timedelta(hours=26),
    "backup_offsite": timedelta(hours=26),
    # A restore drill is a person's job, monthly at best: a WARN past five weeks.
    "restore_drill_warn": timedelta(days=35),
    # restic-backup.service runs once a night (timer about 02:45), so at 23:50 the last
    # good one is about 21 hours old. Past a day and a half a night was missed.
    "restic": timedelta(hours=36),
    # job_runs: a failed run is news for a day; a run still 'running' after twelve hours
    # was killed (SIGKILL leaves the row open for ever) or is stuck. WARN only.
    "job_runs_failed": timedelta(hours=24),
    "job_run_hung_warn": timedelta(hours=12),
    # The 02:00 pass rewrites the mail-loss counts; an older file is not trusted.
    "mail_loss_file": timedelta(hours=48),
    # A message given up this recently is news; an older give-up is history.
    "mail_gave_up_recent": timedelta(days=7),
}

# How long a received brain.db still proves this host is a CONSUMER of the corpus
# rather than its producer. Deliberately much wider than STALE_THRESHOLDS
# ["db_pull"] above: "did the pull run" is a fast signal that must fire on its
# own, while "is this a pull host" is a slowly-changing fact about the topology.
# Layered this way a dead pull produces ONE actionable line, not one plus nine
# resurrected NOT_LOADEDs for jobs that did genuinely move.
MIGRATION_EVIDENCE_MAX_AGE = timedelta(days=7)

# Set ONCE per run by main(), from corpus_lag(). A module constant rather than a
# call inside _age deliberately: every source age in one report must be measured
# from the same instant, and _age must stay a pure function of its argument so a
# test does not silently inherit whatever this developer's laptop last pulled.
# Zero is the correct default, and the only value the writing host ever has.
CORPUS_LAG = timedelta(0)

# Classes the classifier filters out before vision by design — they stay
# undescribed forever and are not a backlog. Everything else, including a class
# added after this was written, counts as work the vision stage still owes.
VISION_SKIPPED_CLASSES = ("signature", "noise")

# Share of Teams chats sitting at ingest_disabled=1 that means ingestion has
# quietly shrunk rather than skipped a few genuinely unreadable rooms. Prod hit
# 97% (1,179 of 1,219) from a single Graph-wide 403 and stayed green for 33h.
TEAMS_DISABLED_WARN_SHARE = 0.25

# Inline-image queue depth that means the pipeline is no longer keeping up.
# Step 8 of the sync is time-boxed (BRAIN_IMAGE_CLASSIFY_BUDGET_S, default 8min)
# and drains ~50 images per run across two full syncs a day. A heavy news day can
# deposit more than that, so a few hundred pending is a spike that clears on the
# next quiet day; a sustained queue past this line is not draining and wants a
# manual `brain process-images` pass or more budget.
IMAGE_QUEUE_WARN = 500

# Slack on top of STALE_THRESHOLDS["images_vision"] before the OLDEST pending
# image counts as abandoned. Step 8 drains newest first (ORDER BY date_received
# DESC) in short hourly slices plus the nightly process-images pass, so after a
# heavy day the oldest arrivals legitimately wait longest; a day of grace keeps a
# queue that is merely behind from reading as one that stopped.
IMAGE_PENDING_GRACE = timedelta(days=1)

# Downloaded attachment directories with no matching email row. A handful is
# ordinary: a sync can download an attachment minutes before the loader writes
# its email, and the registrar picks it up on the next pass. Hundreds is not
# back-pressure, it is directories that will never resolve, because the
# registrar defers on a missing email and so retries the same ones for ever.
# Prod reached 3,396 of them (7.23 GB) growing ~20/day, entirely unseen.
ATTACHMENT_UNREGISTERED_WARN = 200

# Mirrors MAX_SHAREPOINT_ATTEMPTS in src/export/sharepoint_fetcher.py, which is
# the source of truth; a test that reads the real one pins this copy to it.
# Links at or past the cap are resting out their cool-off, not being neglected.
SHAREPOINT_MAX_ATTEMPTS = 5

# Ingestion jobs. These CAN legitimately be absent, because they are the ones
# that moved to the VPS; see _is_migrated for what counts as evidence that they
# did, and why their absence alone is never allowed to be that evidence.
LAUNCHD_MIGRATED_JOBS = {
    f"{LABEL_PREFIX}.sync": "Hourly Outlook sync",
    f"{LABEL_PREFIX}-sync": "Daily full sync",
    f"{LABEL_PREFIX}.noon-catchup": "Noon catchup",
    f"{LABEL_PREFIX}.teams-sync": "Teams sync",
    f"{LABEL_PREFIX}.calendar-sync": "Calendar sync",
    f"{LABEL_PREFIX}.attachments": "Attachment processing",
    f"{LABEL_PREFIX}.auth-watch": "Auth watcher",
}

# What the Mac still owns after the migration, and therefore what a Mac-side run
# is actually FOR. Nothing else runs these, so NOT_LOADED here is a real fault
# and must never be suppressible. Until they were registered, the nine jobs that
# had left were asserted on and the two that remained were not: a db-pull failure
# (the 2026-08-29 WAL corruption was one) had no signal anywhere in this script,
# while twelve pre-migration relic logs produced twelve false issues every run.
LAUNCHD_LOCAL_JOBS = {
    f"{LABEL_PREFIX}.db-pull": "DB pull from VPS",
}

LAUNCHD_JOBS = {**LAUNCHD_MIGRATED_JOBS, **LAUNCHD_LOCAL_JOBS}
LOCAL_JOB_DESCS = frozenset(LAUNCHD_LOCAL_JOBS.values())
# Log keys belonging to those jobs, which must survive the relic suppression.
LOCAL_LOG_NAMES = frozenset({"db_pull"})

# Linux/systemd counterpart. The VPS runs the same repo under `systemctl --user`;
# the same logical jobs have different identifiers there (and Linux has no
# launchctl at all, which is why the launchd path errors out on the VPS).
#
# The scheduled jobs, each writing <stem>.log, so check_sync_logs reads this too.
# It is no longer the whole job list: check_jobs adds every sb-* unit systemd
# knows (systemd_units), and reports any listed here that systemd does not.
SYSTEMD_UNITS = {
    "sb-outlook-sync.service": "Hourly Outlook sync",
    "sb-daily-sync.service": "Daily full sync",
    "sb-noon-catchup.service": "Noon catchup",
    "sb-teams-sync.service": "Teams sync",
    "sb-calendar-sync.service": "Calendar sync",
    "sb-attachments.service": "Attachment processing",
    "sb-auth-watch.service": "Auth watcher",
    # Registered late. The VPS runs ten sb-* units but only the seven above
    # were listed, so these three had neither a job status nor a log-age signal
    # — the same hand-listed-subset gap that hid http-error from the SharePoint
    # tally. This dict is the source both check_jobs and check_sync_logs read,
    # so anything absent from it is a job nobody is watching.
    "sb-news-sync.service": "News sync",
    "sb-conversation-sync.service": "Conversation sync",
    "sb-health-check.service": "Health check",
    # Added 2026-09-29 and missed by this list for a fortnight: the same gap again.
    "sb-whatsapp-sync.service": "WhatsApp sync",
}

# Long-running services, watched when this host has them: the HTTP MCP server and
# the bot that reads it. Only a host that serves HTTP runs them, so their absence
# is not a fault, and they keep no per-run log for check_sync_logs to age.
SYSTEMD_SERVICES = {
    "sb-mcp.service": "MCP server over HTTP",
    "telegram-brain.service": "Telegram brain bot",
    # A Mac producer's reverse tunnel, so readers left on the old host reach the MCP server here.
    # Always on like the two above; where it is not installed nothing lists it.
    "sb-mcp-tunnel.service": "MCP tunnel to the readers' host",
}

IS_MACOS = sys.platform == "darwin"


def mac_producer() -> bool:
    """A Mac that builds the store: BRAIN_ROLE=producer on macOS.

    Any other Mac is a replica whose jobs run elsewhere. Read at each call, so the role is
    stated in one place, the environment. On a Mac producer the sb-* jobs are launchd system
    daemons, "<prefix>.<unit name>", and keep their unit names in this report.
    """
    return IS_MACOS and declared_role() == "producer"


# Platform-native identifiers for the jobs auto_fix needs to (re)start.
_MAC_REPLICA = IS_MACOS and not mac_producer()
AUTH_WATCH_JOB = f"{LABEL_PREFIX}.auth-watch" if _MAC_REPLICA else "sb-auth-watch.service"
LOADER_JOB = f"{LABEL_PREFIX}-sync" if _MAC_REPLICA else "sb-daily-sync.service"

# Where the script launchd starts around each job leaves "<exit code> <epoch>" of the last
# finished run, one file per job: launchd itself keeps no end time.
JOB_RECORD_DIR = Path.home() / ".local" / "state" / "jobctl"
_LAUNCHD_ROW = re.compile(r"^\s*(\S+)\s+\S+\s+(\S+\.(sb-[\w-]+|telegram-brain))\s*$")


def launchctl_bin() -> str:
    """Absolute path to launchctl.

    launchd-spawned jobs — and any invocation outside sb-health-check.sh — can
    run with a minimal PATH that omits /bin, making a bare "launchctl" raise
    FileNotFoundError. That silently turns every job into ERROR and disables
    auto_fix(). Resolving the absolute path keeps both working regardless of PATH.
    """
    for candidate in ("/bin/launchctl", "/usr/bin/launchctl"):
        if os.path.exists(candidate):
            return candidate
    return shutil.which("launchctl") or "launchctl"


def systemctl_bin() -> str:
    """Absolute path to systemctl (Linux/VPS), PATH-independent like launchctl_bin."""
    for candidate in ("/usr/bin/systemctl", "/bin/systemctl"):
        if os.path.exists(candidate):
            return candidate
    return shutil.which("systemctl") or "systemctl"


def launchd_jobs() -> dict[str, dict]:
    """{unit: {"label", "running"}} for each job of ours in launchd's system domain.

    Needs no root. Raises OSError when launchd does not answer, so that silence never
    reads as "no jobs".
    """
    try:
        out = subprocess.run(
            [launchctl_bin(), "print", "system"], capture_output=True, text=True, timeout=30
        )
    except subprocess.SubprocessError as e:
        raise OSError(f"launchctl did not answer ({type(e).__name__})") from None
    _, found, services = (out.stdout or "").partition("\n\tservices = {\n")
    if out.returncode != 0 or not found:
        raise OSError(f"launchctl could not list the jobs (exit {out.returncode})")
    jobs = {}
    for line in services.partition("\n\t}")[0].splitlines():
        row = _LAUNCHD_ROW.match(line)
        if row:
            pid, label, name = row.groups()
            jobs[f"{name}.service"] = {"label": label, "running": pid not in ("0", "-")}
    return jobs


def kick_job(label: str):
    """(Re)start a scheduled job by its platform-native identifier:
    `launchctl kickstart` on macOS, `systemctl --user start` on Linux (VPS).

    --no-block because every sb-* unit is Type=oneshot, and a blocking start
    waits for the whole job. The 30 s timeout then killed the client while
    systemd went on running the job, so the report said "Failed to kick" for a
    sync that finished seven minutes later.

    On a Mac producer the job is a system daemon: starting it takes root, through a
    sudoers rule for this one command.
    """
    if mac_producer():
        job = launchd_jobs().get(label)
        if job is None:
            raise OSError(f"{label} is not loaded")
        return subprocess.run(
            ["/usr/bin/sudo", "-n", launchctl_bin(), "kickstart", f"system/{job['label']}"],
            capture_output=True,
            timeout=30,
        )
    if IS_MACOS:
        uid = os.getuid()
        return subprocess.run(
            [launchctl_bin(), "kickstart", f"gui/{uid}/{label}"],
            capture_output=True,
            timeout=30,
        )
    return subprocess.run(
        [systemctl_bin(), "--user", "start", "--no-block", label],
        capture_output=True,
        timeout=30,
    )


def _kick_outcome(label: str, queued: str) -> str:
    """Kick a job and say what actually happened: `queued` when the service
    manager accepted it, otherwise the return code and the tail of its stderr.
    Reading the return code is the point; a refused restart used to be
    reported as done."""
    try:
        proc = kick_job(label)
    except Exception as e:
        return f"Failed to kick {label}: {e}"
    if proc.returncode == 0:
        return queued
    stderr = proc.stderr or b""
    if isinstance(stderr, bytes):
        stderr = stderr.decode(errors="replace")
    return f"Failed to kick {label} (rc={proc.returncode}): {stderr.strip()[-200:]}"


def get_db():
    if not DB_PATH.exists():
        return None
    return sqlite3.connect(str(DB_PATH), timeout=10)


def corpus_lag(stamp: Path | None = None, now: datetime | None = None) -> timedelta:
    """How far behind wall clock the corpus this host can see actually is.

    Zero on the machine that WRITES brain.db (it has no pull stamp at all).
    Non-zero only on a host holding a pulled replica, where it is the age of
    that copy.

    It exists because every source age below is derived from rows inside
    brain.db, and a replica cannot know anything that happened after it was
    taken. Measured against wall clock, the Mac's copy inflates EVERY source age
    by the pull gap: the pull runs 07:45..22:45, so the overnight hours pushed
    Emails past its 6h threshold and a Mac run reported "Emails: STALE" every
    single night with nothing whatsoever wrong. Ageing against the copy asks the
    only question a replica can answer, which is whether the source was healthy
    AS OF the last pull.

    Read from a stamp and NOT from brain.db's mtime, which is not the pull time:
    any reader that opens the replica read-write bumps it, and this script is
    itself such a reader, so the mtime was observed reading 4h newer than the
    pull that produced it. sb-db-pull.sh writes the stamp only after the copy
    passes its integrity check, so a failing pull freezes it and the ages it
    feeds keep growing.

    A missing stamp means zero, i.e. wall clock. That is the safe direction: it
    can only make sources look OLDER and alert sooner, never fresher. And this
    is not a way of looking away, because the replica's own freshness is
    asserted separately and loudly, by the db_pull log threshold at 11h and by
    the migration suppression expiring at 7 days.
    """
    path = DB_PULL_STAMP if stamp is None else Path(stamp)
    try:
        pulled_at = _utc(path.read_text(errors="replace").strip())
    except OSError:
        return timedelta(0)
    if pulled_at is None:
        return timedelta(0)
    return max(timedelta(0), (now or datetime.now(UTC)) - pulled_at)


def _age(ts):
    """Age of a timestamp, handling both naive-local values (macOS sqlite) and
    tz-aware UTC ones (the VPS stores Graph 'Z' timestamps). Without this, a UTC
    'Z' value is compared against local now() — inflating every age by the UTC
    offset (EEST = +3h) and tripping false STALE alerts on the VPS.

    Measured from the corpus's own observation time, not wall clock; see
    corpus_lag for why.
    """
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    ref = (datetime.now(UTC) if dt.tzinfo is not None else datetime.now()) - CORPUS_LAG
    # Never negative. A row can be newer than the observation point for two
    # ordinary reasons: a clock-skewed future timestamp, and, on a pull host,
    # anything written locally AFTER the last pull (conversation capture does
    # exactly that, and printed "-261m" before this clamp). Both mean the same
    # thing for the purposes of this report, which is "no older than we can
    # tell", and a negative age renders as nonsense while comparing as fresh.
    return max(timedelta(0), ref - dt)


def _utc(ts):
    """Parse a stored timestamp to an aware UTC datetime (naive values are local,
    matching _age). Returns None for missing/unparseable values. Used by the
    source-side checks, which compare two timestamps against an injectable now."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError):
        return None
    return dt.astimezone(UTC)


# How long each mail folder may go without new mail before the Emails row reads STALE,
# in hours. One MAX(date_received) over every folder stayed green while a folder whose
# export kept succeeding with nothing in it (a cursor skewed past its mail, see
# docs/RESTORE.md) fell silent beside folders that still flowed. On a replica, at 23:50
# on each of 61 nights to 2026-10-10, the newest Archive mail was at most 3.7 h old,
# Sent Items 11.3 h and News 1.8 h. BRAIN_HEALTH_FOLDER_LAG_HOURS overrides any of them,
# as "Sent Items=48,News=12"; 0 stops judging a folder. A folder holding no mail is not
# judged at all.
FOLDER_LAG_HOURS = {"Inbox": 6.0, "Archive": 6.0, "Sent Items": 24.0, "News": 12.0}

# The export's cursor files, one per folder (src/export/outlook_export.py _STATE_FILES).
EXPORT_STATE_DIR = DATA_ROOT / "state"
INBOX_STATE_FILE = "outlook_sync.json"
# Clock skew tolerated before an export's listing counts as starting in the future.
CURSOR_AHEAD_SLACK = timedelta(minutes=10)


def folder_lag_hours() -> dict[str, float]:
    """FOLDER_LAG_HOURS with BRAIN_HEALTH_FOLDER_LAG_HOURS applied; a malformed entry is
    skipped rather than fatal, as main() runs the checks unguarded."""
    limits = dict(FOLDER_LAG_HOURS)
    for part in os.environ.get("BRAIN_HEALTH_FOLDER_LAG_HOURS", "").split(","):
        name, sep, hours = part.partition("=")
        try:
            value = float(hours)
        except ValueError:
            continue
        if sep and name.strip() and value >= 0:
            limits[name.strip()] = value
    return limits


def _export_states(state_dir: Path) -> dict[str, dict]:
    """{file name: state} for each readable export cursor file in state_dir."""
    states: dict[str, dict] = {}
    for path in sorted(Path(state_dir).glob("outlook_sync*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            states[path.name] = data
    return states


def _inbox_export_ok_at(db, states: dict[str, dict]) -> list:
    """When the Inbox export last succeeded: its cursor file on the producer, and the
    copy every sync puts in brain.db, which is all a replica has."""
    stamps = [states.get(INBOX_STATE_FILE, {}).get("last_sync_completed_at")]
    try:
        row = db.execute(
            "SELECT value FROM sync_metadata WHERE key = 'mail_export_ok_at'"
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    stamps.append(row[0] if row else None)
    return [s for s in stamps if s]


def mail_folders(db, newest: dict, states: dict[str, dict]) -> list[dict]:
    """One entry per judged folder: the age of its newest mail against its threshold.

    The Inbox needs a second clock. Triage moves mail out of it and inbox_reconcile
    relabels that mail Archive, so the newest row still labelled Inbox was more than six
    hours old on 31 of those 33 nights with nothing wrong. Whether its export still
    succeeds says whether anyone is listening, and the fresher of the two counts.
    """
    folders = []
    for folder, hours in folder_lag_hours().items():
        stamps = [newest[folder]] if newest.get(folder) else []
        if folder == "Inbox":
            stamps += _inbox_export_ok_at(db, states)
        ages = [a for a in (_age(s) for s in stamps) if a is not None]
        if not hours or not ages:
            continue
        age, limit = min(ages), timedelta(hours=hours)
        folders.append({"folder": folder, "age": age, "limit": limit, "stale": age > limit})
    return folders


def cursors_ahead(states: dict[str, dict], now: datetime | None = None) -> list[str]:
    """Folders whose export lists from the future: its cursor, less the overlap each run
    lists again, is past the clock. Such an export succeeds and finds nothing until the
    clock catches up, its heartbeat stays fresh meanwhile, and the mail in between is
    never fetched. A cursor ahead by less than the overlap still reaches the present."""
    from src.export.outlook_export import CURSOR_OVERLAP

    now = now or datetime.now(UTC)
    ahead = []
    for name, state in states.items():
        cursor = _utc(state.get("last_seen_received_at"))
        if cursor is not None and cursor - CURSOR_OVERLAP > now + CURSOR_AHEAD_SLACK:
            ahead.append(str(state.get("folder") or name))
    return ahead


def check_emails(db, state_dir: Path | None = None):
    # `message_id > 0` excludes reverse-ingest documents, which carry NEGATIVE
    # integer ids. It does NOT exclude the news source: SQLite ranks TEXT above
    # INTEGER, so 'news:article:…' > 0 is true. Without the mailbox filter one
    # fresh news row would mask stale mail and permanently silence this alarm
    # (and the loader auto-fix keyed off it). Filtering on typeof() is not an
    # option — 13k genuine mail rows carry text ids alongside 49k integer ones.
    real_mail = "message_id > 0 AND (mailbox_name IS NULL OR mailbox_name <> 'News')"
    # One pass for the totals and each folder's newest mail, as the single query was.
    by_folder = db.execute(
        "SELECT mailbox_name, COUNT(*), MAX(date_received) FROM emails "
        "WHERE message_id > 0 GROUP BY mailbox_name"
    ).fetchall()
    mail = [(n, latest) for name, n, latest in by_folder if name != "News"]
    total = sum(n for n, _latest in mail)
    latest = max((latest for _n, latest in mail if latest), default=None)
    newest = {name: latest for name, _n, latest in by_folder if name}
    # datetime() around the column, not the bare column: stored values carry the
    # ISO 'T' separator while datetime('now', ...) renders a SPACE, and lexical
    # comparison puts 'T' (0x54) above ' ' (0x20). Every row sharing the cutoff's
    # DATE therefore passed regardless of its time — prod read 108 arrivals
    # against 35 real ones, and advertised "30 today" for a Teams source that had
    # been silent for 28 hours. datetime() also normalises 'Z', '+00:00' and the
    # 7-fractional-digit form Graph emits.
    recent_24h = db.execute(
        f"SELECT COUNT(*) FROM emails WHERE datetime(date_received) > "
        f"datetime('now', '-1 day') AND {real_mail}"
    ).fetchone()[0]
    recent_7d = db.execute(
        f"SELECT COUNT(*) FROM emails WHERE datetime(date_received) > "
        f"datetime('now', '-7 days') AND {real_mail}"
    ).fetchone()[0]

    age = _age(latest)

    states = _export_states(EXPORT_STATE_DIR if state_dir is None else state_dir)
    folders = mail_folders(db, newest, states)
    late = [f for f in folders if f["stale"]]
    ahead = cursors_ahead(states)
    if any(f["folder"] != "News" for f in folders):
        loader_stale = any(f["folder"] != "News" for f in late)
    else:
        # No mail folder this check knows: the store's newest mail against one threshold.
        loader_stale = bool(age and age > STALE_THRESHOLDS["emails"])
    stale = bool(late or ahead or loader_stale)
    return {
        "name": "Emails",
        "total": total,
        "latest": latest,
        "recent_24h": recent_24h,
        "recent_7d": recent_7d,
        "age": age,
        "folders": folders,
        "late": late,
        "cursor_ahead": ahead,
        "stale": stale,
        # What the loader can catch up: never News, which has a sync of its own.
        "loader_stale": loader_stale,
        "status": "STALE" if stale else "OK",
    }


def check_teams(db):
    total = db.execute("SELECT COUNT(*) FROM teams_messages").fetchone()[0]
    latest = db.execute("SELECT MAX(composed_at) FROM teams_messages").fetchone()[0]
    chats = db.execute("SELECT COUNT(*) FROM teams_chats").fetchone()[0]
    # `ingest_disabled` is one-way — set on a permanent-looking error, cleared
    # only by hand. A Graph-wide 403 therefore dropped 1,179 of 1,219 chats in a
    # single sweep, and message recency alone stayed green on what the 40
    # survivors still produced. Coverage has to be its own signal.
    disabled = db.execute("SELECT COUNT(*) FROM teams_chats WHERE ingest_disabled = 1").fetchone()[
        0
    ]
    threads = db.execute("SELECT COUNT(*) FROM teams_threads").fetchone()[0]
    # datetime() on both sides — see check_emails for why the bare column lied.
    recent_24h = db.execute(
        "SELECT COUNT(*) FROM teams_messages "
        "WHERE datetime(composed_at) > datetime('now', '-1 day')"
    ).fetchone()[0]

    age = _age(latest)

    # MAX(composed_at) measures whether COLLEAGUES were talking, which is not a
    # property of this system. Greek August and every weekend produce genuinely
    # silent stretches — two Saturdays in Aug 2026 recorded zero messages — so a
    # message-age alarm pages on a healthy pipeline until it gets ignored.
    # last_pulled_at is stamped by the sync on every poll whether or not the chat
    # said anything, so it separates "nobody spoke" from "we stopped listening".
    try:
        last_pull = db.execute("SELECT MAX(last_pulled_at) FROM teams_chats").fetchone()[0]
        pull_supported = True
    except sqlite3.OperationalError:
        last_pull, pull_supported = None, False
    pull_age = _age(last_pull)

    # When the corpus shrank (v19). The count says 1,179 chats are gone; the
    # date says whether they went in one instant — a Graph-wide outage — or a
    # few at a time as rooms were archived. Diagnosing the August sweep needed a
    # DB dig precisely because nothing recorded this. NULL on pre-v19 rows, and
    # on any DB predating the column: never let a missing one kill the report.
    try:
        disabled_at = db.execute(
            "SELECT MAX(ingest_disabled_at) FROM teams_chats WHERE ingest_disabled = 1"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        disabled_at = None

    if not pull_supported:
        # Pre-v18 schema has no heartbeat; message recency is all there is.
        stale = bool(age and age > STALE_THRESHOLDS["teams"])
    elif chats == 0:
        stale = False
    elif pull_age is None:
        stale = True  # chats on the books and not one has ever been polled
    else:
        stale = pull_age > STALE_THRESHOLDS["teams_pull"]
    # A handful of archived teams and guest-only channels are legitimately
    # unreadable, so only a large share means ingestion has quietly shrunk.
    coverage_lost = chats > 0 and disabled > chats * TEAMS_DISABLED_WARN_SHARE
    if stale:
        status = "STALE"
    elif coverage_lost:
        status = "WARN"
    else:
        status = "OK"
    return {
        "name": "Teams",
        "total": total,
        "chats": chats,
        "chats_disabled": disabled,
        "threads": threads,
        "latest": latest,
        "recent_24h": recent_24h,
        "age": age,
        "last_pull": last_pull,
        "pull_age": pull_age,
        "disabled_at": disabled_at,
        "stale": stale,
        "coverage_lost": coverage_lost,
        "status": status,
    }


def count_unregistered_attachment_dirs(db, root: Path | None = None) -> int:
    """Downloaded attachment directories the database has no email for.

    outlook-cli writes binaries into a directory per message, and a
    separate pass registers them as rows. That pass DEFERS any directory whose
    message_id has no row in `emails`, so a directory whose email never loaded is
    deferred again on every run, for ever. Nothing downstream reads the disk, so
    an unregistered directory is invisible to search_attachments and
    attachment_image_search alike, and check_attachments counts
    attachment_content rows and therefore stays perfectly consistent while the
    shortfall grows underneath it. The user's own scar in a new place: an
    attachment exists when the table says so, never because the file is on disk.

    ASKS ABOUT REFERENCES, NOT ABOUT NAMES, and the distinction is not academic.
    The obvious test, "is this directory's name a message_id in `emails`",
    over-reported by 44% on prod: 3,481 directories against a true 1,946. The
    difference is reverse-ingested documents, which carry a NEGATIVE message_id
    but are filed under `str(abs(message_id))` by
    attachment_pipeline.py:586, so their directory name can never match the row
    that already registers them perfectly well. Their file_path does match, and
    file_path is what the pipeline actually resolves, so that is the honest
    question to ask.

    Compared on the message id in the directory's BASENAME (src/message_names.py)
    rather than on its full path, because
    file_path is stored absolute and this script has no guaranteed CWD.
    """
    return sum(split_unregistered_attachment_dirs(db, root))


def split_unregistered_attachment_dirs(
    db, root: Path | None = None, grace_days: float = ORPHAN_GRACE_DAYS, now: float | None = None
) -> tuple[int, int, int]:
    """Unregistered directories, split into (pending, abandoned, copies).

    `pending` is a real backlog: the registrar has not caught up, or has stopped
    running, and a future run will clear it. That is worth a WARN.

    `abandoned` never will be. A Graph message id encodes its containing folder,
    so triaging a message into Archive-<year> mints a new id and retires the old
    one; deleting it retires the id outright. Either way the directory written
    under the old id can never be matched to an email again, and M365 answers
    ErrorItemNotFound for all of them. Counting those alongside the backlog is
    what pinned this check to WARN through every round of fixes: 1,955 of them,
    3.88 GiB, accrued between April and August 2026 at roughly 400 a month.

    Reported, not hidden, and in check_sharepoint's words: "no longer retried".

    `copies` holds nothing but byte copies of files the table already registers
    (_holds_only_copies): the moved message's attachments were downloaded again
    under its new id and registered there. Nothing in such a directory is missing
    from search, and the orphan reaper deletes it once the sweep policy says
    apply. 921 of the 946 unregistered directories on the producer on 2026-10-07
    were copies; counted as pending or abandoned they kept the row at WARN for
    good. A directory with one file found nowhere else, or with no file, is
    pending or abandoned as before.
    """
    root = ATTACHMENTS_DIR if root is None else Path(root)
    try:
        on_disk = {e.name for e in os.scandir(root) if e.is_dir()}
    except OSError:
        return 0, 0, 0
    if not on_disk:
        return 0, 0, 0
    try:
        referenced = {
            message_id_of(os.path.basename(os.path.dirname(fp)))
            for (fp,) in db.execute("SELECT file_path FROM attachments WHERE file_path IS NOT NULL")
        }
    except sqlite3.OperationalError:
        # Same posture as check_sharepoint: main() runs the checks unguarded, so
        # a missing table here would take down the whole nightly report over a
        # secondary count. Its absence would be loud everywhere else anyway.
        return 0, 0, 0
    try:
        hashed = db.execute(
            "SELECT sha256, file_size FROM attachments WHERE sha256 IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        hashed = []  # a store from before the hash column: nothing can be proved a copy
    held = {sha for sha, _size in hashed}
    # Hash only a file whose size some registered copy has, unless a row's size is unknown.
    sizes = None if any(size is None for _sha, size in hashed) else {s for _h, s in hashed}
    pending = abandoned = copies = 0
    for name in (n for n in on_disk if message_id_of(n) not in referenced):
        if _holds_only_copies(root / name, held, sizes):
            copies += 1
        elif is_abandoned_orphan(root / name, grace_days, now):
            abandoned += 1
        else:
            pending += 1
    return pending, abandoned, copies


def _holds_only_copies(directory: Path, held: set[str], sizes: set[int] | None) -> bool:
    """Whether the directory has files and every one is byte-identical to a registered one."""
    if not held:
        return False
    try:
        files = [e for e in os.scandir(directory) if e.is_file(follow_symlinks=False)]
        if not files:
            return False
        for e in files:
            if sizes is not None and e.stat(follow_symlinks=False).st_size not in sizes:
                return False
            if sha256_of_file(Path(e.path)) not in held:
                return False
    except OSError:
        return False  # vanished or unreadable mid-check: not proved a copy
    return True


# Two attachment_content queries served by covering indexes (schema v32, src/store/schema.py
# ATTACHMENT_CONTENT_INDEXES). Neither may touch a column its index lacks: extracted_text sits
# ahead of every column behind it, so one more column and every stored text is read again.
# SUMMARISED_ATTACHMENT_IDS_SQL lives in the schema module, beside its index.
# The newest as an instant, in UTC: llm_extracted_at is local time with no offset until `brain
# maint utc-stamps` has run, and UTC after 2026-10-16 (src/store/stamps.py).
LATEST_LLM_EXTRACTION_SQL = (
    f"SELECT {iso_sql('MAX(' + instant_sql('llm_extracted_at') + ')')}"
    " FROM attachment_content WHERE llm_status = 'extracted'"
)


def check_attachments(db):
    total = db.execute("SELECT COUNT(*) FROM attachment_content").fetchone()[0]
    extracted = db.execute(
        "SELECT COUNT(*) FROM attachment_content WHERE extraction_status = 'extracted'"
    ).fetchone()[0]
    failed = db.execute(
        "SELECT COUNT(*) FROM attachment_content WHERE extraction_status = 'failed'"
    ).fetchone()[0]
    llm_done = db.execute(
        "SELECT COUNT(*) FROM attachment_content WHERE llm_status = 'extracted'"
    ).fetchone()[0]
    # "pending" = actionable Phase-2 queue only: extracted text still awaiting an
    # LLM summary. Rows whose text extraction was skipped (no text) or failed
    # (corrupt/encrypted) also carry llm_status='pending' but can never be
    # summarized — counting them inflated the backlog to thousands of phantom items.
    llm_pending = db.execute(
        "SELECT COUNT(*) FROM attachment_content "
        "WHERE extraction_status = 'extracted' AND llm_status = 'pending'"
    ).fetchone()[0]
    llm_no_text = db.execute(
        "SELECT COUNT(*) FROM attachment_content "
        "WHERE extraction_status IN ('skipped', 'failed') AND llm_status = 'pending'"
    ).fetchone()[0]
    # Rights- or password-protected originals: their text exists and needs rights, so they
    # are neither a reader's failure nor a file with nothing to read, and counted with either
    # they would read as one. Phase 1 records them as 'encrypted'.
    encrypted = db.execute(
        "SELECT COUNT(*) FROM attachment_content WHERE extraction_status = 'encrypted'"
    ).fetchone()[0]
    llm_failed = db.execute(
        "SELECT COUNT(*) FROM attachment_content WHERE llm_status = 'failed'"
    ).fetchone()[0]
    latest_llm = db.execute(LATEST_LLM_EXTRACTION_SQL).fetchone()[0]

    age = _age(latest_llm)

    stale = age and age > STALE_THRESHOLDS["attachments_llm"]
    pct = (extracted * 100 / total) if total > 0 else 0
    unregistered, abandoned, copies = split_unregistered_attachment_dirs(db)
    return {
        "name": "Attachments",
        "total": total,
        "unregistered": unregistered,
        "abandoned": abandoned,
        "copies": copies,
        "text_extracted": extracted,
        "text_failed": failed,
        "text_pct": pct,
        "encrypted": encrypted,
        "llm_done": llm_done,
        "llm_pending": llm_pending,
        "llm_no_text": llm_no_text,
        "llm_failed": llm_failed,
        "latest_llm": latest_llm,
        "age": age,
        "stale": stale,
        "status": "STALE"
        if stale
        else ("WARN" if llm_failed > 200 or unregistered > ATTACHMENT_UNREGISTERED_WARN else "OK"),
    }


def check_attachment_lag(db):
    """How long attachments wait for their text, and extracted ones for a summary.

    A document mailed in the morning reached search only after the 02:00 pass on most
    days: 15-63% of a day's attachments got their text more than six hours after they
    were downloaded, the slowest after 45 hours, and nothing said so. The text queue is
    Phase 1's own (an attachment with no content row); the summary queue is extracted
    text still waiting for the model, the same rows check_attachments counts as pending.
    Both come from src/store/attachment_backlog.py, which the MCP `stats` tool reads too,
    and neither reads a finished attachment's stored text.
    """
    try:
        (text_n, text_oldest), (summary_n, summary_oldest) = attachment_backlog(db)
    except sqlite3.OperationalError as e:
        # Same posture as check_attachments: main() runs the checks unguarded.
        return {"name": "Attachment lag", "status": "WARN", "note": f"unreadable: {e}"}
    text_age, summary_age = _age(text_oldest), _age(summary_oldest)
    late = []
    if text_age is not None and text_age > STALE_THRESHOLDS["attachment_text_warn"]:
        late.append(f"oldest awaiting text {format_age(text_age)}")
    if summary_age is not None and summary_age > STALE_THRESHOLDS["attachment_summary_warn"]:
        late.append(f"oldest awaiting a summary {format_age(summary_age)}")
    ages = [a for a in (text_age, summary_age) if a is not None]
    return {
        "name": "Attachment lag",
        "total": text_n + summary_n,
        "age": max(ages, default=None),
        "text_pending": text_n,
        "text_age": text_age,
        "summary_pending": summary_n,
        "summary_age": summary_age,
        "note": "; ".join(late) if late else None,
        "status": "WARN" if late else "OK",
    }


def attachment_lag_detail(c: dict) -> str:
    """The report's parenthesis for the Attachment lag row."""
    if "text_pending" not in c:
        return f" ({c.get('note', '')})"
    extra = (
        f" ({c['text_pending']:,} awaiting text, oldest {format_age(c['text_age'])};"
        f" {c['summary_pending']:,} awaiting a summary, oldest {format_age(c['summary_age'])}"
    )
    if c.get("note"):
        extra += f"; over a day: {c['note']}"
    return extra + ")"


# Yesterday's model spend above this many US dollars is a WARN; BRAIN_DAILY_SPEND_WARN_USD
# overrides it. Steady state is $20-27 a weekday at Vertex eu prices (audit 2026-10-11), so 60
# is a backfill or a runaway, not a busy day.
SPEND_WARN_USD = 60.0


def _spend_warn_usd() -> float:
    raw = os.environ.get("BRAIN_DAILY_SPEND_WARN_USD", "").strip()
    try:
        value = float(raw)
    except ValueError:
        return SPEND_WARN_USD
    return value if value > 0 else SPEND_WARN_USD


def _model_work_on(db, day) -> tuple[int, int]:
    """Mail received that day that carries a summary, and attachment summaries written that day:
    the store's own evidence that the model was called. Both read through an index.

    The day is UTC. llm_extracted_at was local time until 2026-10-16 and is UTC since (src/store/
    stamps.py), so it is compared as an instant, inside a text range a day wider either side that
    keeps the index's range scan."""
    start, end = day.isoformat(), (day + timedelta(days=1)).isoformat()
    wide = (day - timedelta(days=1)).isoformat(), (day + timedelta(days=2)).isoformat()
    when = instant_sql("llm_extracted_at")
    try:
        emails = db.execute(
            "SELECT COUNT(*) FROM emails WHERE date_received >= ? AND date_received < ?"
            " AND COALESCE(summary, '') != '' AND message_id > 0"
            " AND (mailbox_name IS NULL OR mailbox_name <> 'News')",
            (start, end),
        ).fetchone()[0]
        attachments = db.execute(
            "SELECT COUNT(*) FROM attachment_content WHERE llm_status = 'extracted'"
            " AND llm_extracted_at >= ? AND llm_extracted_at < ?"
            f" AND {when} >= julianday(?) AND {when} < julianday(?)",
            (*wide, start, end),
        ).fetchone()[0]
    except sqlite3.Error:
        return 0, 0
    return emails, attachments


def check_llm_spend(db, log_dir: Path | None = None, now: datetime | None = None, warn_usd=None):
    """Yesterday's (UTC) model calls, tokens and cost by call site, from the usage log that
    src/extract/claude_extract.py writes, priced by src/llm_cost.py.

    WARN above the daily threshold, or when a call used a model the rate table cannot price.
    STALE when the log holds no call for a day on which the store shows model work: a log that
    stopped being written must not read as a cheap day. N/A on a replica: the calls are the
    producer's, and so is the log. Never raises: main() runs the checks unguarded."""
    from src.llm_cost import newest_usage_at, usage_for_day

    now = now or datetime.now(UTC)
    day = (now.astimezone(UTC) - timedelta(days=1)).date()
    warn = _spend_warn_usd() if warn_usd is None else warn_usd
    row = {"name": "LLM spend", "day": day.isoformat(), "warn_usd": warn, "stale": False}
    if is_replica():
        return {
            **row,
            "total": "?",
            "age": None,
            "status": "N/A",
            "note": "the usage log is kept on the producer",
        }
    log_dir = Path(log_dir or DATA_ROOT)
    try:
        usage = usage_for_day(log_dir, day)
        newest = newest_usage_at(log_dir, now)
    except OSError as e:
        return {**row, "total": "?", "age": None, "status": "WARN", "note": f"unreadable: {e}"}
    usage = usage or {
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "unpriced_calls": 0,
        "sites": {},
    }
    # Never negative, as in _age: a skewed clock must not print "-170m".
    age = max(timedelta(0), now - newest) if newest else None
    row.update(usage, total=usage["calls"], age=age)
    if usage["calls"] == 0:
        emails, attachments = _model_work_on(db, day)
        if emails or attachments:
            row.update(
                status="STALE",
                stale=True,
                note=(
                    f"no call logged, though {emails:,} emails and {attachments:,} attachment"
                    " summaries came in that day: is the usage log being written?"
                ),
            )
            return row
    problems = []
    if usage["cost_usd"] > warn:
        problems.append(f"over the ${warn:,.0f} daily threshold")
    if usage["unpriced_calls"]:
        problems.append(f"{usage['unpriced_calls']:,} calls on a model with no rate")
    row["status"] = "WARN" if problems else "OK"
    if problems:
        row["note"] = "; ".join(problems)
    return row


def llm_spend_detail(c: dict) -> str:
    """The report's parenthesis for the LLM spend row."""
    if "cost_usd" not in c:
        return f" ({c.get('note', '')})"
    extra = (
        f" ({c['day']} UTC: ${c['cost_usd']:,.2f}, {c['input_tokens']:,} in and"
        f" {c['output_tokens']:,} out tokens"
    )
    if c.get("note"):
        extra += f"; {c['note']}"
    return extra + ")"


def llm_spend_lines(c: dict) -> list[str]:
    """One line per call site, the costliest first."""
    out = []
    for site, s in sorted(c.get("sites", {}).items(), key=lambda kv: -kv[1]["cost_usd"]):
        name = site.removeprefix("src.").removeprefix("extract.")
        cost = f"${s['cost_usd']:,.2f}"
        out.append(
            f"  {name:<44} {s['calls']:>6,} calls {s['input_tokens']:>13,} in"
            f" {s['output_tokens']:>11,} out {cost:>10}"
        )
    return out


# What scripts/backup_db.py writes: a daily snapshot, and its encrypted archive on a host
# that holds the key. BRAIN_BACKUP_DIR and BRAIN_BACKUP_OFFSITE_DIR move them, and
# BRAIN_RESTORE_DRILL_STAMP the stamp a person writes after a restore drill (docs/RESTORE.md).
BACKUP_PATTERN = "brain-*.db"
BACKUP_ARCHIVE_PATTERN = "brain-*.db.zst.enc"
RESTORE_DRILL_STAMP = STATE_DIR / "restore-drill.stamp"


def _newest_file(directory: Path, pattern: str) -> tuple[int, datetime | None]:
    """(count, newest mtime) of the files matching pattern in directory."""
    stamps = []
    for path in directory.glob(pattern):
        try:
            stamps.append(datetime.fromtimestamp(path.stat().st_mtime, UTC))
        except OSError:
            continue  # pruned while this ran
    return len(stamps), max(stamps, default=None)


def _stamp_age(path: Path, now: datetime) -> timedelta | None:
    """Age of a stamp file: the ISO-8601 time on its first line, else its mtime."""
    try:
        lines = path.read_text(errors="replace").strip().splitlines()
        written = _utc(lines[0]) if lines else None
        if written is None:
            written = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError:
        return None
    return max(timedelta(0), now - written)


def check_backups(local_dir=None, offsite_dir=None, drill_stamp=None, now=None):
    """Age of the newest snapshot and of the newest encrypted archive, and of the last
    restore drill when one was recorded.

    Nothing asserted on backups: the nightly report covered the data and the jobs, so a
    backup step that stopped (it runs under `|| echo WARN` inside the daily sync) went
    unseen until somebody needed one. STALE past a day and two hours, which fails the
    freshness ping. A host with no backups directory is not judged, nor is a replica,
    whose snapshots are the producer's, unless BRAIN_BACKUP_OFFSITE_DIR names the
    archives it pulls. A drill older than five weeks is a WARN.
    """
    now = now or datetime.now(UTC)
    local = Path(local_dir or os.environ.get("BRAIN_BACKUP_DIR") or DATA_ROOT / "backups")
    explicit = offsite_dir or os.environ.get("BRAIN_BACKUP_OFFSITE_DIR")
    offsite = Path(explicit) if explicit else local / "offsite"
    stamp = Path(drill_stamp or os.environ.get("BRAIN_RESTORE_DRILL_STAMP") or RESTORE_DRILL_STAMP)
    row: dict = {"name": "Backups", "total": "?", "age": None, "archive_age": None}
    replica = is_replica()
    if replica and not (explicit and offsite.is_dir()):
        return {**row, "status": "N/A", "note": "snapshots are taken on the producer"}
    if not replica and not local.is_dir():
        return {**row, "status": "N/A", "note": f"no backups directory at {local}"}

    problems, notes = [], []
    if not replica:
        count, newest = _newest_file(local, BACKUP_PATTERN)
        row.update(total=count, age=None if newest is None else now - newest)
        if newest is None:
            problems.append(f"no snapshot in {local}")
        elif now - newest > STALE_THRESHOLDS["backup"]:
            problems.append(f"newest snapshot {format_age(now - newest)} old")
    if offsite.is_dir():
        archives, newest = _newest_file(offsite, BACKUP_ARCHIVE_PATTERN)
        row["archive_age"] = None if newest is None else now - newest
        if replica:
            row.update(total=archives, age=row["archive_age"])
        if newest is None:
            problems.append(f"no encrypted archive in {offsite}")
        elif now - newest > STALE_THRESHOLDS["backup_offsite"]:
            problems.append(f"newest encrypted archive {format_age(now - newest)} old")
    else:
        notes.append("no encrypted archives on this host")  # no key here: by design
    stale = bool(problems)
    drill_age = _stamp_age(stamp, now)
    row["drill_age"] = drill_age
    drill_late = drill_age is not None and drill_age > STALE_THRESHOLDS["restore_drill_warn"]
    if drill_late:
        problems.append(f"last restore drill {format_age(drill_age)} ago")
    status = "STALE" if stale else ("WARN" if drill_late else "OK")
    return {**row, "note": "; ".join(problems + notes) or None, "status": status}


def backups_detail(c: dict) -> str:
    """The report's parenthesis for the Backups row."""
    parts = []
    if c.get("archive_age") is not None:
        parts.append(f"newest archive {format_age(c['archive_age'])} old")
    if c.get("drill_age") is not None:
        parts.append(f"restore drill {format_age(c['drill_age'])} ago")
    if c.get("note"):
        parts.append(c["note"])
    return f" ({'; '.join(parts)})" if parts else ""


# The nightly restic run: a ROOT system unit, not one of the sb-* user units, whose script
# (restic-backup.sh) logs "backup completed <ISO time>" when it succeeds. The health check's
# user reads the system journal through the systemd-journal group, with no sudo.
RESTIC_UNIT = "restic-backup.service"
RESTIC_DONE = "backup completed "
# How far back the journal is read: a week of nights, so a dead backup reads as days old.
RESTIC_LOOKBACK = timedelta(days=7)


# A Mac producer has no journal: its root daemon appends the same line to this log.
RESTIC_LOG = Path("/var/log/restic-backup.log")


def _restic_completions(text: str) -> list[datetime]:
    """The times named by the "backup completed <ISO time>" lines; a line without one is
    skipped, so only a stated time counts as a backup."""
    stamps = []
    for line in text.splitlines():
        if RESTIC_DONE not in line:
            continue
        words = line.split(RESTIC_DONE, 1)[1].split()
        when = _utc(words[0]) if words else None
        if when is not None:
            stamps.append(when)
    return stamps


def check_restic(run=None, now=None):
    """Age of the newest restic backup, from the "backup completed" line its unit logs.

    restic ran every night and nothing read its journal, so a repository that stopped
    accepting snapshots would have gone unseen like the backups before check_backups.
    STALE past a day and a half, or with no completed backup in the last week, which fails
    the freshness ping. A host without the unit (a replica, CI) is not judged. A
    journal that cannot be read is a WARN; nothing here raises into the report. A Mac
    producer is judged by its log file, and one that is missing or unreadable is STALE.
    """
    run = run or subprocess.run
    now = now or datetime.now(UTC)
    row: dict = {"name": "Restic", "total": "?", "age": None}
    if mac_producer():
        try:
            text = RESTIC_LOG.read_text(errors="replace")
        except OSError as e:
            return {
                **row,
                "status": "STALE",
                "note": f"{RESTIC_LOG} could not be read ({type(e).__name__})",
            }
        return _restic_verdict(row, text, now, str(RESTIC_LOG))
    try:
        unit = run(
            [systemctl_bin(), "cat", RESTIC_UNIT], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return {**row, "status": "N/A", "note": "no systemctl on this host"}
    if unit.returncode != 0:
        return {**row, "status": "N/A", "note": f"no {RESTIC_UNIT} on this host"}
    since = now - RESTIC_LOOKBACK
    cmd = [
        _journalctl_bin(),
        "-u",
        RESTIC_UNIT,
        f"--since=@{int(since.timestamp())}",
        "-o",
        "cat",
        "--no-pager",
    ]
    try:
        result = run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return {
            **row,
            "status": "WARN",
            "note": f"the journal could not be read ({type(e).__name__})",
        }
    if result.returncode != 0:
        return {
            **row,
            "status": "WARN",
            "note": f"the journal could not be read (exit {result.returncode})",
        }
    return _restic_verdict(row, result.stdout or "", now, "the journal")


def _restic_verdict(row: dict, text: str, now: datetime, where: str) -> dict:
    """The Restic row from the completion lines of the last week in `text`."""
    stamps = [t for t in _restic_completions(text) if t >= now - RESTIC_LOOKBACK]
    if not stamps:
        days = RESTIC_LOOKBACK.days
        return {
            **row,
            "total": 0,
            "status": "STALE",
            "note": f"no '{RESTIC_DONE.strip()}' in {where} for {days} days",
        }
    age = max(timedelta(0), now - max(stamps))
    stale = age > STALE_THRESHOLDS["restic"]
    return {
        **row,
        "total": len(stamps),
        "age": age,
        "note": f"newest backup {format_age(age)} old" if stale else None,
        "status": "STALE" if stale else "OK",
    }


def check_job_runs(db, now=None):
    """The job_runs ledger (issue 173): runs that failed in the last day, and runs still
    'running' twelve hours after they started.

    Every `brain` command opens a run and closes it ok or failed, so a failure shows here
    even when the unit's next run made it good, and a run its unit killed with SIGKILL stays
    'running' until the next run on its host closes it (job_runs._reap). Both are a WARN
    naming the jobs. Read only, judged on the stamps; a
    store without the table is not judged.
    """
    now = now or datetime.now(UTC)
    row: dict = {"name": "Job runs", "total": "?", "age": None}
    try:
        held = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'job_runs'"
        ).fetchone()
        if not held:
            return {**row, "status": "N/A", "note": "no job_runs table in this store"}
        started = instant_sql("started_at")
        day = (now - STALE_THRESHOLDS["job_runs_failed"]).isoformat()
        hung_before = (now - STALE_THRESHOLDS["job_run_hung_warn"]).isoformat()
        total, newest = db.execute(
            f"SELECT COUNT(*), {iso_sql(f'MAX({started})')} FROM job_runs"
            f" WHERE stage = 'run' AND {started} >= julianday(?)",
            (day,),
        ).fetchone()
        failed = dict(
            db.execute(
                f"SELECT job, COUNT(*) FROM job_runs WHERE stage = 'run' AND status = 'failed'"
                f" AND {started} >= julianday(?) GROUP BY job ORDER BY COUNT(*) DESC, job",
                (day,),
            ).fetchall()
        )
        hung = [
            {"job": job, "started_at": at, "host": host, "pid": pid}
            for job, at, host, pid in db.execute(
                f"SELECT job, started_at, host, pid FROM job_runs WHERE stage = 'run'"
                f" AND status = 'running' AND {started} < julianday(?) ORDER BY {started}",
                (hung_before,),
            ).fetchall()
        ]
    except sqlite3.Error as e:
        return {**row, "status": "WARN", "note": f"unreadable: {e}"}
    newest_at = _utc(newest)
    if newest_at is not None:
        row["age"] = max(timedelta(0), now - newest_at)
    parts = []
    if failed:
        parts.append(
            "failed in the last 24h: " + ", ".join(f"{job} {n}" for job, n in failed.items())
        )
    if hung:
        parts.append(
            "running for over 12h: "
            + ", ".join(
                f"{h['job']} since {str(h['started_at'])[:16]}"
                + (f" (pid {h['pid']} on {h['host']})" if h["pid"] else "")
                for h in hung
            )
        )
    return {
        **row,
        "total": total,
        "failed": failed,
        "hung": hung,
        "note": "; ".join(parts) or None,
        "status": "WARN" if parts else "OK",
    }


MAIL_LOSS_FILE = "mail_loss.json"


def _mail_loss_file(path: Path, now: datetime) -> dict | None:
    """The 02:00 pass's counts (src/export/mail_reconcile.py write_mail_loss), or None
    when the file is missing, unreadable or older than STALE_THRESHOLDS["mail_loss_file"]."""
    try:
        data = json.loads(path.read_text())
        written = _utc(data.get("updated_at"))
        counts = {
            "fetch_gave_up": int(data["fetch_gave_up"]),
            "quarantined": int(data["quarantined"]),
            "last_gave_up_at": data.get("last_gave_up_at"),
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    if written is None or now - written > STALE_THRESHOLDS["mail_loss_file"]:
        return None
    return {**counts, "age": max(timedelta(0), now - written), "source": MAIL_LOSS_FILE}


def _mail_loss_on_disk(state: Path, staging: Path) -> dict:
    """The same counts, read from the cursor files and the quarantine directory."""
    gave_up, dated = 0, []
    for s in _export_states(state).values():
        entries = s.get("fetch_gave_up")
        if isinstance(entries, list):
            gave_up += len(entries)
            dated += [
                e["gave_up_at"] for e in entries if isinstance(e, dict) and e.get("gave_up_at")
            ]
    quarantine = staging / "quarantine"
    quarantined = sum(1 for p in quarantine.iterdir() if p.is_file()) if quarantine.is_dir() else 0
    return {
        "fetch_gave_up": gave_up,
        "quarantined": quarantined,
        "last_gave_up_at": max(dated, default=None),
        "age": None,
        "source": "the cursor files",
    }


def check_mail_loss(state_dir=None, staging_dir=None, now=None):
    """Mail the export gave up fetching, and staging batches set aside as unreadable.

    Neither reaches the store and neither showed anywhere but a log line: a message whose
    fetch failed run after run is dropped from the retry list into fetch_gave_up, and a
    batch that will not parse is moved into staging/quarantine. The 02:00 pass writes both
    counts to state/mail_loss.json; while that file is fresh it is read, otherwise they are
    counted here from the cursor files and the quarantine directory.

    A quarantined batch is a WARN until someone deals with it. A give-up is a WARN for a
    week: the cursor keeps its last give-ups for good, so a count alone would stay above
    zero and warn for ever, and an older or undated one is reported as history.
    """
    now = now or datetime.now(UTC)
    state = Path(state_dir) if state_dir is not None else EXPORT_STATE_DIR
    staging = Path(staging_dir) if staging_dir is not None else DATA_ROOT / "staging"
    row: dict = {"name": "Mail loss", "total": "?", "age": None}
    if not state.is_dir():
        return {**row, "status": "N/A", "note": "no export state on this host"}
    counts = _mail_loss_file(state / MAIL_LOSS_FILE, now) or _mail_loss_on_disk(state, staging)
    gave_up, quarantined = counts["fetch_gave_up"], counts["quarantined"]
    last = _utc(counts["last_gave_up_at"])
    recent = last is not None and now - last <= STALE_THRESHOLDS["mail_gave_up_recent"]
    parts = []
    if gave_up:
        when = f", the newest {format_age(max(timedelta(0), now - last))} ago" if last else ""
        parts.append(
            f"{gave_up:,} messages given up after repeated fetch failures{when}"
            " (python -m src.cli mail-reconcile lists the mail the store lacks)"
        )
    if quarantined:
        parts.append(f"{quarantined:,} staging batches quarantined in {staging / 'quarantine'}")
    return {
        **row,
        "total": gave_up + quarantined,
        "age": counts["age"],
        "fetch_gave_up": gave_up,
        "quarantined": quarantined,
        "last_gave_up_at": counts["last_gave_up_at"],
        "source": counts["source"],
        "note": "; ".join(parts) or None,
        "status": "WARN" if quarantined or recent else "OK",
    }


def _hours_since_stored(db, f, now: float) -> float:
    """How long a removable file has been removable: since its text was stored, or its own
    age when no row says when. The check can run while a sync stores text, and an old file
    stored a minute ago is not a stopped sweep (2026-10-25 23:52, six files)."""
    age_h = (now - f.mtime) / 3600
    if not f.attachment_ids:
        return age_h
    marks = ",".join("?" * len(f.attachment_ids))
    (julian,) = db.execute(
        f"SELECT MAX({instant_sql('extracted_at')}) FROM attachment_content"
        f" WHERE attachment_id IN ({marks})",
        f.attachment_ids,
    ).fetchone()
    if julian is None:
        return age_h
    return min(age_h, (now - (julian - 2440587.5) * 86400) / 3600)


def check_files_on_disk(db):
    """Attachment and SharePoint files the VPS still holds, by state (src/store/file_sweep.py).

    OK while the sweep policy is report-only: until the backlog deletion is confirmed, the
    stored files are supposed to be there. Once the policy turns deletion on, a stored file
    the policy covers should be gone within the hour, so one older than STALL_HOURS means
    the sweep stopped running. An image the vision pass has owed for longer than
    IMAGE_WAIT_HOURS is its own warning.
    """
    from src.store import file_sweep

    try:
        files = file_sweep.classify_files(db, ATTACHMENTS_DIR)
        files += file_sweep.classify_sharepoint_files(db, SHAREPOINT_DATA_DIR)
    except (sqlite3.OperationalError, OSError) as e:
        # Same posture as check_attachments: main() runs the checks unguarded, so an
        # exception here would take down the whole report.
        return {"name": "Files on disk", "status": "WARN", "error": str(e)}
    policy = file_sweep.load_policy()
    problem = file_sweep.policy_problem()
    cutoff = policy.only_newer_than.timestamp() if policy.only_newer_than else None
    now = time.time()
    counts = dict.fromkeys(file_sweep.STATES, 0)
    total_bytes = stalled = image_late = 0
    for f in files:
        counts[f.state] += 1
        total_bytes += f.size
        age_h = (now - f.mtime) / 3600
        covered = policy.apply and (cutoff is None or f.mtime >= cutoff)
        if (
            f.state == file_sweep.DELETABLE
            and covered
            and age_h > file_sweep.STALL_HOURS
            and _hours_since_stored(db, f, now) > file_sweep.STALL_HOURS
        ):
            stalled += 1
        if f.state == file_sweep.PENDING_IMAGE and age_h > file_sweep.IMAGE_WAIT_HOURS:
            image_late += 1
    return {
        "name": "Files on disk",
        "total": len(files),
        "bytes": total_bytes,
        "counts": counts,
        "stalled": stalled,
        "image_late": image_late,
        "mode": "apply" if policy.apply else "report-only",
        "policy_problem": problem,
        "status": "WARN" if stalled or image_late or problem else "OK",
    }


def files_on_disk_detail(c: dict) -> str:
    """The report's parenthesis for the Files on disk row."""
    from src.store import file_sweep

    if c.get("error"):
        return f" (could not scan the attachments tree: {c['error']})"
    k = c.get("counts", {})
    extra = (
        f" ({c.get('bytes', 0) / 2**30:.1f} GB; {k.get('deletable', 0):,} stored and removable,"
        f" {k.get('pending-text', 0):,} awaiting text, {k.get('unread', 0):,} unread,"
        f" {k.get('not-held', 0):,} content not held, {k.get('pending-image', 0):,} awaiting"
        f" vision or transcription, {k.get('unregistered', 0):,} unregistered;"
        f" sweep {c.get('mode')})"
    )
    if c.get("policy_problem"):
        extra += f"; {c['policy_problem']}"
    if c.get("stalled"):
        extra += (
            f"; {c['stalled']:,} stored files older than {file_sweep.STALL_HOURS}h:"
            " the sweep is not running"
        )
    if c.get("image_late"):
        extra += (
            f"; {c['image_late']:,} images waiting more than"
            f" {file_sweep.IMAGE_WAIT_HOURS}h for vision or transcription"
        )
    return extra


def check_images(db):
    total = db.execute("SELECT COUNT(*) FROM inline_images").fetchone()[0]
    classified = db.execute(
        "SELECT COUNT(*) FROM inline_images WHERE vision_description IS NOT NULL"
    ).fetchone()[0]
    pct = (classified * 100 / total) if total > 0 else 0
    # Work still WAITING, using the same predicate run_backfill(unprocessed_only=True)
    # ---
    # NOTE ON `pct`: it is kept for the report's prose but nothing is DECIDED on
    # it any more. Its denominator is every inline image ever seen, including the
    # signature and noise rows that stage 1 short-circuits before vision is ever
    # invoked and which therefore can never gain a description. So it has a
    # ceiling below 100 that reads as a permanent shortfall, and it can only
    # drift downward as more signatures arrive. Judged as a gauge it is exactly
    # the "WARN for work that can never drain" mistake already fixed above for
    # `pending`. The counts below say the same thing without the false ceiling.
    # selects on. Coverage % alone hid a growing backlog: it stayed flat at 88% while
    # the queue sat 200 deep, because the denominator grows with the numerator.
    # The LEFT JOIN matches run_backfill, which now takes an image whose email row is
    # gone (with a blank sender). It used to JOIN, and this count then had to leave such
    # images out, because nothing could drain them.
    # The same query also ages the queue, so the count and the age can never be
    # read off two predicates that drift apart. Depth alone has no time dimension:
    # sync swallows any Step 8 exception, so a step that raises on every run writes
    # no occurrences, `stuck` stays 0, and `pending` took 8-10 days to cross
    # IMAGE_QUEUE_WARN.
    from src.extract.image_pipeline import IMAGE_OWED_SQL
    from src.store.file_sweep import VISION_ATTEMPTS_LIMIT

    pending, oldest_pending = db.execute(
        "SELECT COUNT(*), MIN(e.date_received) FROM attachments a "
        "LEFT JOIN emails e ON a.email_id = e.id "
        "WHERE a.mime_type LIKE 'image/%' AND a.file_path IS NOT NULL "
        "AND a.file_path NOT LIKE 'text:%' "
        f"AND {IMAGE_OWED_SQL}"
    ).fetchone()
    pending_age = _age(oldest_pending)
    pending_stale = (
        pending_age is not None
        and pending_age > STALE_THRESHOLDS["images_vision"] + IMAGE_PENDING_GRACE
    )
    # Vision-stage liveness. Neither signal above has a time dimension: coverage %
    # freezes numerator and denominator together, and `pending` only sees images
    # that never reached inline_images at all. So a vision stage that stopped
    # producing looked identical to one with nothing to do — prod ran 20 days at
    # "88% classified, 3 queued / OK" with MAX(visioned_at) stuck on 2026-07-27.
    # Ageing each image against its OWN arrival (not wall-clock) keeps a genuinely
    # quiet stretch silent while a stalled one is loud.
    placeholders = ", ".join("?" * len(VISION_SKIPPED_CLASSES))
    # An image given up on after VISION_ATTEMPTS_LIMIT failed descriptions is done, not
    # stuck and not owed: counting it would keep the row at WARN for work nothing will do.
    given_up = db.execute(
        "SELECT COUNT(*) FROM inline_images WHERE vision_description IS NULL "
        f"AND (classification IS NULL OR classification NOT IN ({placeholders})) "
        "AND vision_attempts >= ?",
        (*VISION_SKIPPED_CLASSES, VISION_ATTEMPTS_LIMIT),
    ).fetchone()[0]
    stuck = db.execute(
        "SELECT COUNT(*) FROM inline_images WHERE vision_description IS NULL "
        f"AND (classification IS NULL OR classification NOT IN ({placeholders})) "
        "AND vision_attempts < ? "
        "AND datetime(classified_at) < datetime('now', ?)",
        (
            *VISION_SKIPPED_CLASSES,
            VISION_ATTEMPTS_LIMIT,
            f"-{STALE_THRESHOLDS['images_vision'].days} days",
        ),
    ).fetchone()[0]
    # The population vision is actually asked to describe, and the remainder that
    # is deliberately excluded from it. Reporting these two as counts is what
    # replaces `pct`: "937 skipped by design" is a statement about policy that
    # stays true as it grows, where "87% classified" was a shortfall that could
    # only get worse while nothing at all was wrong.
    skipped = db.execute(
        f"SELECT COUNT(*) FROM inline_images WHERE classification IN ({placeholders})",
        VISION_SKIPPED_CLASSES,
    ).fetchone()[0]
    eligible = total - skipped
    described_eligible = db.execute(
        "SELECT COUNT(*) FROM inline_images WHERE vision_description IS NOT NULL "
        f"AND (classification IS NULL OR classification NOT IN ({placeholders}))",
        VISION_SKIPPED_CLASSES,
    ).fetchone()[0]
    # What is genuinely owed: eligible, undescribed, and not yet old enough to be
    # counted as `stuck`. This is the number that must reach zero, and unlike
    # `pct` it can.
    owed = eligible - described_eligible - given_up
    latest_vision = db.execute("SELECT MAX(visioned_at) FROM inline_images").fetchone()[0]
    return {
        "name": "Inline Images",
        "total": total,
        "classified": classified,
        "pct": pct,
        "eligible": eligible,
        "described_eligible": described_eligible,
        "skipped": skipped,
        "owed": owed,
        "given_up": given_up,
        "pending": pending,
        "pending_age": pending_age,
        "pending_stale": pending_stale,
        "stuck": stuck,
        "latest_vision": latest_vision,
        # Keyed "age" because that is what build_report reads. Under its old name
        # the report printed "?" here, so the one source with a known outage was
        # also the one whose age was invisible.
        "age": _age(latest_vision),
        # Only the gauges with a real drain semantics and a time dimension.
        # `pct` is deliberately absent: see the note above.
        "status": "WARN" if pending > IMAGE_QUEUE_WARN or stuck or pending_stale else "OK",
    }


def check_calendar(db):
    total = db.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0]
    # MAX(end_at) is an event END date, routinely months in the future, so it
    # stays high off events already stored no matter how long the sync has been
    # dead — this row returned a literal "OK" and could not go red. ingested_at
    # is stamped by the loader, so it is the only column here that ages when
    # ingestion stops.
    latest = db.execute("SELECT MAX(ingested_at) FROM calendar_events").fetchone()[0]
    age = _age(latest)
    # Since calendar-sync skips unchanged events, a quiet calendar writes no row
    # and ingested_at ages while the sync is healthy. It stamps sync_metadata
    # after every complete listing; the fresher of the two is the signal.
    try:
        listed = db.execute(
            "SELECT value FROM sync_metadata WHERE key = 'calendar_last_listed'"
        ).fetchone()
    except sqlite3.OperationalError:
        listed = None
    listed_age = _age(listed[0]) if listed and listed[0] else None
    if listed_age is not None and (age is None or listed_age < age):
        latest, age = listed[0], listed_age
    stale = age is not None and age > STALE_THRESHOLDS["calendar"]
    # A fresh heartbeat proves the sync ran, not that it stored the week ahead:
    # listing the ten earliest events of each month, it never did, and this row
    # stayed green. The owner has meetings every working week, so none in the
    # next seven days means the lookahead is broken. start_at is UTC with a 'T',
    # so 'now' is rendered the same way. A table without these columns cannot
    # answer, and the age verdict stands alone.
    try:
        upcoming = db.execute(
            "SELECT COUNT(*) FROM calendar_events WHERE is_cancelled = 0 "
            "AND start_at >= strftime('%Y-%m-%dT%H:%M:%S', 'now') "
            "AND start_at < strftime('%Y-%m-%dT%H:%M:%S', 'now', '+7 days')"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        upcoming = None
    result = {
        "name": "Calendar",
        "total": total,
        "latest": latest,
        "age": age,
        "stale": stale,
        "upcoming_7d": upcoming,
        # No parseable ingested_at at all means the column is empty or the table
        # is — either way nothing here can be trusted as fresh.
        "status": "STALE" if stale else ("WARN" if age is None else "OK"),
    }
    if upcoming == 0:
        result["note"] = "no meeting in the next 7 days"
        if result["status"] == "OK":
            result["status"] = "WARN"
    return result


def check_conversations(db):
    total = db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
    turns = db.execute("SELECT COUNT(*) FROM conversation_turns").fetchone()[0]
    # The newest turn the store holds, not the newest session start: the owner works in
    # sessions continued across compactions, which regrow in place (2026-12-28: "2d 1h
    # STALE" over two days of loaded work). A broken export freezes ended_at too.
    latest = db.execute("SELECT MAX(COALESCE(ended_at, started_at)) FROM conversations").fetchone()[
        0
    ]

    age = _age(latest)

    stale = age and age > STALE_THRESHOLDS["conversations"]
    return {
        "name": "Conversations",
        "total": total,
        "turns": turns,
        "latest": latest,
        "age": age,
        "stale": stale,
        "status": "STALE" if stale else "OK",
    }


def _embedding_coverage(db, ids, chunks: bool = False) -> dict[str, tuple[int, int]]:
    """(indexed, eligible) per source, with "eligible" as each embedder selects it; with
    `chunks` (an index in a space that holds them), the chunks attachment_chunks records too.

    A fresh file with a plausible total can still be missing a whole source: on
    2026-09-23 the index held 133 of 5,469 extracted Teams threads while this
    check, which looked at the mtime and the total only, said OK.
    """
    from src.store.embeddings import (
        CONVERSATION_ID_OFFSET,
        TEAMS_THREAD_ID_OFFSET,
        WHATSAPP_THREAD_ID_OFFSET,
        chunk_vector_id,
    )

    indexed = {int(i) for i in ids}
    sources = {
        "emails": (
            "SELECT id FROM emails WHERE summary IS NOT NULL AND summary != ''",
            lambda i: i,
        ),
        "attachments": (SUMMARISED_ATTACHMENT_IDS_SQL, lambda i: -i),
        "conversations": (
            "SELECT id FROM conversations WHERE summary IS NOT NULL AND summary != ''",
            lambda i: CONVERSATION_ID_OFFSET - i,
        ),
        "teams": (
            "SELECT id FROM teams_threads WHERE extraction_status = 'extracted' "
            "AND COALESCE(summary, '') != ''",
            lambda i: TEAMS_THREAD_ID_OFFSET - i,
        ),
        "whatsapp": (
            "SELECT id FROM whatsapp_threads WHERE extraction_status = 'extracted' "
            "AND COALESCE(summary, '') != ''",
            lambda i: WHATSAPP_THREAD_ID_OFFSET - i,
        ),
    }
    coverage = {}
    for name, (sql, to_vector_id) in sources.items():
        try:
            rows = db.execute(sql).fetchall()
        except sqlite3.Error:
            continue  # a source this schema does not have
        eligible = [to_vector_id(int(r[0])) for r in rows]
        coverage[name] = (sum(1 for v in eligible if v in indexed), len(eligible))
    if chunks:
        # The passages attachment_chunks records, each owed a vector (schema v39).
        try:
            rows = db.execute("SELECT content_id, chunk_no FROM attachment_chunks").fetchall()
        except sqlite3.Error:
            rows = []
        from src.store import vector_store

        if rows and vector_store.enabled(db):
            # A store whose vectors are in its table cuts one copy of each file (issue 171).
            from src.store.chunks import copy_attachments

            owner = dict(db.execute("SELECT content_id, attachment_id FROM attachment_chunks"))
            copies = copy_attachments(db, set(owner.values()))
            rows = [r for r in rows if owner.get(r[0]) not in copies]
        wanted = [chunk_vector_id(r[0], r[1]) for r in rows]
        coverage["chunks"] = (sum(1 for v in wanted if v in indexed), len(wanted))
    return coverage


VECTOR_KINDS = ("email", "attachment", "chunk", "email_chunk", "conversation", "teams", "whatsapp")


def _vectors_by_kind(ids) -> dict[str, int]:
    """How many vectors of each kind the index holds, read off their id ranges."""
    import numpy as np

    from src.store.embeddings import (
        CHUNK_ID_OFFSET,
        CONVERSATION_ID_OFFSET,
        EMAIL_CHUNK_ID_OFFSET,
        TEAMS_THREAD_ID_OFFSET,
        WHATSAPP_THREAD_ID_OFFSET,
    )

    ids = np.asarray(ids, dtype=np.int64)
    masks = {
        "email": ids > 0,
        "attachment": (ids < 0) & (ids > CONVERSATION_ID_OFFSET),
        "chunk": (ids <= CHUNK_ID_OFFSET) & (ids > EMAIL_CHUNK_ID_OFFSET),
        "email_chunk": ids <= EMAIL_CHUNK_ID_OFFSET,
        "conversation": (ids <= CONVERSATION_ID_OFFSET) & (ids > TEAMS_THREAD_ID_OFFSET),
        "teams": (ids <= TEAMS_THREAD_ID_OFFSET) & (ids > WHATSAPP_THREAD_ID_OFFSET),
        "whatsapp": (ids <= WHATSAPP_THREAD_ID_OFFSET) & (ids > CHUNK_ID_OFFSET),
    }
    return {kind: int(masks[kind].sum()) for kind in VECTOR_KINDS}


def _index_space(npz: Path) -> dict | None:
    """The space the index records, the legacy one at its width for one that records none, or
    None when neither can be read."""
    import zipfile

    from src.store.embeddings import file_space

    try:
        return file_space(npz)
    except (KeyError, OSError, ValueError, zipfile.BadZipFile):
        return None


# A side build of the vector rebuild older than this has stalled: its batch jobs have a
# 24-hour target, and the writers add no vector while it runs.
REBUILD_STALE_AFTER = timedelta(days=2)


def _rebuild_state(npz: Path) -> dict | None:
    """The vector rebuild's side build beside the index (src/store/vector_rebuild.py), or None."""
    path = npz.with_name("embeddings.rebuild") / "state.json"
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return {
        "started_at": state.get("started_at"),
        "parts": len(state.get("parts") or []),
        "jobs_pending": len(state.get("jobs") or []),
        "space": state.get("space"),
    }


# A source is a gap below this share of its eligible rows, once it has enough
# rows for the share to mean something.
EMBEDDING_COVERAGE_MIN = 0.98
EMBEDDING_COVERAGE_MIN_ROWS = 50


def check_embeddings(db, npz_path: Path | None = None, now: datetime | None = None):
    total_emails = db.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
    import numpy as np

    npz = npz_path or DB_PATH.parent / "embeddings.npz"
    from src.store import vector_store

    table = npz_path is None and vector_store.enabled(db)
    if table:
        ids = np.array([r[0] for r in db.execute("SELECT id FROM vectors")], dtype=np.int64)
        newest = db.execute("SELECT MAX(written_at) FROM vectors").fetchone()[0]
        current = now or datetime.now()
        written = datetime.fromtimestamp(newest, current.tzinfo) if newest is not None else None
        age = current - written if written is not None else None
        space = vector_store.stored_space(db)
    elif not npz.exists():
        return {
            "name": "Embeddings",
            "embedded": 0,
            "total_emails": total_emails,
            "age": None,
            "status": "WARN",
        }
    else:
        try:
            # Without pickle: the index holds plain number arrays, and a pickled one
            # could run whatever code it carries the moment this check opened it.
            d = np.load(str(npz), allow_pickle=False)
            ids = d["ids"] if "ids" in d else np.array([], dtype=np.int64)
        except (OSError, ValueError) as e:
            return {
                "name": "Embeddings",
                "embedded": 0,
                "total_emails": total_emails,
                "age": None,
                "status": "WARN",
                "note": f"index unreadable: {e}",
            }
        # Presence and vector count both freeze the instant the stage dies, so the
        # two signals this check used could not tell a live index from one written
        # months ago. The file's mtime is the only thing here that keeps moving; in
        # the vectors table (issue 171), the newest row's written_at.
        age = (now or datetime.now()) - datetime.fromtimestamp(npz.stat().st_mtime)
        space = _index_space(npz)
    n = len(ids)
    stale = age is None or age > STALE_THRESHOLDS["embeddings"]
    from src.store.embeddings import chunks_wanted

    coverage = _embedding_coverage(db, ids, chunks=bool(space and chunks_wanted(space)))
    gaps = {
        name: (have, want)
        for name, (have, want) in coverage.items()
        if want >= EMBEDDING_COVERAGE_MIN_ROWS and have < EMBEDDING_COVERAGE_MIN * want
    }
    rebuild = _rebuild_state(npz)
    stalled = False
    if rebuild and rebuild["started_at"]:
        try:
            began = datetime.fromisoformat(rebuild["started_at"])
            stalled = datetime.now(began.tzinfo) - began > REBUILD_STALE_AFTER
        except ValueError:
            stalled = False
    result = {
        "name": "Embeddings",
        "embedded": n,
        "total_emails": total_emails,
        "age": age,
        "stale": stale,
        "space": space,
        "by_kind": _vectors_by_kind(ids),
        "coverage": coverage,
        "gaps": gaps,
        "rebuild": rebuild,
        "store": "table" if table else "npz",
        "status": "STALE" if stale else ("WARN" if gaps or stalled else "OK"),
    }
    if stalled and rebuild:
        result["note"] = (
            f"vector rebuild started {rebuild['started_at']} and not swapped in: "
            "brain maint vectors-rebuild --status"
        )
    return result


GOLDEN_QUERY_LIMIT = 5


def golden_phrase() -> str:
    """What the golden query searches for: BRAIN_HEALTH_QUERY, else the owner's role, else
    their name, else a word any working mailbox holds."""
    from src.config import USER_NAME, USER_ROLE

    return (
        os.environ.get("BRAIN_HEALTH_QUERY", "").strip()
        or USER_ROLE.strip()
        or USER_NAME.strip()
        or "meeting"
    )


# How long the golden query waits before it looks at a semantic failure a second time.
GOLDEN_RECHECK_SECONDS = 20
# Semantic statuses that are no outage: a store with no index yet, and a phrase whose
# search returned nothing, are WARNs of their own and are not looked at twice.
_NOT_AN_OUTAGE = ("ok", "no index", "empty", None)


def _semantic_probe(conn, phrase: str, semantic, candidates) -> dict:
    """Both semantic paths once: search_emails' (`semantic`, query_semantic) and recall's
    provider (`candidates`, semantic_email_candidates). Each one's status is 'ok',
    'keyword_seeded: <type>', 'unavailable: <type>', 'no index' or 'empty'; error types
    only, since an embedding error's message can quote the query or a credential."""
    out: dict = {"rows": 0, "search": None, "recall": None}
    try:
        sem = semantic(conn, phrase, limit=GOLDEN_QUERY_LIMIT)
    except FileNotFoundError:
        out["search"] = "no index"
    except Exception as e:
        cause = e.__cause__ or e
        out["search"] = f"unavailable: {type(cause).__name__}"
    else:
        seeded = next((r["semantic"] for r in sem if r.get("semantic")), None)
        out["search"] = seeded or ("ok" if sem else "empty")
        out["rows"] = len(sem)
    if candidates is not None:
        try:
            found = candidates(conn, phrase, GOLDEN_QUERY_LIMIT)
        except FileNotFoundError:
            out["recall"] = "no index"
        except Exception as e:
            out["recall"] = f"unavailable: {type(e).__name__}"
        else:
            out["recall"] = getattr(found, "semantic", "ok")
    return out


def _outages(probe: dict) -> list[str]:
    """The probe's failing paths, as 'search keyword_seeded: X' / 'recall unavailable: X'."""
    return [
        f"{path} {probe[path]}"
        for path in ("search", "recall")
        if probe[path] not in _NOT_AN_OUTAGE
    ]


def check_golden_query(
    conn=None, phrase=None, keyword=None, semantic=None, candidates=None, *, sleep=time.sleep
):
    """One keyword and one semantic search for a fixed phrase, through the functions the
    MCP tools call. Every other row reads the store; this is the one that asks it a question.

    Semantic search that cannot embed the query ranks around its keyword matches instead,
    and says so only in a field of each row. It ran that way for two days in October with
    nothing noticing, and it still does in every session started without the embedding
    key. So any semantic status but ok, on search_emails' path or on recall's provider
    (`candidates`, the path the 6-7 Oct outage showed on), is reported. Looked at again
    GOLDEN_RECHECK_SECONDS later: a failure that clears is a WARN, one that persists for
    the run is STALE and fails the freshness ping. A phrase that finds nothing is a WARN
    (BRAIN_HEALTH_QUERY names a better one), and a keyword search that breaks FAILs.
    """
    from src.config import embed_backend
    from src.store.embeddings import query_semantic, semantic_email_candidates
    from src.store.query import query_by_keyword

    phrase = phrase or golden_phrase()
    keyword = keyword or query_by_keyword
    semantic = semantic or query_semantic
    candidates = candidates or semantic_email_candidates
    own = conn is None
    if own:
        from src.store.schema import get_connection

        conn = get_connection(str(DB_PATH))
    row: dict = {
        "name": "Golden query",
        "total": "-",
        "age": None,
        "embed_backend": embed_backend(),
    }
    verdicts: list[tuple[str, str]] = []
    kw: list = []
    probe: dict = {"rows": 0, "search": None, "recall": None}
    try:
        if conn.execute("SELECT 1 FROM emails LIMIT 1").fetchone() is None:
            return {**row, "status": "N/A", "note": "the store holds no mail yet"}
        try:
            kw = keyword(conn, phrase, limit=GOLDEN_QUERY_LIMIT)
        except Exception as e:
            verdicts.append(("FAIL", f"keyword search raised {type(e).__name__}: {str(e)[:160]}"))
        else:
            if not kw:
                verdicts.append(
                    (
                        "WARN",
                        "keyword search found nothing for the golden phrase;"
                        " set BRAIN_HEALTH_QUERY to a phrase the store holds",
                    )
                )
        probe = _semantic_probe(conn, phrase, semantic, candidates)
        first = _outages(probe)
        if first:
            sleep(GOLDEN_RECHECK_SECONDS)
            probe = _semantic_probe(conn, phrase, semantic, candidates)
            still = _outages(probe)
            if still:
                verdicts.append(
                    (
                        "STALE",
                        f"semantic search not ok ({', '.join(first)}), and still not after"
                        f" {GOLDEN_RECHECK_SECONDS} s ({', '.join(still)})",
                    )
                )
            else:
                verdicts.append(
                    (
                        "WARN",
                        f"semantic search not ok ({', '.join(first)}), then ok"
                        f" {GOLDEN_RECHECK_SECONDS} s later",
                    )
                )
        if "no index" in (probe["search"], probe["recall"]):
            verdicts.append(("WARN", "no embedding index, so no semantic search"))
        if probe["search"] == "empty":
            verdicts.append(("WARN", "semantic search returned nothing"))
    finally:
        if own:
            conn.close()
    rank = {"OK": 0, "WARN": 1, "STALE": 2, "FAIL": 3}
    status = max((v for v, _note in verdicts), key=rank.__getitem__, default="OK")
    return {
        **row,
        "keyword_rows": len(kw),
        "semantic_rows": probe["rows"],
        "semantic": probe["search"],
        "recall_semantic": probe["recall"],
        "note": "; ".join(note for _v, note in verdicts) or None,
        "status": status,
    }


def check_sharepoint(db):
    try:
        rows = db.execute(
            "SELECT last_status, COUNT(*) FROM sharepoint_links GROUP BY last_status"
        ).fetchall()
        status_map = {r[0]: r[1] for r in rows}
        # Derive the tally from the rows present rather than a hand-listed subset.
        # FetchStatus has five members (src/export/sharepoint_fetcher.py) but this
        # summed only ok+exception+stale, so 'http-error' — where every HTTP
        # failure lands — was missing from the denominator: prod printed "973/996"
        # against 1,016 real rows and called 20 unfetched links "0 exceptions".
        # Fail-closed on anything that is not 'ok', so a status added upstream
        # later shows up as a problem instead of silently disappearing again.
        total = sum(status_map.values())
        ok = status_map.get("ok", 0)
        # A link with nothing to read (a home page, a OneDrive view, a folder) is settled, as
        # the fetcher records it (_DONE in src/export/sharepoint_fetcher.py): most mail links
        # are one, and counted here they would pin the row at WARN with nothing left to do.
        not_content = status_map.get("not-content", 0)
        failed = total - ok - not_content
        # A ratio cannot move once the fetcher stops: no row changes status, so
        # the share of non-'ok' rows is pinned and this reads OK forever. Age the
        # ELIGIBLE work instead. Links past MAX_SHAREPOINT_ATTEMPTS are resting
        # inside their cool-off by design — prod's 43 sit at 6-9 attempts — and
        # must stay silent, but a link still inside its retry budget that nobody
        # has touched for days means the fetcher is not running at all.
        # 'unsupported-host' is excluded for the same reason retry_candidates
        # excludes it: a link on an external tenant is never fetched again, so it
        # cannot be evidence that the fetcher stopped running. Without this the
        # two definitions of "eligible" disagreed, and on 2026-09-05 four such
        # links with attempts=1 sat below the cap, aged past the threshold and
        # pinned this row to STALE permanently. A red no action can clear gets
        # ignored exactly as fast as a green no failure can trip.
        # Our own tenant is the exception, again as in retry_candidates: it is
        # never unsupported, so a link parked there under that status is retry
        # work, and retry work nobody touches is exactly what this measures.
        from src.export.sharepoint_fetcher import managed_sharepoint_hosts

        own = [f"https://{h}/%" for h in sorted(managed_sharepoint_hosts(SHAREPOINT_HOST))]
        own += ["", ""]
        overdue = db.execute(
            "SELECT COUNT(*) FROM sharepoint_links "
            "WHERE fetched_at IS NULL AND COALESCE(attempts, 0) < ? "
            "AND (COALESCE(last_status, '') != 'unsupported-host' "
            "     OR url LIKE ? OR url LIKE ?) "
            "AND (last_attempt_at IS NULL "
            "     OR datetime(last_attempt_at) < datetime('now', ?))",
            (
                SHAREPOINT_MAX_ATTEMPTS,
                own[0],
                own[1],
                f"-{STALE_THRESHOLDS['sharepoint'].days} days",
            ),
        ).fetchone()[0]
        # The complement of `overdue`, and the reason that check can be quiet and
        # still be hiding something. A never-fetched link past the attempt cap is
        # excluded from retry_candidates permanently: nothing will ever touch it
        # again, so it ages out of `overdue` and the row goes back to OK with the
        # link still missing. That is not a link "resting inside its cool-off", it
        # is one the pipeline has given up on, and it should be counted as such
        # rather than inferred from its absence.
        #
        # Worth stating plainly because the population is not what the cap implies
        # it is: the 23 parked here were not deleted documents at all, they were
        # URLs the extractor had mangled (unescaped &amp;, a swallowed &quot;, a
        # truncating apostrophe), and the give-up gate is what stopped anyone
        # noticing for weeks. A count that only ever grows is the cheapest guard
        # against the next variant of that.
        given_up = db.execute(
            "SELECT COUNT(*) FROM sharepoint_links "
            "WHERE fetched_at IS NULL AND COALESCE(attempts, 0) >= ?",
            (SHAREPOINT_MAX_ATTEMPTS,),
        ).fetchone()[0]
        latest_attempt = db.execute("SELECT MAX(last_attempt_at) FROM sharepoint_links").fetchone()[
            0
        ]
        if overdue:
            status = "STALE"
        elif failed > (total - not_content) * 0.3:
            status = "WARN"
        else:
            status = "OK"
        return {
            "name": "SharePoint",
            "ok": ok,
            "failed": failed,
            "not_content": not_content,
            "by_status": {s: n for s, n in status_map.items() if s not in ("ok", "not-content")},
            "total": total,
            "overdue": overdue,
            "given_up": given_up,
            "age": _age(latest_attempt),
            "stale": bool(overdue),
            "status": status,
        }
    except sqlite3.OperationalError:
        return {"name": "SharePoint", "status": "N/A"}


def check_sharepoint_token(path: Path = SHAREPOINT_SESSION, now: datetime | None = None):
    """Surface an expiring SharePoint session.

    Read the number here as a WATERMARK, not a countdown. This tenant is
    MCAS-gated and issues no SharePoint bearer at all, so `tokenExpiresAt` is the
    live expiry of the FedAuth cookie captured out of sharepoint-cli's persistent
    browser profile. SharePoint Online mints that cookie with a five-day TTL and
    re-issues it on activity, and the laptop-side token-sync job runs
    `sharepoint-cli auth-renew` every 15 minutes, so a HEALTHY session sits
    permanently near five days and never visibly counts down. Sampled once, a
    perfectly rolling session and a frozen one look identical.

    What that means for reading this row: the alarming state is not a small
    number, it is a number that has started to FALL. Each full day of decline is
    a day in which no renewal succeeded, and only the laptop can renew (it holds
    the browser profile; the VPS just receives the file by scp).

    The docstring here previously said the opposite, that the token "does not
    renew headlessly" and needed an interactive login. That was true of the old
    outlook-cli-derived bearer and was carried forward verbatim through the
    2026-08-08 migration to sharepoint-cli, which only updated the command name
    inside the sentence. Renewal has been unattended and cookie-based since.
    """
    now = now or datetime.now(UTC)
    if not path.exists():
        return {"name": "SP Session", "status": "N/A"}
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as e:
        return {"name": "SP Session", "status": "WARN", "error": str(e)}

    exp = data.get("tokenExpiresAt")
    try:
        dt = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return {"name": "SP Session", "status": "WARN", "error": f"bad tokenExpiresAt: {exp!r}"}

    captured = data.get("capturedAt")
    try:
        age = now - datetime.fromisoformat(str(captured).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        age = None

    remaining = dt - now
    # Two independent assertions, because time-to-expiry ALONE is nearly blind
    # here. The renewal job re-mints a five-day cookie every 15 minutes, so
    # `remaining` reads ~5d whether the session is rolling healthily or was
    # captured minutes before the renewer died. It only starts falling a full day
    # after renewal stops, and the old 24h warning then left about one day of
    # notice out of the five that had already been squandered.
    #
    # Capture age is the direct signal and it is the one with a short fuse: at a
    # 15-minute cadence, a whole day of silence cannot be a blip. It is a WARN
    # rather than a FAIL because only the laptop can renew (it holds the browser
    # profile; the VPS just receives the file), so an overnight shutdown is an
    # ordinary reason to see a few hours here, and a genuinely dead renewer will
    # keep escalating on its own as `remaining` follows it down.
    stale_capture = age is not None and age > timedelta(hours=24)
    if remaining.total_seconds() <= 0:
        status = "FAIL"
    elif remaining < timedelta(hours=48) or stale_capture:
        status = "WARN"
    else:
        status = "OK"
    return {
        "name": "SP Session",
        "status": status,
        "expires_at": exp,
        "remaining": remaining,
        "age": age,
        "stale_capture": stale_capture,
    }


def check_documents(db, stamp: Path | None = None, fail_marker: Path | None = None, now=None):
    """Documents held, judged by the Mac's document push (push-documents-to-vps.sh, since
    2026-11-11): its stamp says when it last reached the producer, and a failure marker
    newer than that outranks it. The newest document's date is no gate: a quiet week
    files nothing, and the push still runs every 6 hours. No stamp is WARN, never OK:
    a push that was never installed cannot be told from one that died before its first run.
    """
    stamp = DOCUMENT_PUSH_STAMP if stamp is None else Path(stamp)
    fail_marker = DOCUMENT_PUSH_FAIL if fail_marker is None else Path(fail_marker)
    now = now or datetime.now(UTC)
    total = db.execute("SELECT COUNT(*) FROM emails WHERE message_id < 0").fetchone()[0]
    latest = db.execute("SELECT MAX(date_received) FROM emails WHERE message_id < 0").fetchone()[0]
    try:
        pushed_at = _utc(Path(stamp).read_text(errors="replace").strip())
    except OSError:
        pushed_at = None
    push_age = None if pushed_at is None else max(timedelta(0), now - pushed_at)
    failing, reason = _read_push_failure(fail_marker, pushed_at)
    if failing:
        status, note = "STALE", (f"push FAILING: {reason}" if reason else "push FAILING")
    elif push_age is None:
        status, note = "WARN", "document push never recorded here"
    elif push_age > STALE_THRESHOLDS["document_push"]:
        status, note = "STALE", "no document push for over a week"
    elif push_age > STALE_THRESHOLDS["document_push_warn"]:
        status, note = "WARN", "no document push for over 2 days: the Mac may be asleep or away"
    else:
        status, note = "OK", None
    return {
        "name": "Documents",
        "total": total,
        "latest": latest,
        "age": _age(latest),
        "note": note,
        "stale": status == "STALE",
        "push_failing": failing,
        "status": status,
    }


def check_meetings(db, stamp: Path | None = None, fail_marker: Path | None = None, now=None):
    """Teams meeting transcripts held, judged by the Mac's transcript push
    (push-meeting-transcripts-to-vps.sh, hourly, since 2026-11-13) as Documents is by its push: a
    week with no meeting transcribed stores nothing and is no fault, while a push that
    stopped, or a fetch that fails (an expired M365 CLI session writes the failure marker
    with its reason), is. The same thresholds as the document push: the Mac sleeps."""
    stamp = MEETING_TRANSCRIPT_PUSH_STAMP if stamp is None else Path(stamp)
    fail_marker = MEETING_TRANSCRIPT_PUSH_FAIL if fail_marker is None else Path(fail_marker)
    now = now or datetime.now(UTC)
    total, latest = db.execute(
        "SELECT COUNT(*), MAX(date_received) FROM emails WHERE sender_address = ?",
        (TRANSCRIPT_SENDER,),
    ).fetchone()
    try:
        pushed_at = _utc(Path(stamp).read_text(errors="replace").strip())
    except OSError:
        pushed_at = None
    push_age = None if pushed_at is None else max(timedelta(0), now - pushed_at)
    failing, reason = _read_push_failure(fail_marker, pushed_at)
    if failing:
        status, note = "STALE", (f"push FAILING: {reason}" if reason else "push FAILING")
    elif push_age is None:
        status, note = "WARN", "transcript push never recorded here"
    elif push_age > STALE_THRESHOLDS["document_push"]:
        status, note = "STALE", "no transcript push for over a week"
    elif push_age > STALE_THRESHOLDS["document_push_warn"]:
        status, note = "WARN", "no transcript push for over 2 days: the Mac may be asleep or away"
    else:
        status, note = "OK", None
    return {
        "name": "Meetings",
        "total": total,
        "latest": latest,
        "age": _age(latest),
        "note": note,
        "stale": status == "STALE",
        "push_failing": failing,
        "status": status,
    }


def _read_push_failure(marker: Path, last_success):
    """(failing, reason) from the push job's failure marker.

    A marker older than the last recorded success has been superseded by that
    success and is ignored. An unparseable marker still counts as failing: its
    existence is the evidence, and swallowing it would restore the blind spot
    this marker exists to close.
    """
    try:
        raw = Path(marker).read_text(errors="replace").strip()
    except OSError:
        return False, None
    if not raw:
        return False, None
    lines = raw.splitlines()
    reason = lines[1].strip() if len(lines) > 1 else None
    failed_at = _utc(lines[0].strip())
    if failed_at is None:
        return True, reason or "unreadable failure marker"
    if last_success is not None and failed_at <= last_success:
        return False, None
    return True, reason


def check_whatsapp(
    db,
    snapshot: Path | None = None,
    stamp: Path | None = None,
    fail_marker: Path | None = None,
    now=None,
):
    """Is the WhatsApp push from the bridge's Mac alive, and what does the store hold.

    Judged by the push's own stamp, as the document push was until it was retired,
    falling back to the delivered snapshot's mtime: message recency only
    says whether anyone wrote, which on a quiet week is nobody. A failure marker
    newer than the last success outranks both.
    """
    snapshot = WHATSAPP_SNAPSHOT_PATH if snapshot is None else Path(snapshot)
    stamp = WHATSAPP_SYNC_STAMP if stamp is None else Path(stamp)
    fail_marker = WHATSAPP_SYNC_FAIL if fail_marker is None else Path(fail_marker)
    now = now or datetime.now(UTC)

    try:
        total = db.execute("SELECT COUNT(*) FROM whatsapp_messages").fetchone()[0]
        latest = db.execute("SELECT MAX(sent_at) FROM whatsapp_messages").fetchone()[0]
        pending = db.execute(
            "SELECT COUNT(*) FROM whatsapp_threads WHERE extraction_status = 'pending'"
        ).fetchone()[0]
    except sqlite3.OperationalError:  # a store from before v26
        total, latest, pending = 0, None, 0

    try:
        pushed_at = _utc(Path(stamp).read_text(errors="replace").strip())
    except OSError:
        pushed_at = None
    if pushed_at is None:
        try:
            pushed_at = datetime.fromtimestamp(snapshot.stat().st_mtime, UTC)
        except OSError:
            pushed_at = None
    age = None if pushed_at is None else max(timedelta(0), now - pushed_at)

    failing, reason = _read_push_failure(fail_marker, pushed_at)
    if failing:
        status, note = "STALE", (f"push FAILING: {reason}" if reason else "push FAILING")
    elif age is None:
        status, note = "WARN", "never pushed here: no stamp and no snapshot"
    elif age > STALE_THRESHOLDS["whatsapp_push"]:
        status, note = "STALE", "no push for over a week"
    elif age > STALE_THRESHOLDS["whatsapp_push_warn"]:
        status, note = "WARN", "no push for over a day: the bridge's Mac may be asleep or away"
    else:
        status, note = "OK", None
    return {
        "name": "WhatsApp",
        "total": total,
        "latest": latest,
        "age": age,
        "pending": pending,
        "note": note,
        "stale": status == "STALE",
        "push_failing": failing,
        "status": status,
    }


def check_news(db, news_db=None, now=None):
    """Upstream news database vs. what actually reached the brain.

    The source-side question, for the news pipeline: it can keep publishing while
    ingestion silently stops, and every downstream check still passes. STALE means
    the source moved on and we did not. Never raises
    — an absent upstream or a brain not backfilled yet is informational (N/A,
    like SharePoint without a session file), since those are steady states that
    would otherwise make every nightly report unhealthy. Only a corrupt/
    unreadable upstream file is a WARN.
    """
    path = Path(news_db) if news_db else NEWS_DB
    now = now or datetime.now(UTC)

    ingested, latest = db.execute(
        "SELECT COUNT(*), MAX(date_received) FROM emails WHERE mailbox_name = 'News'"
    ).fetchone()
    ingested_at = _utc(latest)
    result = {
        "name": "News",
        "total": ingested,
        "latest": latest,
        "age": None if ingested_at is None else now - ingested_at,
        "upstream_latest": None,
        "lag": None,
        "stale": False,
        "status": "N/A",
    }

    if not path.exists():
        result["note"] = "news db not found"
        return result

    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            # Clamp to `now`: some digest-pipeline rows carry published_at months
            # in the future, and a naive MAX() would report permanent staleness.
            article = con.execute(
                "SELECT MAX(published_at) FROM articles WHERE published_at <= ?",
                (now.isoformat(),),
            ).fetchone()[0]
            digest = con.execute("SELECT MAX(created_at) FROM digests").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as e:
        result["note"] = f"news db unreadable: {e}"
        result["status"] = "WARN"
        return result

    upstream = max((t for t in (article, digest) if _utc(t) is not None), key=_utc, default=None)
    result["upstream_latest"] = upstream

    if ingested == 0:
        result["note"] = "no News rows ingested yet"
        return result
    if upstream is None or ingested_at is None:
        result["note"] = "no upstream material"
        return result

    result["lag"] = _utc(upstream) - ingested_at
    result["stale"] = result["lag"] > STALE_THRESHOLDS["news"]
    missing = _news_digest_not_arrived(db, path, now)
    if missing is not None:
        result["unarrived"] = missing
        result["stale"] = True
    result["status"] = "STALE" if result["stale"] else "OK"
    return result


# How long a digest news-reader has written may take to reach the store. sb-news-sync stages
# at :50 on even hours with up to two minutes of jitter and, since 2026-10-21, loads in the
# same run: at most ten minutes waiting for a load already running, then a few to load. So
# a digest is in the store at most about 2 h 17 min after it is written. The 12-hour lag
# above never fired: it compares the newest upstream item of ANY relevance with the newest
# ingested one, and before the 08:50 staging that gap is eight to ten healthy hours after
# the quiet night, so its threshold had to sit above that. A digest, written every one to
# two hours through the day, either arrived within its cycle or did not.
NEWS_ARRIVAL_GRACE = timedelta(hours=2, minutes=30)


def _news_digest_not_arrived(db, news_db: Path, now: datetime) -> str | None:
    """When the newest digest that should be in the store by now is not, when it was written.

    Only the digests `news-sync` stages (src/export/news_export.py): a pipeline it reads,
    a synthesis with text. None also when the upstream holds none, or has no such columns.
    """
    from src.export.news_export import PIPELINES

    cutoff = now - NEWS_ARRIVAL_GRACE
    placeholders = ",".join("?" * len(PIPELINES))
    try:
        con = sqlite3.connect(f"file:{news_db}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute(
                "SELECT id, pipeline, created_at FROM digests"
                f" WHERE pipeline IN ({placeholders})"
                " AND length(trim(COALESCE(synthesis_text, ''), ' ' || char(9, 10, 13))) > 0"
                " ORDER BY created_at DESC LIMIT 50",
                list(PIPELINES),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    for digest_id, pipeline, created_at in rows:
        written = _utc(created_at)
        if written is None or written > cutoff:
            continue
        held = db.execute(
            "SELECT 1 FROM emails WHERE message_id = ?",
            (f"news:synthesis:{pipeline}:{digest_id}",),
        ).fetchone()
        return None if held else str(created_at)
    return None


def _replica_is_fresh(db_path: Path | None = None, now: datetime | None = None) -> bool:
    """Whether this host recently RECEIVED brain.db from somewhere else.

    Positive evidence that ingestion happens elsewhere: a host whose corpus
    arrives by rsync is not the host producing it. The file is only replaced by a
    successful pull, so unlike the pull job's log (which is appended on every
    path, including "VPS unreachable" and "sync FAILED") its mtime cannot advance
    while the pull is broken.
    """
    path = DEFAULT_DB if db_path is None else Path(db_path)
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError:
        return False
    return (now or datetime.now(UTC)) - mtime <= MIGRATION_EVIDENCE_MAX_AGE


def _is_migrated(
    label: str,
    agents_dir: Path = LAUNCH_AGENTS_DIR,
    db_path: Path | None = None,
    now: datetime | None = None,
) -> bool:
    """Whether a launchd job was intentionally retired to the VPS.

    Two POSITIVE markers, never the mere absence of a plist:
      1. the rename `<label>.plist.disabled-migrated-to-vps`, and
      2. a freshly received brain.db replica.

    Marker 2 exists because marker 1 does not survive a LaunchAgents rebuild.
    Every plist on this Mac was re-laid on 2026-08-28 and the nine renamed
    markers went with it, after which all nine jobs read NOT_LOADED again,
    `jobs_elsewhere` went False, and twelve relic logs became twelve permanent
    false issues on every run.

    Marker 2 is timestamped on purpose, so the suppression EXPIRES rather than
    latching green: a Mac that has stopped receiving a corpus has no evidence
    anything is running anywhere, and goes loud again.
    """
    if label in LAUNCHD_LOCAL_JOBS:
        return False  # this host owns it; it can never have moved
    if (agents_dir / f"{label}.plist").exists():
        return False  # still installed here
    if (agents_dir / f"{label}.plist.disabled-migrated-to-vps").exists():
        return True
    # Only consult host state when we are being asked about the REAL host. A
    # caller that overrode agents_dir is asking about a hypothetical machine, and
    # letting this box's live replica leak into that answer would make the result
    # depend on the developer's laptop. It also silently reversed an existing
    # test, on macOS only, where CI (Linux, no such file) could never see it.
    if agents_dir is not LAUNCH_AGENTS_DIR:
        return False
    return _replica_is_fresh(db_path, now)


def _check_jobs_launchd():
    results = {}
    for label, desc in LAUNCHD_JOBS.items():
        try:
            out = subprocess.run(
                [launchctl_bin(), "list"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            for line in out.stdout.strip().split("\n"):
                parts = line.split("\t")
                if len(parts) == 3 and parts[2] == label:
                    pid = parts[0]
                    exit_code = parts[1]
                    running = pid != "-" and pid != "0"
                    ok = exit_code == "0"
                    results[label] = {
                        "desc": desc,
                        "pid": pid,
                        "exit_code": exit_code,
                        "running": running,
                        "status": "RUNNING"
                        if running
                        else ("OK" if ok else f"FAIL(exit={exit_code})"),
                    }
                    break
            else:
                results[label] = {
                    "desc": desc,
                    "status": "MIGRATED" if _is_migrated(label) else "NOT_LOADED",
                }
        except Exception as e:
            results[label] = {"desc": desc, "status": f"ERROR: {e}"}
    return results


def systemd_units() -> dict[str, str]:
    """{unit: description} for every unit check_jobs watches on a systemd host.

    Every sb-* service the user manager has, the long-running services when present,
    and every scheduled job of SYSTEMD_UNITS whether systemd still has it or not. The
    hand-kept list missed sb-whatsapp-sync and sb-mcp within weeks of their arrival,
    while its own comment said a unit absent from it was a job nobody watched. It
    stays as the floor, so a unit that disappears from systemd reads NOT_LOADED instead
    of dropping out of the report, and as the whole list where systemctl cannot
    answer. An empty description is filled from systemd's own by _check_jobs_systemd.
    """
    units = dict(SYSTEMD_UNITS)
    try:
        out = subprocess.run(
            [
                systemctl_bin(),
                "--user",
                "list-unit-files",
                "--type=service",
                "--no-legend",
                "--no-pager",
                "sb-*",
                *SYSTEMD_SERVICES,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return units
    for line in (out.stdout or "").splitlines():
        name = line.split()[0] if line.strip() else ""
        # A template (sb-x@.service) is not a unit that runs; its instances are not listed.
        if name.endswith(".service") and "@" not in name and name not in units:
            units[name] = SYSTEMD_SERVICES.get(name, "")
    return units


def _check_jobs_systemd(units: dict[str, str] | None = None):
    results: dict[str, dict] = {}
    for unit, desc in (SYSTEMD_UNITS if units is None else units).items():
        try:
            out = subprocess.run(
                [
                    systemctl_bin(),
                    "--user",
                    "show",
                    unit,
                    "--property=LoadState,ActiveState,SubState,Result,ExecMainStatus,Description",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            props = dict(
                line.split("=", 1) for line in out.stdout.strip().splitlines() if "=" in line
            )
            desc = desc or props.get("Description") or unit
            load = props.get("LoadState", "")
            if load in ("", "not-found", "masked"):
                results[unit] = {"desc": desc, "status": "NOT_LOADED"}
                continue
            active = props.get("ActiveState", "")
            result = props.get("Result", "success")
            exit_code = props.get("ExecMainStatus", "0")
            running = active in ("active", "activating", "reloading")
            # Trust systemd's own verdict (ActiveState/Result), NOT ExecMainStatus:
            # after a `reset-failed`, Result reverts to "success" while
            # ExecMainStatus stays stale at the last process's exit code. Timer
            # oneshots sit inactive(dead)/Result=success between runs — healthy.
            if active == "failed" or result not in ("success", ""):
                status = f"FAIL(result={result})"
            elif running:
                status = "RUNNING"
            else:
                status = "OK"
            results[unit] = {
                "desc": desc,
                "active": active,
                "result": result,
                "exit_code": exit_code,
                "running": running,
                "status": status,
            }
        except Exception as e:
            results[unit] = {"desc": desc or unit, "status": f"ERROR: {e}"}
    return results


def _last_run(unit: str, now: datetime) -> tuple[datetime, int] | None:
    """(ended, exit code) of a job's last finished run on a Mac producer, or None when its
    record is missing, unreadable or dated in the future (it would never go stale)."""
    try:
        code, epoch = (JOB_RECORD_DIR / unit.removesuffix(".service")).read_text().split()
        ended = datetime.fromtimestamp(int(epoch), UTC)
        return (ended, int(code)) if ended <= now + timedelta(minutes=5) else None
    except (OSError, ValueError, OverflowError):
        return None


def _mac_producer_units(loaded: dict[str, dict]) -> dict[str, str]:
    """{unit: description}, as systemd_units gives it: the list kept here plus every job
    launchd holds."""
    extra = {
        unit: SYSTEMD_SERVICES.get(unit, unit.removesuffix(".service"))
        for unit in loaded
        if unit not in SYSTEMD_UNITS
    }
    return {**SYSTEMD_UNITS, **extra}


def _check_jobs_mac_producer(now: datetime | None = None) -> dict[str, dict]:
    """Each job's state from launchd and its last exit code from its record. A loaded job
    that never left a record reads NO RECORD, which is an issue like a failure."""
    now = now or datetime.now(UTC)
    try:
        loaded = launchd_jobs()
    except OSError as e:
        return {u: {"desc": d, "status": f"ERROR: {e}"} for u, d in SYSTEMD_UNITS.items()}
    results = {}
    for unit, desc in _mac_producer_units(loaded).items():
        last = _last_run(unit, now)
        if unit not in loaded:
            status = "NOT_LOADED"
        elif loaded[unit]["running"]:
            status = "RUNNING"
        elif unit in SYSTEMD_SERVICES:
            status = "FAIL(not running)"
        elif last is None:
            status = "NO RECORD"
        else:
            status = "OK" if last[1] == 0 else f"FAIL(exit={last[1]})"
        results[unit] = {"desc": desc, "status": status}
    return results


def check_jobs():
    """Scheduled-job status — launchd on macOS, systemd --user on Linux (VPS)."""
    if mac_producer():
        return _check_jobs_mac_producer()
    return _check_jobs_launchd() if IS_MACOS else _check_jobs_systemd(systemd_units())


def check_sync_logs(log_dir: Path | None = None):
    """Log freshness for every scheduled job, derived from the job registry.

    Four filenames used to be hand-listed, so five of the nine jobs — including
    attachments and calendar-sync — had no log-age signal at all: a dead one
    raised nothing here because its log simply was not in the dict. Names come
    off SYSTEMD_UNITS on both platforms; the log basenames match the unit stems
    (`sb-outlook-sync.service` -> `outlook-sync.log`) regardless of host.
    """
    log_dir = log_dir or LOG_DIR
    results = {}
    log_files = {
        unit.removeprefix("sb-").removesuffix(".service").replace("-", "_"): log_dir
        / f"{unit.removeprefix('sb-').removesuffix('.service')}.log"
        for unit in SYSTEMD_UNITS
    }
    # The Mac's own job. Not a relic (it is written by a job this host still
    # runs), so build_report exempts it from the relic suppression below. It is
    # conditional because the VPS has no db-pull unit and no db-pull.log, and
    # demanding one there would invent a permanent MISSING out of nothing, which
    # is exactly how conversation-sync and news-sync came to be reported missing
    # on the Mac: derived from a registry that describes the other platform.
    if IS_MACOS and not mac_producer():
        log_files["db_pull"] = log_dir / "db-pull.log"
    for name, path in log_files.items():
        if path.exists():
            mtime = datetime.fromtimestamp(path.stat().st_mtime)
            age = datetime.now() - mtime
            results[name] = {
                "path": str(path),
                "last_modified": mtime.isoformat(),
                "age": age,
                "stale": age > STALE_THRESHOLDS.get(name, timedelta(days=1)),
            }
        else:
            results[name] = {"path": str(path), "status": "MISSING"}
    return results


def check_sentinels(state_dir: Path | None = None):
    """Blocking sentinels, discovered by pattern rather than by list.

    Two filenames were hardcoded, so a `needs_*` file written by any job added
    later was invisible — a blocking condition nobody would ever be told about.
    The known names stay in the set so they still report absent-and-OK when
    the state dir is empty. `age` is how long one has been up: its writers create it
    only when absent, so its mtime is the moment it went up.
    """
    state_dir = state_dir or STATE_DIR
    results = {}
    known = ("needs_reauth", "needs_gcloud_reauth", "needs_teams_reauth")
    discovered = {p.name for p in state_dir.glob("needs_*")} if state_dir.exists() else set()
    sentinels = {name: state_dir / name for name in sorted(discovered.union(known))}
    for name, path in sentinels.items():
        if path.exists():
            mtime = datetime.fromtimestamp(path.stat().st_mtime)
            results[name] = {
                "present": True,
                "since": mtime.isoformat(),
                "age": max(timedelta(0), datetime.now() - mtime),
                "status": "BLOCKING",
            }
        else:
            results[name] = {"present": False, "status": "OK"}
    return results


# --- AUTH: the sessions the jobs depend on ---------------------------------------------------
#
# On 2026-10-20 the Outlook, Teams and gcloud sessions all lapsed while the Mac's token push
# could not reach the producer, and the nightly report had no row for any of them. Each row
# reads only the expiry its session file records, never a token or a cookie.
OUTLOOK_SESSION = Path.home() / ".outlook-cli" / "session.json"
TEAMS_SESSION = Path.home() / ".teams-cli" / "session.json"
TEAMS_MULTI_TOKENS = Path.home() / ".teams-cli" / "multi-tokens.json"
# REQUIRED_AUDIENCES in teams-access's src/commands/auth-renew.ts: what teams-sync needs.
TEAMS_REQUIRED_AUDIENCES = (
    "https://graph.microsoft.com",
    "https://chatsvcagg.teams.microsoft.com",
)
# The required audiences live about an hour and the Mac's push renews them every 15
# minutes, so at 23:50 a Mac asleep since late evening leaves them lapsed by under an hour,
# most nights. Lapsed longer than this, the push has stopped while the Mac was up, as on
# 2026-10-20: a WARN. Teams ingest itself is judged under LAST 24 HOURS.
TEAMS_TOKEN_EXPIRED_WARN = timedelta(hours=2)
# Where sb-auth-watch.sh looks for gcloud, in its order (auth_check_gcloud_adc).
GCLOUD_CANDIDATES = (
    "/opt/homebrew/bin/gcloud",
    str(Path.home() / "google-cloud-sdk" / "bin" / "gcloud"),
    "/usr/local/bin/gcloud",
    "/usr/bin/gcloud",
)
GCLOUD_PROBE_TIMEOUT_S = 60


def _json_file(path: Path):
    """The parsed file, or None when it is absent; raises ValueError when unreadable."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ValueError(f"{path.name} unreadable ({type(e).__name__})") from None


def check_outlook_session(path: Path | None = None, now: datetime | None = None) -> dict:
    """The outlook-cli session's expiry: `bearer.expiresAt`, which outlook-access derives
    from the token's own exp claim (src/session/schema.ts) and judges expiry by."""
    path = Path(path or OUTLOOK_SESSION)
    now = now or datetime.now(UTC)
    row: dict = {"name": "Outlook session", "remaining": None}
    try:
        data = _json_file(path)
    except ValueError as e:
        return {**row, "status": "FAIL", "note": str(e)}
    if data is None:
        return {**row, "status": "N/A", "note": "no session file"}
    raw = (data.get("bearer") or {}).get("expiresAt") if isinstance(data, dict) else None
    expires = _utc(raw) if isinstance(raw, str) else None
    if expires is None:
        return {**row, "status": "FAIL", "note": "no readable bearer.expiresAt"}
    remaining = expires - now
    row["remaining"] = remaining
    stamp = expires.strftime("%Y-%m-%d %H:%M UTC")
    if remaining <= timedelta(0):
        return {**row, "status": "FAIL", "note": f"expired {stamp}; the mail export is down"}
    return {**row, "status": "OK", "note": f"expires in {format_age(remaining)} ({stamp})"}


def _audience_expiries(data) -> dict:
    """{audience: exp seconds} from session.json's `tokens`, or multi-tokens.json's top level."""
    tokens = data.get("tokens") if isinstance(data, dict) and "tokens" in data else data
    if not isinstance(tokens, dict):
        return {}
    return {
        aud: entry.get("exp")
        for aud, entry in tokens.items()
        if isinstance(entry, dict) and isinstance(entry.get("exp"), int | float)
    }


def check_teams_session(
    path: Path | None = None, now: datetime | None = None, multi_path: Path | None = None
) -> dict:
    """The Teams session's shortest-lived required audience, from the `exp` each
    per-audience token carries: session.json's `tokens` (what teams-cli reads), else
    multi-tokens.json (the per-audience map the capture writes)."""
    now = now or datetime.now(UTC)
    row: dict = {"name": "Teams session", "remaining": None, "audience": None}
    expiries: dict = {}
    for candidate in (Path(path or TEAMS_SESSION), Path(multi_path or TEAMS_MULTI_TOKENS)):
        try:
            data = _json_file(candidate)
        except ValueError as e:
            return {**row, "status": "FAIL", "note": str(e)}
        if data is not None:
            expiries = _audience_expiries(data)
            break
    else:
        return {**row, "status": "N/A", "note": "no session file"}
    missing = [aud for aud in TEAMS_REQUIRED_AUDIENCES if aud not in expiries]
    if missing:
        return {**row, "status": "FAIL", "note": "no token for " + ", ".join(missing)}
    audience = min(TEAMS_REQUIRED_AUDIENCES, key=lambda aud: expiries[aud])
    remaining = datetime.fromtimestamp(expiries[audience], UTC) - now
    row.update(remaining=remaining, audience=audience)
    if remaining > timedelta(0):
        return {**row, "status": "OK", "note": f"{audience} expires in {format_age(remaining)}"}
    lapsed = -remaining
    if lapsed > TEAMS_TOKEN_EXPIRED_WARN:
        return {
            **row,
            "status": "WARN",
            "note": f"{audience} expired {format_age(lapsed)} ago: no token push since",
        }
    return {
        **row,
        "status": "OK",
        "note": f"{audience} expired {format_age(lapsed)} ago; the next push renews it",
    }


def _gcloud_bin() -> str | None:
    for candidate in GCLOUD_CANDIDATES:
        if os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("gcloud")


def check_gcloud_adc(gcloud: str | None = None, run=None) -> dict:
    """Can gcloud's application-default credential still mint an access token?

    The probe sb-auth-watch.sh runs. The token goes to /dev/null, never into this
    process, and so does stderr; only the exit status is read.
    """
    run = run or subprocess.run
    row: dict = {"name": "gcloud ADC"}
    gcloud = gcloud or _gcloud_bin()
    if not gcloud:
        return {**row, "status": "N/A", "note": "gcloud not installed"}
    try:
        result = run(
            [gcloud, "auth", "application-default", "print-access-token"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=GCLOUD_PROBE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return {**row, "status": "FAIL", "note": f"no answer in {GCLOUD_PROBE_TIMEOUT_S} s"}
    except OSError as e:
        return {**row, "status": "FAIL", "note": f"could not run gcloud ({type(e).__name__})"}
    if result.returncode != 0:
        return {
            **row,
            "status": "FAIL",
            "note": f"cannot mint an access token (exit {result.returncode}): extraction is down",
        }
    return {**row, "status": "OK", "note": "mints an access token"}


def check_auth() -> list[dict]:
    return [check_outlook_session(), check_teams_session(), check_gcloud_adc()]


# --- LAST 24 HOURS: what each job did, from the user journal ---------------------------------
#
# The report judged each job by systemd's last Result, so a day of failures and skips that
# ended in one good run read as healthy (2026-10-20, above). The user journal holds every
# run: the job result systemd logs at each run's end, and the exit status of each one that
# failed. One read for the jobs, one for the exits, a few hundred lines a day, no wrapper
# log format to parse.
RECENT_WINDOW = timedelta(hours=24)
# Back far enough to find the good run before the window, which a daily job had a day ago.
RECENT_LOOKBACK = timedelta(hours=48)
# The widest gap between good runs each job's timer allows on the reference producer
# (docs/DEPLOY.md section 6), plus its jitter and the run itself, with slack.
JOB_MAX_GAP = {
    # 01:10 and 07:10 to 22:10: the 01 -> 07 night is six hours.
    "sb-outlook-sync.service": timedelta(hours=7),
    "sb-teams-sync.service": timedelta(hours=7),
    "sb-whatsapp-sync.service": timedelta(hours=7),
    # 07:48 to 22:48: nine hours overnight.
    "sb-calendar-sync.service": timedelta(hours=10),
    # Even hours at :50.
    "sb-news-sync.service": timedelta(hours=3),
    # 08:45, 14:45, 20:45: twelve hours overnight.
    "sb-conversation-sync.service": timedelta(hours=13),
    # Every four hours, with five minutes of jitter.
    "sb-auth-watch.service": timedelta(hours=5),
}
# The zone the timers' OnCalendar lines name. Gaps are measured on its wall clock, as the
# allowances above are: the night clocks go back is an hour longer in UTC, and read 13h 0m
# against conversation sync's 13h with every run good (2026-10-25).
TIMER_ZONE = ZoneInfo("Europe/Athens")
# A job with a timer and no entry above runs at least daily: daily sync, noon catch-up,
# attachments, topic pages, the health check itself.
JOB_MAX_GAP_DEFAULT = timedelta(hours=26)
# What a wrapper exits when it skipped work on a re-auth sentinel (EX_UNAVAILABLE).
EXIT_SKIPPED_ON_SENTINEL = 69
# systemd's catalog id for "<unit>: Main process exited, code=..., status=...".
_JOURNAL_EXIT_MESSAGE_ID = "98e322203f7a4ed290d09fe03c09fe15"


def _journalctl_bin() -> str:
    for candidate in ("/usr/bin/journalctl", "/bin/journalctl"):
        if os.path.exists(candidate):
            return candidate
    return shutil.which("journalctl") or "journalctl"


def _journal(run, since: datetime, *matches: str) -> list[dict]:
    """The user journal's sb-* records since `since`, as dicts; raises OSError when unreadable."""
    cmd = [
        _journalctl_bin(),
        "--user",
        f"--since=@{int(since.timestamp())}",
        "--no-pager",
        "-o",
        "json",
        "-u",
        "sb-*",
        *matches,
    ]
    try:
        result = run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise OSError(f"journalctl did not run ({type(e).__name__})") from None
    if result.returncode != 0:
        raise OSError(f"journalctl exit {result.returncode}")
    records = []
    for line in (result.stdout or "").splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


def _active_timer_services(run) -> set[str] | None:
    """The services whose sb-* timer is active, or None when systemctl cannot say."""
    try:
        result = run(
            [
                systemctl_bin(),
                "--user",
                "list-units",
                "--type=timer",
                "--all",
                "--no-legend",
                "--plain",
                "sb-*",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    services = set()
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0].endswith(".timer") and parts[2] == "active":
            services.add(parts[0].removesuffix(".timer") + ".service")
    return services


def _wall(t: datetime) -> datetime:
    """An instant as the timers' wall clock reads it, to subtract one from another."""
    return t.astimezone(TIMER_ZONE).replace(tzinfo=None)


def _job_verdict(desc: str, runs: list, now: datetime, max_gap: timedelta | None) -> dict:
    """One job's day from its runs, [(ended, ok, exit status)] in time order."""
    window_start = now - RECENT_WINDOW
    recent = [r for r in runs if r[0] >= window_start]
    failed = [r for r in recent if not r[1]]
    skipped = [r for r in failed if r[2] == EXIT_SKIPPED_ON_SENTINEL]
    good = [r[0] for r in runs if r[1]]
    # Every stretch between good runs that reaches into the window, and the open one to
    # now. With no good run in the lookback the stretch is at least the lookback.
    gaps = [_wall(b) - _wall(a) for a, b in zip(good, good[1:], strict=False) if b >= window_start]
    gaps.append(_wall(now) - _wall(good[-1]) if good else RECENT_LOOKBACK)
    longest = max(gaps)
    job = {
        "desc": desc,
        "runs": len(recent),
        "failed": len(failed),
        "skipped": len(skipped),
        "codes": Counter(r[2] for r in failed),
        "longest_gap": longest,
        "max_gap": max_gap,
        "status": "OK",
    }
    if max_gap is not None and longest > max_gap:
        job["status"] = "STALE"
    elif skipped:
        job["status"] = "WARN"
    return job


def _last_runs_mac_producer(now: datetime) -> dict:
    """check_recent_runs on a Mac producer, which keeps only each job's last finished run.

    So it says nothing of the runs before that one: STALE when there is no record or the
    last run ended longer ago than the job's timer allows, FAIL when that run failed, WARN
    when it was skipped on a re-auth sentinel.
    """
    try:
        loaded = launchd_jobs()
    except OSError:
        loaded = {}  # SCHEDULED JOBS reports it; the records are judged all the same
    jobs: dict[str, dict] = {}
    for unit, desc in _mac_producer_units(loaded).items():
        if unit in SYSTEMD_SERVICES:
            continue
        max_gap = JOB_MAX_GAP.get(unit, JOB_MAX_GAP_DEFAULT)
        last = _last_run(unit, now)
        status, said = "OK", ""
        if last is None:
            status, said = "STALE", "no record of a finished run"
        else:
            ended, code = last
            ago = _wall(now) - _wall(ended)
            if code == EXIT_SKIPPED_ON_SENTINEL:
                status, said = "WARN", "last run skipped on a re-auth sentinel (exit 69)"
            elif code != 0:
                status, said = "FAIL", f"last run failed (exit {code}) {format_age(ago)} ago"
            if ago > max_gap:
                late = (
                    f"last run ended {format_age(ago)} ago (its timer allows {format_age(max_gap)})"
                )
                status, said = "STALE", f"{said}; {late}" if said else late
        jobs[unit] = {"desc": desc, "status": status, "said": said}
    held = {job["status"] for job in jobs.values()}
    worst = next((s for s in ("STALE", "FAIL", "WARN") if s in held), "OK")
    return {"status": worst, "note": "", "jobs": jobs, "title": "LAST RUN OF EACH JOB"}


def check_recent_runs(units: dict, now: datetime | None = None, run=None) -> dict:
    """Per scheduled job: the runs of the last 24 hours that failed or were skipped on a
    re-auth sentinel, and the longest stretch without a good run, against its timer.

    STALE when that stretch is longer than the timer allows: missing work, even when the
    job has recovered by report time. WARN when runs were skipped on a sentinel (exit 69)
    inside it. A failure the next run or a retry made good is counted, not an issue.
    Long-running services and jobs whose timer is off are not held to a gap.
    A Mac producer has no journal: see _last_runs_mac_producer.
    """
    run = run or subprocess.run
    now = now or datetime.now(UTC)
    if mac_producer():
        return _last_runs_mac_producer(now)
    if IS_MACOS:
        return {"status": "N/A", "note": "the jobs run on the producer", "jobs": {}}
    since = now - RECENT_LOOKBACK
    try:
        jobs = _journal(run, since, "JOB_TYPE=start")
        exits = _journal(run, since, f"MESSAGE_ID={_JOURNAL_EXIT_MESSAGE_ID}")
    except OSError as e:
        return {"status": "WARN", "note": f"the journal could not be read: {e}", "jobs": {}}
    status_of = {
        r.get("USER_INVOCATION_ID"): int(r["EXIT_STATUS"])
        for r in exits
        if str(r.get("EXIT_STATUS", "")).isdigit()
    }
    runs: dict[str, list] = {}
    for r in jobs:
        result = r.get("JOB_RESULT")
        unit = str(r.get("USER_UNIT") or r.get("UNIT") or "")
        if not result or unit not in units:
            continue
        try:
            ended = datetime.fromtimestamp(int(r["__REALTIME_TIMESTAMP"]) / 1_000_000, UTC)
        except (KeyError, ValueError):
            continue
        ok = result == "done"
        runs.setdefault(unit, []).append(
            (ended, ok, None if ok else status_of.get(r.get("USER_INVOCATION_ID")))
        )
    timers = _active_timer_services(run)
    out: dict[str, dict] = {}
    for unit, desc in units.items():
        if unit in SYSTEMD_SERVICES:
            continue
        timed = timers is None or unit in timers
        max_gap = JOB_MAX_GAP.get(unit, JOB_MAX_GAP_DEFAULT) if timed else None
        out[unit] = _job_verdict(desc or unit, sorted(runs.get(unit, [])), now, max_gap)
    worst = "OK"
    for job in out.values():
        if job["status"] == "STALE":
            worst = "STALE"
        elif job["status"] == "WARN" and worst == "OK":
            worst = "WARN"
    return {"status": worst, "note": "", "jobs": out}


def recent_run_line(job: dict) -> str:
    """What a job's day comes to, for the report and its issue list."""
    if "said" in job:
        return job["said"]
    parts = []
    if job["max_gap"] is not None and job["status"] == "STALE":
        parts.append(
            f"{format_age(job['longest_gap'])} without a good run"
            f" (its timer allows {format_age(job['max_gap'])})"
        )
    if job["skipped"]:
        runs = "run" if job["skipped"] == 1 else "runs"
        parts.append(f"{job['skipped']} {runs} skipped on a re-auth sentinel (exit 69)")
    others = job["failed"] - job["skipped"]
    if others:
        codes = ", ".join(
            f"{code if code is not None else '?'} x{n}"
            for code, n in sorted(job["codes"].items(), key=lambda kv: str(kv[0]))
            if code != EXIT_SKIPPED_ON_SENTINEL
        )
        parts.append(f"{others} failed ({codes})")
    return "; ".join(parts)


def check_wrapper_drift(repo_root: Path | None = None, bin_dir: Path | None = None):
    """Does the committed wrapper archive still match what this host runs?

    CI syntax-checks `scripts/wrappers/<flavour>/*.sh`, but nothing executes
    them: production runs the copies in ~/.local/bin. So the archive can drift
    in either direction and every gate stays green. It has, both ways: a
    committed backup-alerting fix sat undeployed for nine days, and the deployed
    db-pull carried 33 lines of hardening the archive did not have, which means
    a restore from the repo would have silently reverted live fixes.

    Flavour is chosen by platform, because the other flavour's scripts belong to
    the other host and comparing them here would report permanent false drift. A Mac
    producer runs the systemd ones: the jobs are the same, only launchd starts them.
    A script that is archived but not deployed is not drift: not every host runs
    every job.
    """
    repo_root = repo_root or Path(__file__).resolve().parent.parent
    bin_dir = bin_dir or (Path.home() / ".local" / "bin")
    flavour = "launchd" if IS_MACOS and not mac_producer() else "systemd"
    archive = repo_root / "scripts" / "wrappers" / flavour

    results: dict[str, dict] = {}
    if not archive.is_dir():
        return results
    for src in sorted(archive.glob("*.sh")):
        deployed = bin_dir / src.name
        if not deployed.exists():
            results[src.name] = {"status": "NOT_DEPLOYED"}
            continue
        same = (
            hashlib.sha256(src.read_bytes()).digest()
            == hashlib.sha256(deployed.read_bytes()).digest()
        )
        results[src.name] = {"status": "OK" if same else "DRIFT"}
    return results


def auto_fix(issues):
    """Attempt to fix detected issues. Returns list of actions taken.

    Platform-agnostic: kick_job() dispatches to launchctl (macOS) or
    systemctl --user (Linux/VPS).

    Only the loader is restarted. A failed unit used to be kicked whatever its
    cause, so a nightly attachment pass that failed at 02:00 ran again at 23:50,
    two hours before its own next run. Every other failed unit is reported and
    left to its own timer and retry policy.
    """
    actions = []

    for issue in issues:
        if issue["type"] == "sentinel" and issue["name"] == "needs_reauth":
            actions.append(
                _kick_outcome(AUTH_WATCH_JOB, f"Queued {AUTH_WATCH_JOB} to attempt silent renewal")
            )

        elif issue["type"] == "job_failed" and issue["label"] == LOADER_JOB:
            actions.append(_kick_outcome(LOADER_JOB, f"Queued {LOADER_JOB}"))

        elif issue["type"] == "stale_data":
            label = issue["label"]
            actions.append(
                _kick_outcome(label, f"Queued {label} to drain staging ({issue['name']} stale)")
            )

    return actions


def format_age(td):
    # `is None`, not falsity. A zero timedelta is falsy, and rendering it as "?"
    # would say "nothing is being asserted here" about the freshest possible
    # answer. That distinction is the whole reading convention of this report,
    # and a clamped age (see _age) is legitimately zero.
    if td is None:
        return "?"
    if not td:
        return "0m"
    total_secs = int(td.total_seconds())
    if total_secs < 3600:
        return f"{total_secs // 60}m"
    if total_secs < 86400:
        return f"{total_secs // 3600}h {(total_secs % 3600) // 60}m"
    return f"{total_secs // 86400}d {(total_secs % 86400) // 3600}h"


def build_report(checks, jobs, logs, sentinels, fix_actions, wrappers=None, auth=None, recent=None):
    now = datetime.now()
    lines = []
    issues = []

    lines.append(f"Second Brain Health Report — {now.strftime('%Y-%m-%d %H:%M')}")
    lines.append("=" * 55)

    # Say it out loud on a replica host. Every age below is measured as of this
    # moment, and reading them as wall-clock ages on a machine whose copy is
    # hours old is the difference between "the source is fine" and "the source
    # was fine when we last looked". One line is cheaper than the misreading.
    if CORPUS_LAG > timedelta(minutes=30):
        lines.append(
            f"Source ages are AS OF the local replica, pulled {format_age(CORPUS_LAG)} ago."
        )

    # Sentinels (blocking issues first)
    blocking = [s for s, v in sentinels.items() if v.get("present")]
    if blocking:
        lines.append("")
        lines.append("BLOCKING SENTINELS:")
        for s in blocking:
            age = sentinels[s].get("age")
            held = f" ({format_age(age)})" if age is not None else ""
            lines.append(f"  {s}: present since {sentinels[s]['since']}{held}")
        issues.extend(blocking)

    # Data sources
    lines.append("")
    lines.append("DATA SOURCES")
    lines.append("-" * 55)
    fmt = "{:<18} {:>8} {:>7} {:>6}"
    lines.append(fmt.format("Source", "Count", "Age", "Status"))
    lines.append("-" * 55)

    for c in checks:
        count = c.get("total", c.get("embedded", "?"))
        age = format_age(c.get("age"))
        status = c.get("status", "?")
        extra = ""
        if c["name"] == "Attachments":
            extra = (
                f" (LLM: {c.get('llm_done', 0):,} done, {c.get('llm_pending', 0):,} pending"
                f", {c.get('llm_no_text', 0):,} no-text, {c.get('encrypted', 0):,} encrypted)"
            )
            # Downloaded but never registered, so invisible to every search. The
            # count belongs on this row because this row is what a reader checks
            # to decide attachments are healthy.
            if c.get("unregistered"):
                extra = extra[:-1] + f"; {c['unregistered']:,} downloaded but unregistered)"
            # Spelled out for the same reason check_sharepoint spells it out: an
            # abandoned directory reads as a queued one otherwise, and the
            # operator waits for a number that will never move on its own.
            if c.get("abandoned"):
                extra = extra[:-1] + f"; {c['abandoned']:,} abandoned, no longer retried)"
            # Missing nothing from search, so counted apart and never warned on.
            if c.get("copies"):
                extra = extra[:-1] + f"; {c['copies']:,} only copies of held files)"
        elif c["name"] == "Files on disk":
            extra = files_on_disk_detail(c)
        elif c["name"] == "LLM spend":
            extra = llm_spend_detail(c)
        elif c["name"] == "Attachment lag":
            extra = attachment_lag_detail(c)
        elif c["name"] == "Backups":
            extra = backups_detail(c)
        elif c["name"] == "Golden query":
            extra = (
                f" ({c['note']})"
                if c.get("note")
                else (
                    f" (keyword {c.get('keyword_rows', 0)} rows, semantic"
                    f" {c.get('semantic_rows', 0)}, query embeddings via {c.get('embed_backend')})"
                )
            )
        elif c["name"] in ("Mail loss", "Restic", "Job runs") and c.get("note"):
            extra = f" ({c['note']})"
        elif c["name"] == "Inline Images":
            # Counts, not a percentage. The old "87% classified" was a ceiling,
            # not a shortfall: its denominator included the signature and noise
            # rows vision is never asked to describe, so it read as permanently
            # behind while nothing was owed. "skipped by design" is the same
            # population stated as the policy it actually is.
            given_up = c.get("given_up", 0)
            extra = (
                f" ({c.get('described_eligible', 0):,} described,"
                f" {c.get('owed', 0):,} owed, {c.get('pending', 0):,} queued;"
                f" {c.get('skipped', 0):,} skipped by design"
                + (f"; {given_up:,} given up" if given_up else "")
                + ")"
            )
            if c.get("stuck"):
                extra += (
                    f" — {c['stuck']:,} awaiting vision, last output {format_age(c.get('age'))} ago"
                )
            if c.get("pending_stale"):
                extra += f" — oldest queued {format_age(c.get('pending_age'))} ago, not draining"
        elif c["name"] == "Emails":
            parts = [f"{c.get('recent_24h', 0)} today"]
            parts += [
                f"{f['folder']} {format_age(f['age'])} without new mail,"
                f" over {format_age(f['limit'])}"
                for f in c.get("late", [])
            ]
            parts += [f"{n} export cursor ahead of the clock" for n in c.get("cursor_ahead", [])]
            extra = f" ({'; '.join(parts)})"
        elif c["name"] == "Embeddings" and c.get("gaps"):
            extra = (
                " ("
                + ", ".join(
                    f"{name} {have:,}/{want:,} indexed" for name, (have, want) in c["gaps"].items()
                )
                + ")"
            )
        elif c["name"] == "Embeddings" and c.get("note"):
            extra = f" ({c['note']})"
        elif c["name"] == "Embeddings" and c.get("by_kind"):
            space = c.get("space") or {}
            kinds = ", ".join(f"{n:,} {kind}" for kind, n in c["by_kind"].items() if n)
            extra = f" ({space.get('model', '?')} {space.get('dim', '?')}-d: {kinds})"
            if c.get("rebuild"):
                extra += f"; rebuild since {c['rebuild']['started_at']}"
        elif c["name"] == "Teams":
            extra = f" ({c.get('recent_24h', 0)} today)"
            if c.get("coverage_lost"):
                extra += (
                    f" — {c['chats_disabled']:,} of {c.get('chats', 0):,} chats dropped"
                    " from ingestion"
                )
                # The date is what separates one bad sweep from slow attrition.
                if c.get("disabled_at"):
                    extra += f" (latest {str(c['disabled_at'])[:19]})"
        elif c["name"] == "SharePoint":
            not_content = c.get("not_content", 0)
            count = f"{c.get('ok', 0)}/{c.get('total', 0) - not_content}"
            failed = c.get("failed", 0)
            if failed:
                breakdown = ", ".join(f"{n} {s}" for s, n in sorted(c.get("by_status", {}).items()))
                extra = f" ({failed} unfetched: {breakdown})"
                # Spelled out because "unfetched" reads as "not fetched YET", and
                # for these it means never. Without the word, 23 abandoned links
                # were indistinguishable from 23 queued ones for weeks.
                given_up = c.get("given_up", 0)
                if given_up:
                    extra = extra[:-1] + f"; {given_up} given up, no longer retried)"
            else:
                extra = " (all fetched)"
            # Links with nothing to read are settled, so they sit outside the count; say how
            # many, or the line stops adding up to the table.
            if not_content:
                extra = extra[:-1] + f"; {not_content} not content)"
        elif c["name"] == "News":
            if c.get("unarrived"):
                extra = (
                    f" (a digest written {str(c['unarrived'])[:16]} is not in the store"
                    f" {format_age(NEWS_ARRIVAL_GRACE)} on)"
                )
            elif c.get("stale"):
                extra = f" (upstream {format_age(c.get('lag'))} ahead of last ingested)"
            elif c.get("note"):
                extra = f" ({c['note']})"
        elif c["name"] == "Calendar" and c.get("note"):
            # The reason an empty week ahead is a WARN; the row alone said only WARN.
            extra = f" ({c['note']})"
        elif c["name"] == "SP Session":
            count = "—"
            rem = c.get("remaining")
            if c.get("status") == "N/A":
                extra = " (no session file)"
            elif rem is not None and rem.total_seconds() <= 0:
                extra = (
                    f" (EXPIRED {str(c.get('expires_at', ''))[:10]} — run: "
                    f"sharepoint-cli login --host {SHAREPOINT_HOST})"
                )
            elif rem is not None:
                extra = f" (expires in {format_age(rem)})"

        count_str = f"{count:,}" if isinstance(count, int) else str(count)
        lines.append(f"  {c['name']:<16} {count_str:>8} {age:>7}  {status}{extra}")

        if status in ("STALE", "FAIL", "WARN"):
            issues.append(f"{c['name']}: {status}")

    spend = next((c for c in checks if c["name"] == "LLM spend" and c.get("sites")), None)
    if spend:
        lines.append("")
        lines.append(f"LLM SPEND BY SITE, {spend['day']} UTC")
        lines.append("-" * 55)
        lines.extend(llm_spend_lines(spend))

    # LaunchD jobs
    lines.append("")
    lines.append("SCHEDULED JOBS")
    lines.append("-" * 55)
    for label, info in sorted(jobs.items()):
        desc = info.get("desc", label)
        status = info.get("status", "?")
        marker = "OK" if status in ("OK", "RUNNING") else status
        lines.append(f"  {desc:<28} {marker}")
        # Escalate anything that is not a healthy state, not just the strings
        # containing "FAIL". NOT_LOADED and ERROR: are the two that matter and
        # neither contains "FAIL", so a job sitting on disk unbootstrapped, or a
        # launchctl call that errored, printed a status line in the report and
        # reached neither `issues`, nor the email, nor --fix. That is precisely
        # the failure this section exists to catch, and on 2026-09-07 it was the
        # live one: the db-pull agent stopped running for a day and a half.
        if status not in ("OK", "RUNNING", "MIGRATED"):
            issues.append(f"Job {desc}: {status}")
    # Every job MIGRATED means this host checked nothing: the plists are retired
    # and the systemd path only runs on the VPS. Nine "MIGRATED" lines otherwise
    # read as nine healthy jobs, when a crashed, failed or masked VPS unit looks
    # exactly the same from here. Say so rather than implying coverage.
    # Scoped to the jobs that CAN move. The old all(status == "MIGRATED") went
    # False the moment db-pull joined the registry, because a job this host owns
    # can never be MIGRATED, and that one fact would have re-armed all twelve
    # relic logs below.
    movable = [info for info in jobs.values() if info.get("desc") not in LOCAL_JOB_DESCS]
    jobs_elsewhere = bool(movable) and all(info.get("status") == "MIGRATED" for info in movable)
    if jobs_elsewhere:
        lines.append("")
        lines.append("  NOTE: job health is not verifiable from this host — these jobs run on")
        lines.append("        the VPS and are asserted by the health check that runs there.")

    # The sessions the jobs run on, read from their own files (check_auth). Outside the
    # DATA SOURCES block on purpose: the freshness ping judges the data, and a session that
    # lapsed shows there once its source goes stale.
    if auth:
        lines.append("")
        lines.append("AUTH")
        lines.append("-" * 55)
        for row in auth:
            lines.append(f"  {row['name']:<28} {row['status']:<6} {row.get('note', '')}")
            if row["status"] in ("FAIL", "WARN", "STALE"):
                issues.append(f"{row['name']}: {row['status']}")

    # The day behind the report (check_recent_runs): a job that failed or skipped for hours
    # and recovered by 23:50 reads OK under SCHEDULED JOBS, which sees only the last run.
    if recent and recent.get("status") != "N/A":
        lines.append("")
        lines.append(recent.get("title", "LAST 24 HOURS"))
        lines.append("-" * 55)
        if recent.get("note"):
            lines.append(f"  {recent['note']}")
            if recent["status"] != "OK":
                issues.append(f"Last 24 hours: {recent['note']}")
        clean = 0
        for _unit, job in sorted(recent.get("jobs", {}).items(), key=lambda kv: kv[1]["desc"]):
            said = recent_run_line(job)
            if not said:
                clean += 1
                continue
            lines.append(f"  {job['desc']:<28} {job['status']:<6} {said}")
            if job["status"] != "OK":
                issues.append(f"{job['desc']}: {said}")
        if clean:
            lines.append(f"  {clean} more jobs ran clean")

    # Job logs. This result used to be computed and dropped: build_report took
    # `logs` and never read it, so a job holding a healthy systemd unit while
    # writing nothing to its log raised no signal anywhere. Skipped entirely
    # when the jobs run elsewhere — this host's log dir is then a
    # pre-migration relic describing a machine that stopped running them.
    # An ABSENT log carries no "stale" flag, so it used to be silence rather
    # than a signal — the same shape as every other blind spot in this file.
    # All twelve resolve on the VPS today, so a missing one is a real fault.
    # Per-log rather than all-or-nothing. The relics belong to jobs that left;
    # db-pull's log belongs to a job that stayed, and muting it alongside them
    # would leave the Mac asserting on nothing it actually owns, which is how a
    # failing pull came to have no signal anywhere in this script.
    bad_logs = sorted(
        (name, info)
        for name, info in logs.items()
        if (info.get("stale") or info.get("status") == "MISSING")
        and not (jobs_elsewhere and name not in LOCAL_LOG_NAMES)
    )
    if bad_logs:
        lines.append("")
        lines.append("JOB LOGS")
        lines.append("-" * 55)
        for name, info in bad_logs:
            if info.get("status") == "MISSING":
                lines.append(f"  {name:<28} MISSING ({info.get('path')})")
                issues.append(f"Log {name}: missing")
            else:
                lines.append(f"  {name:<28} {format_age(info.get('age'))} since last write")
                issues.append(f"Log {name}: stale")

    # Fix actions
    if fix_actions:
        lines.append("")
        lines.append("AUTO-FIX ACTIONS TAKEN")
        lines.append("-" * 55)
        for a in fix_actions:
            lines.append(f"  {a}")

    # Summary
    lines.append("")
    lines.append("=" * 55)
    if issues:
        lines.append(f"ISSUES: {len(issues)}")
        for i in issues:
            lines.append(f"  - {i}")
    else:
        lines.append("ALL SYSTEMS HEALTHY")
    lines.append("=" * 55)

    # Committed wrapper archive vs what this host actually runs. Drift in either
    # direction is a fault: repo-ahead means a committed fix was never deployed,
    # host-ahead means restoring from the repo would silently revert live code.
    drifted = sorted(n for n, i in (wrappers or {}).items() if i.get("status") == "DRIFT")
    if drifted:
        lines.append("")
        lines.append("WRAPPER DRIFT")
        lines.append("-" * 55)
        for name in drifted:
            lines.append(f"  {name:<28} differs from ~/.local/bin")
        issues.append("Wrapper archive differs from deployed: " + ", ".join(drifted))

    return "\n".join(lines), issues


def build_html(text_report, issues):
    """Convert text report to styled HTML for email."""
    status_color = "#006141" if not issues else "#AA0028"
    status_text = (
        "ALL HEALTHY" if not issues else f"{len(issues)} ISSUE{'S' if len(issues) > 1 else ''}"
    )

    pre_html = text_report.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    return f"""<div style="font-family: Aptos, Calibri, sans-serif; font-size: 12pt; color: #404040;">
<span style="color: {status_color}; font-weight: bold;">Second Brain Status: {status_text}</span>
<br><br>
<pre style="font-family: 'SF Mono', 'Cascadia Code', Consolas, monospace; font-size: 10pt; color: #404040; background: #f5f5f5; padding: 16px; border-radius: 8px; overflow-x: auto;">{pre_html}</pre>
</div>"""


# Healthchecks slug for the data-freshness signal, pinged only when --hc-ping is
# passed. Distinct from the 'sb-health-check' check, which says only that the
# reporter RAN: this one says the data the reporter looked at is fresh. The check
# already exists in Healthchecks, so no '?create=1' here. Auto-provision is what
# left eleven checks on the 'every minute / 1d timeout / UTC' default, and this
# must not add a twelfth.
FRESHNESS_SLUG = "sb-brain-freshness"


def freshness_verdict(checks, sentinels):
    """(ok, detail) for the data-freshness ping.

    STALE only. Two things are deliberately NOT failures here:

    WARN, because it is a quality signal (Teams coverage share, inline-image
    queue depth) that the nightly email already carries in full, and because
    alert volume is the standing problem: 64% of the Healthchecks mail in the 30
    days to 2026-08-25 described a condition that self-resolved within two hours.
    A dead-man's switch that fires on quality drift stops being read, which is
    how a genuine 14-day red went unnoticed on this very check.

    A blocking sentinel, because setting one is the sanctioned way to degrade
    gracefully while a re-auth is pending. Failing on the sentinel would put this
    check red for the whole latch period, which is precisely the outcome the
    owner ruled out when the same question was asked of the sync jobs' exit
    codes. If the latch lasts long enough to matter, the affected source crosses
    its own STALE threshold (Teams: 24h on message recency, 8h on last poll) and
    the ping goes red then, on evidence rather than on intent.

    ``sentinels`` is accepted and unused for exactly that reason: the argument
    documents the decision at the call site instead of hiding it.
    """
    stale = sorted(c["name"] for c in checks if c.get("status") == "STALE")
    if stale:
        return False, "stale: " + ", ".join(stale)
    return True, f"{len(checks)} sources fresh"


def _hc_post(url: str, data: bytes, attempts: int = 4, timeout: float = 10) -> None:
    """POST ``data`` to a Healthchecks ping URL: up to ``attempts`` tries, ``timeout``
    seconds each, a growing pause between them. Raises the last error.

    urllib, not curl: curl took the URL in argv, where every process listing on the
    host could read the ping key (security audit 2026-11-01).
    """
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, data=data, method="POST")
            with urllib.request.urlopen(request, timeout=timeout) as response:
                response.read()
            return
        except (urllib.error.URLError, OSError) as e:
            client_error = isinstance(e, urllib.error.HTTPError) and e.code < 500
            if client_error or attempt == attempts - 1:
                raise
            time.sleep(attempt + 1)


def ping_freshness(ok, detail, slug=FRESHNESS_SLUG, create=False):
    """Fire-and-forget freshness ping. Never raises, never changes the exit code.

    A POST of ``detail`` with retries (:func:`_hc_post`). `create` provisions a check
    that does not exist yet, as sb-auth-watch.sh does for its own slugs.

    An error's text is never printed: it can carry the URL, and that URL carries the
    Healthchecks ping key. Only the HTTP status or the error's type is logged.
    """
    base = os.environ.get("HC_PING_URL")
    if not base:
        print("HC_PING_URL not set, skipping freshness ping.", file=sys.stderr)
        return False

    url = f"{base.rstrip('/')}/{slug}" + ("" if ok else "/fail") + ("?create=1" if create else "")
    try:
        _hc_post(url, detail[:10000].encode("utf-8"))
    except urllib.error.HTTPError as e:
        print(f"Freshness ping failed: HTTP {e.code}", file=sys.stderr)
        return False
    except Exception as e:
        print(f"Freshness ping failed: {type(e).__name__}", file=sys.stderr)
        return False
    return True


# The HTTP MCP server of docs/DEPLOY.md section 9, and the check its hourly probe pings.
# BRAIN_MCP_URL, BRAIN_MCP_TOKEN_FILE and BRAIN_MCP_PROBE_SLUG override them; the token
# file is the one sb-mcp.sh hands the server.
MCP_URL = "http://127.0.0.1:8765/mcp"
MCP_TOKEN_FILE = Path.home() / ".config" / "second-brain" / "mcp-token"
MCP_PROBE_SLUG = "sb-mcp-stats"
# stats calls its data stale after three hours, and the mail timer sleeps from 01:00 to
# 07:00 every night, so the hourly probe would page every morning on that flag. Seven
# hours is the night with slack; BRAIN_MCP_PROBE_MAX_AGE_HOURS overrides it.
MCP_PROBE_MAX_AGE = timedelta(hours=7)
# An initialize-handshake revision every current server still speaks.
MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_PROBE_RETRY_SECONDS = 20  # longer than sb-mcp takes to come back after a restart


class McpProbeError(Exception):
    """Why the server did not answer stats, worded for the report."""


def _mcp_request(opener, url: str, headers: dict, body=None, method="POST"):
    """(status, lower-cased headers, body) of one request; an HTTP error is a status."""
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with opener.open(request, timeout=30) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        if e.fp is not None:
            e.close()
        return e.code, {}, b""


def _jsonrpc_messages(content_type: str, body: bytes) -> list:
    """The JSON-RPC messages of a streamable-HTTP answer: a JSON body, or the data lines
    of an event stream."""
    text = body.decode("utf-8", "replace")
    if "text/event-stream" not in content_type:
        parsed = json.loads(text) if text.strip() else []
        return parsed if isinstance(parsed, list) else [parsed]
    messages, data = [], []
    for line in [*text.splitlines(), ""]:
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line.strip() and data:
            messages.append(json.loads("\n".join(data)))
            data = []
    return messages


def _mcp_result(headers: dict, body: bytes, request_id: int, what: str) -> dict:
    try:
        messages = _jsonrpc_messages(headers.get("content-type", ""), body)
    except ValueError as e:
        raise McpProbeError(f"{what} answered something other than JSON-RPC: {e}") from e
    answer = next((m for m in messages if isinstance(m, dict) and m.get("id") == request_id), None)
    if answer is None:
        raise McpProbeError(f"{what} came back without an answer")
    if "error" in answer:
        raise McpProbeError(f"{what} answered error {answer['error'].get('code')}")
    return answer.get("result") or {}


def _mcp_stats(opener, url: str, token: str) -> dict:
    """The stats tool's answer over streamable HTTP: initialize, call it, end the session."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "second-brain-health-check", "version": "1"},
        },
    }
    status, answer_headers, body = _mcp_request(opener, url, headers, initialize)
    if status != 200:
        raise McpProbeError(f"initialize answered HTTP {status}")
    agreed = _mcp_result(answer_headers, body, 1, "initialize").get("protocolVersion")
    headers["MCP-Protocol-Version"] = agreed or MCP_PROTOCOL_VERSION
    session = answer_headers.get("mcp-session-id")
    if session:
        headers["Mcp-Session-Id"] = session
    try:
        status, _h, _b = _mcp_request(
            opener, url, headers, {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        if status not in (200, 202):
            raise McpProbeError(f"notifications/initialized answered HTTP {status}")
        call = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "stats", "arguments": {}},
        }
        status, answer_headers, body = _mcp_request(opener, url, headers, call)
        if status != 200:
            raise McpProbeError(f"tools/call answered HTTP {status}")
        result = _mcp_result(answer_headers, body, 2, "stats")
    finally:
        if session:
            # Ends the session, which the server would otherwise hold until it restarts:
            # an hourly probe would leave one behind every hour.
            try:
                _mcp_request(opener, url, headers, method="DELETE")
            except OSError:
                pass
    if result.get("isError"):
        raise McpProbeError("stats answered with a tool error")
    stats = result.get("structuredContent")
    if not isinstance(stats, dict):  # a server from before typed results: the text block
        text = next(
            (c.get("text") for c in result.get("content", []) if c.get("type") == "text"), ""
        )
        try:
            stats = json.loads(text) if text else {}
        except ValueError as e:
            raise McpProbeError("stats answered text that is not JSON") from e
    return stats


def check_mcp_stats(url=None, token_file=None, opener=None):
    """Does the HTTP MCP server answer an authenticated `stats`, on data that is recent?

    sb-mcp and the bot that reads it had no alert at all: neither unit had a Healthchecks
    check, and "active" is not "serving" (the producer's server answered no semantic query
    for five days in October while systemd called it healthy). N/A where no token file
    exists, which is every host that serves no HTTP. The token is read the way the server
    reads it and is never printed.
    """
    url = url or os.environ.get("BRAIN_MCP_URL") or MCP_URL
    if token_file is None:
        token_file = os.environ.get("BRAIN_MCP_TOKEN_FILE") or MCP_TOKEN_FILE
    token_path = Path(token_file).expanduser()
    row: dict = {"name": "MCP stats", "url": url, "age_hours": None, "embed_backend": None}
    if not token_path.exists():
        return {**row, "status": "N/A", "note": f"no token file at {token_path}"}
    from src.mcp_http import load_token

    try:
        token = load_token(str(token_path))
    except ValueError as e:  # names the file and the fix, never the token
        return {**row, "status": "FAIL", "note": str(e)}
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    # The hourly pull's deploy restarts sb-mcp at the same minute this probe runs, so a
    # connection refused or an answer cut off mid-body (IncompleteRead, an HTTPException,
    # not an OSError) is retried once before it counts. A refused token or a protocol
    # error is the server's real answer and is not.
    for attempt in (1, 2):
        try:
            stats = _mcp_stats(opener, url, token)
            break
        except McpProbeError as e:
            return {**row, "status": "FAIL", "note": str(e)}
        except (OSError, http.client.HTTPException) as e:  # URLError is an OSError
            if attempt == 1:
                time.sleep(MCP_PROBE_RETRY_SECONDS)
                continue
            reason = getattr(e, "reason", None) or f"{type(e).__name__}: {e}"
            return {**row, "status": "FAIL", "note": f"no answer from {url}: {reason}"}
        except ValueError as e:
            return {**row, "status": "FAIL", "note": f"no answer from {url}: {e}"}
    age = stats.get("age_hours")
    row.update(age_hours=age, embed_backend=stats.get("embed_backend"))
    try:
        limit = timedelta(hours=float(os.environ.get("BRAIN_MCP_PROBE_MAX_AGE_HOURS", "")))
    except ValueError:
        limit = MCP_PROBE_MAX_AGE
    if not isinstance(age, int | float):
        return {**row, "status": "STALE", "note": "stats reports no sync yet"}
    if timedelta(hours=age) > limit:
        return {**row, "status": "STALE", "note": f"it answers on data {age:.1f} h old"}
    return {
        **row,
        "status": "OK",
        "note": f"data {age:.1f} h old, query embeddings via {row['embed_backend']}",
    }


def run_mcp_probe(ping=False, url=None, token_file=None, opener=None) -> int:
    """The hourly probe: one line on stdout and, with --hc-ping, a ping to its own check.

    It exits 0 whatever it finds, like sb-auth-watch: the ping carries the finding and
    the exit status only says whether the probe ran. Where nothing is configured to
    probe, it fails, since the unit that runs it exists to probe.
    """
    r = check_mcp_stats(url, token_file, opener)
    status = "FAIL" if r["status"] == "N/A" else r["status"]
    line = f"MCP stats: {status} ({r['note']})"
    print(line)
    if ping:
        slug = os.environ.get("BRAIN_MCP_PROBE_SLUG") or MCP_PROBE_SLUG
        ping_freshness(status == "OK", line, slug=slug, create=True)
    return 0


def send_email(html_body, issues):
    """Send via outlook-cli (--html takes a file path). Requires HEALTH_EMAIL_TO."""
    import tempfile

    recipient = os.environ.get("HEALTH_EMAIL_TO")
    if not recipient:
        print("HEALTH_EMAIL_TO not set — skipping email.", file=sys.stderr)
        return False

    status = "healthy" if not issues else f"{len(issues)} issues"
    subject = f"second brain health — {datetime.now().strftime('%Y-%m-%d')} — {status}"

    tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".html", prefix="sb-health-", delete=False)
    try:
        tmp.write(html_body)
        tmp.close()

        env = os.environ.copy()
        # outlook-cli is a Node tool; if fnm manages Node, add its latest bin to PATH.
        fnm_versions = Path.home() / ".local/share/fnm/node-versions"
        if fnm_versions.is_dir():
            node_bins = sorted(fnm_versions.glob("*/installation/bin"))
            if node_bins:
                env["PATH"] = f"{node_bins[-1]}:{env.get('PATH', '')}"

        result = subprocess.run(
            [
                "outlook-cli",
                "send-mail",
                "--to",
                recipient,
                "--subject",
                subject,
                "--html",
                tmp.name,
                "--send-now",
                "--no-open",
                "--no-cc-self",
                "--no-signature",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        if result.returncode != 0:
            print(f"outlook-cli stderr: {result.stderr[:200]}", file=sys.stderr)
        return result.returncode == 0
    except Exception as e:
        print(f"Email send failed: {e}", file=sys.stderr)
        return False
    finally:
        os.unlink(tmp.name)


def main():
    parser = argparse.ArgumentParser(description="Second Brain health check")
    parser.add_argument("--email", action="store_true", help="Send report via email")
    parser.add_argument(
        "--email-if-issues",
        action="store_true",
        help="Send report via email only when unresolved issues remain (quiet on healthy runs)",
    )
    parser.add_argument("--fix", action="store_true", help="Auto-fix detected issues")
    parser.add_argument(
        "--hc-ping",
        action="store_true",
        help=(
            "Report data freshness to Healthchecks (needs HC_PING_URL). Off by default "
            "so an ad-hoc manual run cannot reset the dead-man's switch."
        ),
    )
    parser.add_argument(
        "--mcp-probe",
        action="store_true",
        help=(
            "Only ask the HTTP MCP server for stats, for an hourly timer; with --hc-ping "
            "the result goes to its own check (BRAIN_MCP_PROBE_SLUG, default sb-mcp-stats)."
        ),
    )
    args = parser.parse_args()

    if args.mcp_probe:
        sys.exit(run_mcp_probe(ping=args.hc_ping))

    db = get_db()
    if not db:
        print("ERROR: Database not found", file=sys.stderr)
        sys.exit(1)

    # Pin the observation instant before reading a single row, so every age in
    # this report is measured from the same point and none of them is measured
    # from a moment the corpus could not possibly know about.
    global CORPUS_LAG
    CORPUS_LAG = corpus_lag()

    checks = [
        check_emails(db),
        check_teams(db),
        check_attachments(db),
        check_attachment_lag(db),
        check_files_on_disk(db),
        check_images(db),
        check_calendar(db),
        check_conversations(db),
        check_embeddings(db),
        # Its own connection, as the MCP tools open one; it also loads the whole index.
        check_golden_query(),
        check_documents(db),
        check_meetings(db),
        check_whatsapp(db),
        check_news(db),
        check_sharepoint(db),
        check_sharepoint_token(),
        check_llm_spend(db),
        check_backups(),
        check_restic(),
        check_mail_loss(),
        check_job_runs(db),
    ]
    db.close()

    jobs = check_jobs()
    # Beside the units: sb-mcp reads "active" while it answers nothing. Not on a Mac replica,
    # whose job list is launchd's and would take this line for a job that stayed.
    if not IS_MACOS or mac_producer():
        mcp = check_mcp_stats()
        if mcp["status"] != "N/A":
            jobs["mcp-stats"] = {
                "desc": "MCP server answers stats",
                "status": "OK" if mcp["status"] == "OK" else f"{mcp['status']}({mcp['note']})",
            }
    logs = check_sync_logs()
    sentinels = check_sentinels()
    wrappers = check_wrapper_drift()
    auth = check_auth()
    recent = check_recent_runs({} if IS_MACOS else systemd_units())

    # Detect fixable issues
    fixable = []
    for name, info in sentinels.items():
        if info.get("present"):
            fixable.append({"type": "sentinel", "name": name})
    for label, info in jobs.items():
        if "FAIL" in str(info.get("status", "")):
            fixable.append({"type": "job_failed", "label": label})
    # Stale-data backstop: if emails went stale, kick the loader so the next run
    # drains staging. The hourly sync now loads every hour, so this should rarely
    # fire — it's defense-in-depth for when the hourly load is skipped/failing.
    for c in checks:
        if c.get("loader_stale") and c.get("name") == "Emails":
            fixable.append(
                {
                    "type": "stale_data",
                    "name": c["name"],
                    "label": LOADER_JOB,
                }
            )

    fix_actions = auto_fix(fixable) if args.fix else []

    text_report, issues = build_report(
        checks, jobs, logs, sentinels, fix_actions, wrappers, auth=auth, recent=recent
    )
    print(text_report)

    # Before the email, not after: a send_email failure exits 1, and the ping is
    # the dead-man's switch for the data, not for the mail.
    if args.hc_ping:
        ping_freshness(*freshness_verdict(checks, sentinels))

    if args.email or (args.email_if_issues and issues):
        html = build_html(text_report, issues)
        ok = send_email(html, issues)
        if ok:
            print("\nEmail sent successfully.")
        else:
            print("\nEmail send FAILED.", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
