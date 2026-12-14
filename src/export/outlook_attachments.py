"""
Per-message attachment dispatch.

For each attachment in a message:
  - FileAttachment (incl. inline) → outlook-cli download-attachments
  - ItemAttachment (.eml) → SKIP (per spec decision)
  - ReferenceAttachment → sharepoint_fetcher
"""

import logging
import mimetypes
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from src.export.outlook_cli import OutlookCliError, run_outlook_cli
from src.export.sharepoint_fetcher import (
    fetch_sharepoint_link,
    record_link_in_db,
)
from src.extract.attachment_extractors import sniff_mime_type
from src.message_names import dir_names, message_id_of, safe_name
from src.store.file_hashes import sha256_of_file

logger = logging.getLogger(__name__)

FILE_ATTACHMENT = "#Microsoft.OutlookServices.FileAttachment"
ITEM_ATTACHMENT = "#Microsoft.OutlookServices.ItemAttachment"
REFERENCE_ATTACHMENT = "#Microsoft.OutlookServices.ReferenceAttachment"

# How long a downloaded directory may sit without its email before we stop
# calling it a wait. Attachments are downloaded post-commit, so the real gap is
# seconds, and the nightly bulk pass closes anything the hourly window skipped.
# A week is pure headroom over both.
ORPHAN_GRACE_DAYS = 7

# sync_metadata row: when the last complete hourly scan of the attachments tree began, in
# nanoseconds since the epoch (register_new_downloads).
SCAN_STAMP_KEY = "attachment_scan_started_ns"

# A directory last written this long before that scan began is scanned again, so neither a
# file system that keeps mtimes to the second nor a small clock step can hide one.
SCAN_SLACK_NS = 600 * 10**9


def is_abandoned_orphan(msg_dir: Path, grace_days: float = ORPHAN_GRACE_DAYS, now=None) -> bool:
    """True when a directory with no email row will never get one.

    Aged on the directory's own mtime, which `outlook-cli` last touched when it
    wrote the files, i.e. while the message still lived at that id. There is no
    cheaper signal: asking Graph costs a round trip per directory and answers
    404 for both halves of the split anyway.
    """
    try:
        mtime = msg_dir.stat().st_mtime
    except OSError:
        return False
    return ((now if now is not None else time.time()) - mtime) > grace_days * 86400


@dataclass
class AttachmentDispatchResult:
    message_id: str
    saved_files: list[str] = field(default_factory=list)
    skipped_item_attachments: list[str] = field(default_factory=list)
    fetched_sharepoint_files: list[str] = field(default_factory=list)
    failed_sharepoint_urls: list[tuple[str, str]] = field(default_factory=list)  # (url, reason)


def process_message_attachments(
    message: dict,
    base_dir: Path,
    db_conn=None,
) -> AttachmentDispatchResult:
    """
    Process all attachments for a single message.

    base_dir is the directory under which per-message dirs are created.
    db_conn is optional — required only for SharePoint link recording.
    """
    msg_id = message["Id"]
    attachments = message.get("Attachments", [])
    result = AttachmentDispatchResult(message_id=msg_id)

    if not attachments:
        return result

    msg_dir = base_dir / safe_name(msg_id)
    sharepoint_dir = msg_dir / "sharepoint"

    # Bucket by type
    has_file_attach = any(a["@odata.type"] == FILE_ATTACHMENT for a in attachments)
    has_inline = any(
        a["@odata.type"] == FILE_ATTACHMENT and a.get("IsInline", False) for a in attachments
    )

    # Step 1: dispatch all FileAttachments in one CLI call
    if has_file_attach:
        msg_dir.mkdir(parents=True, exist_ok=True)
        args = ["download-attachments", msg_id, "--out", str(msg_dir)]
        if has_inline:
            args.append("--include-inline")
        try:
            raw = run_outlook_cli(args)
            for s in raw.get("saved", []):
                result.saved_files.append(s["path"])
        except OutlookCliError as e:
            logger.error("download-attachments failed for msg %s: %s", msg_id, e)

    # Step 2: process ItemAttachments (skip per spec)
    for a in attachments:
        if a["@odata.type"] == ITEM_ATTACHMENT:
            result.skipped_item_attachments.append(a.get("Name", a["Id"]))

    # Step 3: process ReferenceAttachments
    ref_attachments = [a for a in attachments if a["@odata.type"] == REFERENCE_ATTACHMENT]
    if ref_attachments:
        sharepoint_dir.mkdir(parents=True, exist_ok=True)
    for a in ref_attachments:
        url = a.get("SourceUrl") or a.get("Url") or a.get("Name")
        if not url or not url.startswith(("http://", "https://")):
            logger.warning("ReferenceAttachment %s has no URL, skipping", a.get("Id"))
            continue
        sp_result = fetch_sharepoint_link(url, sharepoint_dir)
        if db_conn:
            record_link_in_db(
                db_conn,
                url=url,
                message_id=msg_id,
                status=sp_result.status,
                fetched_path=str(sp_result.local_path) if sp_result.local_path else None,
                file_name=sp_result.file_name,
                file_size=sp_result.file_size,
            )
        if sp_result.status == "ok" and sp_result.file_name:
            result.fetched_sharepoint_files.append(sp_result.file_name)
        else:
            result.failed_sharepoint_urls.append((url, sp_result.status))

    return result


def register_downloaded_attachments(
    conn,
    base_dir: Path,
    limit: int | None = None,
    now: str | None = None,
    since: str | None = None,
    grace_days: float = ORPHAN_GRACE_DAYS,
    only: Iterable[str] | None = None,
) -> dict:
    """Record `attachments` rows for files outlook-cli has already downloaded.

    Downloading and recording are separate halves, and only the download half
    was ever built for the outlook-cli path — `download_attachments_for_messages`
    writes binaries to the message's directory (src/message_names.py) and returns.
    The recording half lived exclusively in the Apple Mail exporter (since removed), which drove
    Mail.app over AppleScript and was skipped off macOS. So the VPS accumulated
    7,387 files
    that no downstream stage could see, because every one of them reads the
    table rather than the disk.

    Idempotent and platform-independent: it diffs the tree against the table, so
    it doubles as the backfill for everything already downloaded. Runs hourly
    against a large tree, hence the single up-front query for what is already
    known rather than a lookup per file.

    `limit` caps rows registered per call.

    `since` restricts registration to mail received at or after that timestamp,
    which is how the incremental and bulk callers are kept apart. The hourly
    sync runs under TimeoutStartSec=600 and is sized for the handful of emails
    that arrived in the last hour; asking it to also carry the backfill is what
    made every scheduled run overrun and get SIGTERMed. It therefore passes a
    recent `since`, while the nightly job (TimeoutStartSec=1h) passes none and
    drains everything. Skipping for the window does not consume the directory —
    the bulk pass still finds it.

    `deferred` counts directories whose email may yet arrive; `abandoned` counts
    those past `grace_days`, whose message id M365 no longer serves. Keeping them
    apart is what lets the health check report an actionable backlog instead of a
    WARN that can never clear. Neither is a refusal: an aged directory still
    registers the moment its email shows up.

    `only` names the messages, or their directories, to scan, and None scans every one (see
    register_new_downloads). `limited` says the limit stopped the pass with files left.
    """
    stamp = now or datetime.now().isoformat()
    base_dir = Path(base_dir)
    stats: dict = {
        "scanned": 0,
        "registered": 0,
        "deferred": 0,
        "abandoned": 0,
        "ids": [],
        "limited": False,
    }

    if not base_dir.is_dir():
        return stats

    # Keyed by (message_id, filename), matching the table's own dedup identity:
    # a message can gain another attachment on a later pass, so skipping whole
    # directories on "message already seen" would miss it permanently.
    #
    # message_id is stringified on BOTH sides because the corpus holds two eras:
    # Apple Mail wrote INTEGER ids (50,270 emails), outlook-cli writes text ones,
    # and a directory name is always a string. Normalising only the email lookup
    # below would re-register the 29,957 files the macOS exporter already
    # recorded and re-bill Phase 2 for each; normalising only here would keep
    # deferring them. Genuinely missing: 31.
    known = {
        (str(mid), name)
        for mid, name in conn.execute("SELECT message_id, filename FROM attachments")
    }
    # Values keep the email's OWN message_id, not the directory name: writing
    # '1000' beside an existing integer 1000 would break every join on the
    # column, since SQLite does not equate the two.
    if since:
        rows = conn.execute("SELECT message_id, id FROM emails WHERE date_received >= ?", (since,))
    else:
        rows = conn.execute("SELECT message_id, id FROM emails")
    emails = {str(mid): (mid, eid) for mid, eid in rows}
    aliases = _aliases(conn, since)

    if only is None:
        msg_dirs = sorted(base_dir.iterdir())
    else:
        # Directory names only: a name that is a path would reach outside the tree.
        msg_dirs = sorted(
            {base_dir / d for n in only if n and Path(n).name == n for d in dir_names(n)}
        )
    for msg_dir in msg_dirs:
        if not msg_dir.is_dir():
            continue
        stats["scanned"] += 1
        message_id = message_id_of(msg_dir.name)

        # A directory named by a copy's Graph id (a move to Archive mints one)
        # belongs to the email the loader kept, under that email's own message_id:
        # what the email already has is known by the same (message_id, filename).
        found = emails.get(message_id)
        via_alias = found is None and message_id in aliases
        if via_alias:
            found = aliases[message_id]
        key = str(found[0]) if found is not None else message_id
        files = [f for f in sorted(msg_dir.iterdir()) if f.is_file() and (key, f.name) not in known]
        if not files:
            continue

        # Attachments are downloaded post-commit, but a batch can still be in
        # flight. Recording email_id NULL would orphan the row for good: the
        # image and text pipelines JOIN emails, so it would never be picked up
        # even once the email lands. Leave it on disk for a later pass instead.
        if found is None:
            # Only the unwindowed pass may abandon. Under `since` the email map
            # holds just the hourly window, so a loaded-but-older email is
            # indistinguishable from one that never existed, and condemning on
            # that view would write off the backlog the nightly pass exists for.
            aged = since is None and is_abandoned_orphan(msg_dir, grace_days)
            stats["abandoned" if aged else "deferred"] += 1
            continue
        stored_message_id, email_id = found
        # The copy's files are the email's own under the same names, known above;
        # one under another name is known by its content.
        held = (
            {
                sha
                for (sha,) in conn.execute(
                    "SELECT sha256 FROM attachments WHERE email_id = ? AND sha256 IS NOT NULL",
                    (email_id,),
                )
            }
            if via_alias
            else set()
        )

        for f in files:
            if limit is not None and stats["registered"] >= limit:
                conn.commit()
                stats["limited"] = True
                return stats
            sha256 = sha256_of_file(f)
            if via_alias and sha256 in held:
                continue
            cur = conn.execute(
                """INSERT INTO attachments
                   (email_id, message_id, filename, mime_type, file_size, file_path,
                    is_inline, exported_at, sha256)
                   VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                (
                    email_id,
                    stored_message_id,
                    f.name,
                    # The name first, then the bytes: an extensionless
                    # Outlook part recorded as octet-stream is skipped by the
                    # text extractor and never selected by the image backfill.
                    mimetypes.guess_type(f.name)[0]
                    or sniff_mime_type(str(f))
                    or "application/octet-stream",
                    f.stat().st_size,
                    str(f),
                    stamp,
                    # Recorded now because the file will not stay: the sweep deletes
                    # it once its content is stored (src/store/file_sweep.py).
                    sha256,
                ),
            )
            stats["registered"] += 1
            stats["ids"].append(cur.lastrowid)
            # Another directory of the same message later in this pass finds it.
            known.add((key, f.name))
            held.add(sha256)

    conn.commit()
    return stats


def changed_message_dirs(base_dir: Path, since_ns: int) -> set[str]:
    """Names of the message directories under `base_dir` last written at or after
    `since_ns`. Writing or removing a file in a directory changes its mtime, so these are
    the directories that may hold a file no scan has seen. One directory listing, and one
    stat per entry: no directory is opened."""
    names: set[str] = set()
    try:
        entries = os.scandir(base_dir)
    except OSError:
        return names
    with entries:
        for entry in entries:
            try:
                if entry.is_dir() and entry.stat().st_mtime_ns >= since_ns:
                    names.add(entry.name)
            except OSError:
                continue
    return names


def register_new_downloads(
    conn,
    base_dir: Path,
    loaded_message_ids: Iterable[str] = (),
    *,
    limit: int | None = None,
    since: str | None = None,
) -> dict:
    """The hourly sync's registration: register_downloaded_attachments over the message
    directories written since the last complete scan began, and the directories of
    `loaded_message_ids`, the mail this run loaded (downloaded before its email loaded, one
    was passed over then as awaiting it).

    It listed every directory and every file in each, 8,970 directories to register the
    attachments of one email on 2026-10-10. The first scan, with no stamp, still takes them
    all. A scan the limit cut short keeps the stamp it found, so the next run takes the same
    directories again; a complete one records when it began. What a scan passes over, the
    nightly `register-attachments` registers: it walks every directory.
    """
    began = time.time_ns()
    row = conn.execute(
        "SELECT value FROM sync_metadata WHERE key = ?", (SCAN_STAMP_KEY,)
    ).fetchone()
    try:
        last = int(row[0]) if row else None
    except (TypeError, ValueError):
        last = None
    only = None
    if last is not None:
        only = changed_message_dirs(Path(base_dir), last - SCAN_SLACK_NS)
        only |= {str(message_id) for message_id in loaded_message_ids}
    stats = register_downloaded_attachments(conn, base_dir, limit=limit, since=since, only=only)
    if not stats.get("limited"):
        conn.execute(
            "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES (?, ?)",
            (SCAN_STAMP_KEY, str(began)),
        )
        conn.commit()
    return stats


def _aliases(conn, since: str | None) -> dict[str, tuple]:
    """Graph id of a copy -> (the stored email's own message_id, its id), from the
    aliases the loader records (src/store/loader.py), within the same window as the
    emails themselves."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'email_aliases'"
    ).fetchone():
        return {}  # a store from before v30
    sql = (
        "SELECT a.message_id, e.message_id, e.id FROM email_aliases a"
        " JOIN emails e ON e.id = a.email_id"
    )
    rows = (
        conn.execute(sql + " WHERE e.date_received >= ?", (since,)) if since else conn.execute(sql)
    )
    return {str(alias): (mid, eid) for alias, mid, eid in rows}
