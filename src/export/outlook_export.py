"""
Hourly Outlook ingestion entry point.

Replaced the Apple Mail exporter (since removed) for the live ingestion
path. Forward-only: historical data stays in the existing DB untouched.
"""

import logging
import re
import sqlite3
import subprocess
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from pathlib import Path

from src.config import ATTACHMENTS_DIR, DATA_ROOT, DEFAULT_DB, REPO_ROOT
from src.export.outlook_cli import (
    OutlookCliAuthRequired,
    OutlookCliError,
    run_outlook_cli,
)
from src.export.state import (
    OutlookSyncState,
    load_outlook_sync_state,
    save_outlook_sync_state,
    write_json_atomic,
)
from src.message_names import safe_name

logger = logging.getLogger(__name__)

DEFAULT_SELECT_FIELDS = (
    "Id,Subject,From,ToRecipients,CcRecipients,ReceivedDateTime,"
    "HasAttachments,IsRead,WebLink,ConversationId,InternetMessageId"
)

# A listed message whose get-mail fails is fetched again by its id on later runs
# (the cursor has moved past it), at most this many runs. Only a run in which some
# get-mail succeeded counts one, so an outage uses up no attempts. A run takes on
# at most FETCH_RETRIES_PER_RUN of them, and the last FETCH_GAVE_UP_KEPT given up
# stay in the cursor file; `mail-reconcile` lists whatever is still missing.
FETCH_MAX_ATTEMPTS = 5
FETCH_RETRIES_PER_RUN = 50
FETCH_GAVE_UP_KEPT = 200

# The cursor is the newest ReceivedDateTime a run has seen. A message that turns
# visible after a newer one was listed (held by a scanner, released from
# quarantine) sits below it and was never listed again. Each run lists from this
# far before the cursor and skips, before any get-mail, what is already held.
CURSOR_OVERLAP = timedelta(hours=6)


def parse_received_dt(iso: str) -> datetime:
    """Outlook returns ISO timestamps with Z suffix. Normalize for comparison."""
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _listing_start(cursor: str, overlap: timedelta) -> str:
    """Where a listing starts: `overlap` before the cursor, in UTC with a Z.

    A cursor that is not an ISO time is passed through as it is, as it always was.
    """
    if not overlap:
        return cursor
    try:
        start = parse_received_dt(cursor)
    except ValueError:
        logger.warning("cursor %r is not an ISO time; listing from it with no overlap", cursor)
        return cursor
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    return (start - overlap).astimezone(UTC).isoformat().replace("+00:00", "Z")


def list_new_messages(
    state: OutlookSyncState,
    folder: str = "Inbox",
    max_results: int = 10000,
    select: str = DEFAULT_SELECT_FIELDS,
    allow_bootstrap: bool = False,
    overlap: timedelta = timedelta(0),
) -> list[dict]:
    """
    Fetch all message metadata received since the cursor in `state`, from
    `overlap` before it (run_hourly_sync passes CURSOR_OVERLAP).

    Bootstrap (no cursor) is gated by `allow_bootstrap` because silent partial
    sync is a footgun: a missing/corrupt state file would otherwise silently
    discard everything older than the most-recent 100 messages. Caller must
    explicitly opt in.
    """
    args = ["list-mail", "--folder", folder, "--select", select]
    if state.last_seen_received_at:
        since = _listing_start(state.last_seen_received_at, overlap)
        args.extend(["--since", since, "--all", "--max", str(max_results)])
    else:
        if not allow_bootstrap:
            raise BootstrapRequired(
                f"No sync cursor for folder={folder!r} and --bootstrap not passed. "
                "Refusing to silently fetch only the most-recent 100 messages."
            )
        args.extend(["--top", "100"])
        logger.warning(
            "Bootstrapping folder=%s: fetching top 100 most recent. "
            "All older messages are intentionally outside this sync; backfill separately if needed.",
            folder,
        )
    return run_outlook_cli(args)


class BootstrapRequired(RuntimeError):
    """Raised when no cursor exists and --bootstrap was not passed."""


class TruncatedRunWarning(RuntimeError):
    """Raised when a run hits max_results — silent advance would lose data."""


class CursorFolderMismatch(RuntimeError):
    """Raised when the cursor file was saved by a run over another folder."""


def get_one_message_body(message_id: str, body_mode: str = "html") -> dict | None:
    """Fetch a single message's full body via outlook-cli get-mail.

    Returns None (logged) when the response can't be parsed or is missing the
    fields the sync relies on, or when the call fails for this message alone (an
    upstream error such as a 404 or a throttle, or a timeout). A single bad
    message must not crash the whole run, or it wedges the cursor and the mailbox
    goes stale; run_hourly_sync records it and fetches it again on a later run.
    OutlookCliAuthRequired is left to propagate (the batch aborts on auth loss).
    """
    try:
        msg = run_outlook_cli(["get-mail", message_id, "--body", body_mode])
    except ValueError as e:  # json.JSONDecodeError is a ValueError subclass
        logger.warning("get-mail unparseable for %s — skipping: %s", message_id, e)
        return None
    except OutlookCliAuthRequired:
        raise
    except (OutlookCliError, subprocess.TimeoutExpired) as e:
        logger.warning("get-mail failed for %s: %s", message_id, e)
        return None
    if not isinstance(msg, dict) or not msg.get("Id") or not msg.get("ReceivedDateTime"):
        keys = list(msg)[:6] if isinstance(msg, dict) else type(msg).__name__
        logger.warning(
            "get-mail returned incomplete message for %s — skipping (got=%s)",
            message_id,
            keys,
        )
        return None
    return msg


def fetch_bodies_concurrent(
    message_ids: list[str],
    concurrency: int = 5,
    body_mode: str = "html",
) -> Iterator[dict | None]:
    """
    Fetch full bodies for a batch of message Ids in parallel.

    Yields each message dict as it becomes available. On
    OutlookCliAuthRequired, aborts the whole batch (token expired
    mid-stream — caller should restart on next sync interval).
    """
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = {pool.submit(get_one_message_body, mid, body_mode): mid for mid in message_ids}
        try:
            for fut in as_completed(futures):
                yield fut.result()
        except OutlookCliAuthRequired:
            pool.shutdown(wait=False, cancel_futures=True)
            raise


def _outlook_to_staging_email(msg: dict, folder: str) -> dict:
    """
    Transform an Outlook v2.0 REST Message into the staging-batch email
    shape that the existing LLM extractor + loader read. The shape is:
    {
        message_id, date_received, subject, sender,
        to_recipients, cc_recipients, mailbox_name, content
    }
    where sender/to_recipients/cc_recipients are dicts with name/address.
    """
    from_field = msg.get("From", {}).get("EmailAddress", {})
    sender = {
        "name": from_field.get("Name", ""),
        "address": from_field.get("Address", ""),
    }
    to_recipients = [
        {
            "name": r.get("EmailAddress", {}).get("Name", ""),
            "address": r.get("EmailAddress", {}).get("Address", ""),
        }
        for r in msg.get("ToRecipients", []) or []
    ]
    cc_recipients = [
        {
            "name": r.get("EmailAddress", {}).get("Name", ""),
            "address": r.get("EmailAddress", {}).get("Address", ""),
        }
        for r in msg.get("CcRecipients", []) or []
    ]
    body = msg.get("Body", {}) or {}
    return {
        "message_id": msg.get("Id", ""),
        "date_received": msg.get("ReceivedDateTime", ""),
        "subject": msg.get("Subject", ""),
        "sender": sender,
        "to_recipients": to_recipients,
        "cc_recipients": cc_recipients,
        "mailbox_name": folder,
        "content": body.get("Content", ""),
        "conversation_id": msg.get("ConversationId"),
        "internet_message_id": msg.get("InternetMessageId"),
        "web_link": msg.get("WebLink"),
        "has_attachments": msg.get("HasAttachments", False),
    }


def _next_outlook_batch_number(staging_dir: Path) -> int:
    """
    Pick the next batch-NNNNN number, starting at 50000 to leave a wide
    margin above the Apple Mail exporter's batches (which were <10000 in practice).
    """
    OUTLOOK_BATCH_FLOOR = 50000
    existing = [p.name for p in staging_dir.glob("batch-*.json")]
    max_existing = OUTLOOK_BATCH_FLOOR - 1
    for name in existing:
        try:
            n = int(name.removeprefix("batch-").removesuffix(".json"))
            if n >= OUTLOOK_BATCH_FLOOR and n > max_existing:
                max_existing = n
        except ValueError:
            continue
    return max_existing + 1


def commit_messages_to_db(messages: list[dict], folder: str = "Inbox") -> Path:
    """
    Write messages as a staging batch the existing LLM extractor + loader
    will pick up via its sorted glob over data/staging/batch-*.json.

    Outlook fields are mapped to the Apple Mail exporter's staging shape so the
    downstream pipeline doesn't need to learn a new format.
    """
    # Under DATA_ROOT, where extraction reads: built from the repository, it
    # missed a data home moved with BRAIN_DATA_DIR.
    staging_dir = DATA_ROOT / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)

    batch_number = _next_outlook_batch_number(staging_dir)
    batch_file = staging_dir / f"batch-{batch_number:05d}.json"

    batch_data = {
        "batch_number": batch_number,
        "exported_at": datetime.now(UTC).isoformat(),
        "source": "outlook-cli",
        "folder": folder,
        "emails": [_outlook_to_staging_email(m, folder) for m in messages],
    }
    write_json_atomic(batch_file, batch_data, redact=True)
    logger.info("Wrote %d messages to %s", len(messages), batch_file)
    return batch_file


def download_attachments_for_messages(
    messages: list[dict],
    base_dir: Path | None = None,
    include_inline: bool = True,
) -> dict:
    """
    For each message with HasAttachments=True, download the file payloads
    via `outlook-cli download-attachments` into each one's directory under
    base_dir (src/message_names.py).

    Returns a summary dict: {scanned, downloaded_messages, failed_messages,
    timed_out}, the last the ids whose download ran out of time. Failures are
    logged but do NOT raise — attachment availability is best-effort, not part of
    the cursor-advance contract.
    """
    if base_dir is None:
        base_dir = ATTACHMENTS_DIR
    base_dir.mkdir(parents=True, exist_ok=True)

    targets = [m for m in messages if m.get("HasAttachments")]
    downloaded = 0
    failed = 0
    timed_out: list[str] = []
    for msg in targets:
        msg_id = msg.get("Id")
        if not msg_id:
            continue
        msg_dir = base_dir / safe_name(msg_id)
        msg_dir.mkdir(parents=True, exist_ok=True)
        # --overwrite because list-mail's --since is inclusive: the cursor's
        # own message is re-listed every run, and without it outlook-cli
        # refused the first file it had already saved (IO_WRITE_EEXIST), which
        # was 99.7% of the logged failures and kept a download that died
        # part-way from ever finishing. outlook-cli writes each file to a temp
        # name and renames it into place, and the registrar keys on
        # (message_id, filename), so a rewrite neither tears nor re-registers.
        args = ["download-attachments", msg_id, "--out", str(msg_dir), "--overwrite"]
        if include_inline:
            args.append("--include-inline")
        try:
            run_outlook_cli(args)
            downloaded += 1
        except OutlookCliAuthRequired:
            # Bubble up — caller decides whether to abort the whole sync.
            raise
        except OutlookCliError as e:
            logger.warning("download-attachments failed for %s: %s", msg_id, e)
            failed += 1
        except subprocess.TimeoutExpired as e:
            # One slow download must not end the run. Uncaught, it skipped the
            # cursor save, so the folder re-listed a growing window every run and
            # never got past this message. The caller owes it a retry instead.
            logger.warning("download-attachments timed out for %s after %ss", msg_id, e.timeout)
            failed += 1
            timed_out.append(msg_id)
    return {
        "scanned": len(targets),
        "downloaded_messages": downloaded,
        "failed_messages": failed,
        "timed_out": timed_out,
    }


def run_hourly_sync(
    state_path: Path,
    folder: str = "Inbox",
    max_results: int = 10000,
    concurrency: int = 5,
    fetch_attachments: bool = True,
    allow_bootstrap: bool = False,
    db_path: Path | None = None,
    staging_dir: Path | None = None,
) -> dict:
    """
    Top-level entry. Idempotent: state cursor only advances after DB commit.
    Returns a summary dict for logging.

    `db_path` and `staging_dir` are where the store and the staging batches are
    read, to skip what they already hold (default: the data home's).
    """
    state = load_outlook_sync_state(state_path)
    # Refused before anything is saved, so the other folder's cursor survives.
    # Sharing one file let a Sent Items run list from the Inbox cursor and then
    # move it to its own newest mail, and the next Inbox run skipped everything
    # in between. A cursor from before the field existed adopts this folder.
    if state.folder is not None and state.folder != folder:
        raise CursorFolderMismatch(
            f"{state_path} holds the cursor for folder={state.folder!r}, not {folder!r}. "
            "Refusing to share one cursor between folders: pass a --state-path of its own."
        )
    state.folder = folder
    state.last_sync_started_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    try:
        # 1. Pre-flight auth check
        run_outlook_cli(["auth-check"])

        # 2. List new metadata, from CURSOR_OVERLAP before the cursor
        summaries = list_new_messages(
            state,
            folder=folder,
            max_results=max_results,
            allow_bootstrap=allow_bootstrap,
            overlap=CURSOR_OVERLAP,
        )

        # 2b. Saturation check — if we hit the cap, the cursor would skip past
        # any messages we didn't fetch. Refuse to advance and let the user
        # rerun with a bigger cap or a backfill strategy.
        if len(summaries) >= max_results:
            raise TruncatedRunWarning(
                f"folder={folder!r}: list-mail returned exactly --max ({max_results}) messages. "
                "Cannot safely advance cursor — older messages would be silently lost. "
                "Re-run with --max larger than the actual backlog, or backfill explicitly."
            )
        listed = {s["Id"] for s in summaries}
        # 2c. The overlap lists again what earlier runs took: skip what the store
        # or a staging batch already holds, before any get-mail. A message owed a
        # retry is fetched all the same (its attachments may still be owed).
        held = _held_ids(
            listed - set(state.fetch_retries),
            db_path or DEFAULT_DB,
            staging_dir or DATA_ROOT / "staging",
        )
        to_fetch = [s for s in summaries if s["Id"] not in held]
        if held:
            logger.info("%s: %d listed messages already held, not fetched again", folder, len(held))
        # 2d. Older than the email forget floor (issue 286): forgotten, never fetched again.
        from src.store import forget_floor

        email_floor = forget_floor.floor_at(db_path or DEFAULT_DB, "email")
        kept = [
            s
            for s in to_fetch
            if not forget_floor.refuse("email", email_floor, s.get("ReceivedDateTime"))
        ]
        below_floor = len(to_fetch) - len(kept)
        to_fetch = kept
        if below_floor:
            logger.info(
                "%s: %d listed messages older than the forget floor, not fetched",
                folder,
                below_floor,
            )
        retry_ids = [i for i in state.fetch_retries if i not in listed][:FETCH_RETRIES_PER_RUN]
        if not to_fetch and not retry_ids:
            _advance_cursor(state, summaries)
            state.last_sync_completed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            state.messages_in_last_run = 0
            state.consecutive_failures = 0
            save_outlook_sync_state(state_path, state)
            return {
                "messages": 0,
                "skipped": len(held),
                "below_floor": below_floor,
                "status": "ok",
            }

        # 3. Fetch full bodies concurrently, with the messages earlier runs could
        # not fetch. A failure comes back as None (logged): one bad message must
        # not crash the run, or the cursor wedges and the whole mailbox goes stale.
        # It is recorded instead, and fetched by its id on a later run.
        ids = [m["Id"] for m in to_fetch] + retry_ids
        full_messages = [
            m for m in fetch_bodies_concurrent(ids, concurrency=concurrency) if m is not None
        ]
        fetched = {m["Id"] for m in full_messages}
        failed = [i for i in ids if i not in fetched]
        if failed:
            logger.warning(
                "%s: %d/%d get-mail calls failed; recorded to fetch again on a later run",
                folder,
                len(failed),
                len(ids),
            )

        # 4. Commit to DB (staging). Skip when everything in the window was dropped.
        if full_messages:
            commit_messages_to_db(full_messages, folder=folder)

        # 4b. Download attachments for messages that have them.
        # This is post-commit because attachment availability is best-effort —
        # if it fails, we still want the bodies in staging. A download that ran
        # out of time owes its message a retry, counted like a failed get-mail, so
        # a later run downloads it again until FETCH_MAX_ATTEMPTS gives up on it.
        attachment_summary: dict = {
            "scanned": 0,
            "downloaded_messages": 0,
            "failed_messages": 0,
            "timed_out": [],
        }
        if fetch_attachments and full_messages:
            try:
                attachment_summary = download_attachments_for_messages(full_messages)
            except BaseException:
                # Auth died mid-attachment-fetch, or worse. Cursor hasn't advanced
                # yet, so re-raise and let the caller record the failure. The
                # bodies are staged, though, and the held check skips staged mail:
                # owe each a retry, uncounted, or its attachments never come.
                owed = [m["Id"] for m in full_messages if m.get("HasAttachments")]
                _note_fetch_failures(
                    state, to_fetch, fetched - set(owed), [*failed, *owed], counted=False
                )
                raise
        timed_out = list(attachment_summary.get("timed_out") or [])
        # Once staged: a run that fails before this leaves the record as it was.
        _note_fetch_failures(
            state,
            to_fetch,
            fetched - set(timed_out),
            [*failed, *timed_out],
            counted=bool(full_messages),
        )

        # 5. Update state cursor — advance over the full SEEN window (summaries
        # always carry ReceivedDateTime), not just the bodies we fetched, so a
        # failed message can't wedge the cursor and stall the mailbox: it is in
        # state.fetch_retries. A run that only fetched retries leaves it alone.
        _advance_cursor(state, summaries)
        state.messages_in_last_run = len(full_messages)
        state.last_sync_completed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        state.consecutive_failures = 0
        save_outlook_sync_state(state_path, state)
        return {
            "messages": len(full_messages),
            "failed": len(failed),
            "retried": len(retry_ids),
            "skipped": len(held),
            "below_floor": below_floor,
            "attachments": attachment_summary,
            "status": "ok",
        }

    except OutlookCliAuthRequired:
        state.consecutive_failures += 1
        save_outlook_sync_state(state_path, state)
        raise
    # TimeoutExpired is not an OSError: uncaught here, a timed-out listing never
    # counted as a failure.
    except (OSError, OutlookCliError, RuntimeError, subprocess.TimeoutExpired):
        state.consecutive_failures += 1
        save_outlook_sync_state(state_path, state)
        raise


def _advance_cursor(state: OutlookSyncState, summaries: list[dict]) -> None:
    """Move the cursor to the newest listed message, and never back.

    Listing from before the cursor, a run can see nothing newer than it: the
    cursor's own message may have left the folder since.
    """
    if not summaries:
        return
    latest = max(summaries, key=lambda s: parse_received_dt(s["ReceivedDateTime"]))
    latest_received = parse_received_dt(latest["ReceivedDateTime"])
    if state.last_seen_received_at:
        try:
            if parse_received_dt(state.last_seen_received_at) >= latest_received:
                return
        except (TypeError, ValueError):
            pass  # an unreadable cursor is replaced, as it always was
    state.last_seen_received_at = latest_received.isoformat().replace("+00:00", "Z")
    state.last_seen_message_id = latest["Id"]


def _held_ids(ids: Iterable[str], db_path: Path, staging_dir: Path) -> set[str]:
    """The Graph ids among `ids` the store or a staging batch already holds.

    By Graph id only: a copy under another id (a move mints a new one) is still
    fetched, because staging it is how the loader records the alias and the new
    folder. Best effort and read-only: a store that cannot be read holds nothing
    here, so the message is fetched as before and the loader's own check drops it.
    """
    wanted = {i for i in ids if i}
    if not wanted:
        return set()
    # mail_reconcile imports this module, so its reader is imported here.
    from src.export.mail_reconcile import read_staged

    held = wanted & read_staged(staging_dir)[0]
    rest = sorted(wanted - held)
    if not rest or not db_path.exists():
        return held
    from src.store.sql_readonly import connect_read_only

    try:
        conn = connect_read_only(db_path)
    except (OSError, sqlite3.Error) as e:
        logger.warning("cannot read %s to skip held messages: %s", db_path, e)
        return held
    try:
        has_aliases = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'email_aliases'"
        ).fetchone()
        for start in range(0, len(rest), 500):
            chunk = rest[start : start + 500]
            marks = ",".join("?" * len(chunk))
            held.update(
                str(r[0])
                for r in conn.execute(
                    f"SELECT message_id FROM emails WHERE message_id IN ({marks})", chunk
                )
            )
            if has_aliases:
                held.update(
                    str(r[0])
                    for r in conn.execute(
                        f"SELECT message_id FROM email_aliases WHERE message_id IN ({marks})",
                        chunk,
                    )
                )
    except sqlite3.Error as e:
        logger.warning("cannot read %s to skip held messages: %s", db_path, e)
    finally:
        conn.close()
    return held


def _note_fetch_failures(
    state: OutlookSyncState,
    summaries: list[dict],
    fetched: set[str],
    failed: list[str],
    counted: bool,
) -> None:
    """Record the messages whose get-mail failed, to be fetched by id on later runs.

    A failure counts toward FETCH_MAX_ATTEMPTS only when `counted`, a run in which
    some get-mail succeeded: an outage says nothing about the messages. One that
    reaches the cap is given up, logged, and kept at the end of fetch_gave_up.
    """
    received = {s["Id"]: s.get("ReceivedDateTime") for s in summaries}
    for message_id in fetched:
        state.fetch_retries.pop(message_id, None)
    for message_id in failed:
        entry = state.fetch_retries.setdefault(
            message_id, {"received": received.get(message_id), "attempts": 0}
        )
        if counted:
            entry["attempts"] += 1
        if entry["attempts"] >= FETCH_MAX_ATTEMPTS:
            del state.fetch_retries[message_id]
            # Dated, so a health check can tell a fresh give-up from the kept history.
            gave_up_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            state.fetch_gave_up = [
                *state.fetch_gave_up,
                {"id": message_id, **entry, "gave_up_at": gave_up_at},
            ][-FETCH_GAVE_UP_KEPT:]
            logger.error(
                "%s: gave up fetching %s (received %s) after %d runs; "
                "`python -m src.cli mail-reconcile` lists the messages the store lacks",
                state.folder,
                message_id,
                entry["received"],
                entry["attempts"],
            )


# The names the production wrapper has always passed, so a run that takes the
# default lands on the cursor that wrapper already keeps.
_STATE_FILES = {
    "Inbox": "outlook_sync.json",
    "Archive": "outlook_sync_archive.json",
    "Sent Items": "outlook_sync_sent.json",
}


def _default_state_path(folder: str = "Inbox") -> Path:
    """The folder's own cursor, under DATA_ROOT with the rest of the data.

    One file per folder: a single default shared by every folder let one
    folder's run move another's cursor past mail it had not listed yet.
    """
    name = _STATE_FILES.get(folder)
    if name is None:
        slug = re.sub(r"[^a-z0-9]+", "_", folder.lower()).strip("_") or "folder"
        name = f"outlook_sync_{slug}.json"
    return DATA_ROOT / "state" / name


def _cursor_in(path: Path) -> OutlookSyncState | None:
    """The state saved at `path` if it holds a cursor: not a missing, unreadable
    or cursorless file."""
    try:
        state = load_outlook_sync_state(path)
    except (OSError, ValueError, AttributeError, TypeError):  # not JSON, or not an object
        return None
    return state if state.last_seen_received_at else None


def _carry_over(path: Path) -> Path:
    """`path`, with the cursor the repository still holds copied into it.

    The cursors used to live in the repository's data/state whatever
    BRAIN_DATA_DIR said. On a host that set it, a folder's cursor still there is
    copied across when the one under DATA_ROOT has none: without it the Inbox
    run exits 7 and the wrapper bootstraps the other folders, and a bootstrap
    fetches only the newest 100 messages. A failed run's cursorless file counts
    as none. Written atomically, once: the old file is renamed <name>.carried,
    so a rollback still has it and a later reset of the folder cannot bring a
    months-old cursor back.
    """
    legacy = REPO_ROOT / "data" / "state" / path.name
    if path.parent != DATA_ROOT / "state" or legacy == path:
        return path
    cursor = _cursor_in(legacy)
    if cursor is None or _cursor_in(path) is not None:
        return path
    save_outlook_sync_state(path, cursor)
    legacy.rename(legacy.with_name(legacy.name + ".carried"))
    logger.warning("Carried the sync cursor over from %s to %s", legacy, path)
    return path


def main() -> int:
    """CLI entry point for `python -m src.export.outlook_export`."""
    import argparse

    parser = argparse.ArgumentParser(description="Outlook ingestion sync")
    parser.add_argument("--mode", choices=["hourly", "attachments-only"], default="hourly")
    parser.add_argument(
        "--state-path", type=Path, default=None, help="Override sync state file path"
    )
    parser.add_argument("--folder", default="Inbox")
    parser.add_argument("--max-results", type=int, default=10000)
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        help="Allow first-run bootstrap (top 100 most recent) when no cursor "
        "exists. Without this flag, missing-cursor errors fast.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="The store, read to skip the messages it holds (default: the data home's)",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # After the logging setup, so the carry-over's warning has a time and level.
    state_path = _carry_over(args.state_path or _default_state_path(args.folder))

    if args.mode == "hourly":
        try:
            result = run_hourly_sync(
                state_path=state_path,
                folder=args.folder,
                max_results=args.max_results,
                concurrency=args.concurrency,
                allow_bootstrap=args.bootstrap,
                db_path=args.db,
            )
            logger.info("Sync complete: %s", result)
            return 0
        except OutlookCliAuthRequired:
            logger.error(
                "Auth required — run `outlook-cli login` and clear ~/.second-brain/needs_reauth"
            )
            return 4
        except OutlookCliError as e:
            logger.error("outlook-cli error (exit %d): %s", e.exit_code, e.stderr)
            return 5
        # A listing that ran out of time is the upstream misbehaving, as an
        # outlook-cli error is; it used to fall to the generic handler and exit 1.
        except subprocess.TimeoutExpired as e:
            logger.error("outlook-cli timed out after %ss: %s", e.timeout, e.cmd)
            return 5
        except BootstrapRequired as e:
            logger.error("Bootstrap required: %s", e)
            return 7
        except TruncatedRunWarning as e:
            logger.error("Truncated run, refusing to advance cursor: %s", e)
            return 8
        except CursorFolderMismatch as e:
            # Not 7: that says "no cursor", and the answer to it, --bootstrap,
            # would fetch only the newest 100 messages.
            logger.error("Cursor belongs to another folder: %s", e)
            return 9
        except Exception:
            logger.exception("Sync failed with unexpected error")
            return 1

    # attachments-only mode is a placeholder; the nightly attachment-pass
    # script can be extended later to implement a separate pass.
    logger.warning(
        "attachments-only mode not yet implemented; nightly attachment "
        "fetch is folded into the hourly sync's get-mail step."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
