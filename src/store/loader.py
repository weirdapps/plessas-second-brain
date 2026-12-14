"""Load extracted email data into SQLite database.

Reads JSON files from data/extracted/ and data/staging/, normalizes entities,
and inserts into the knowledge store with proper deduplication.
"""

import json
import sqlite3
from pathlib import Path

from src.export.state import load_json_or_quarantine, write_json_atomic
from src.extract.extraction_files import read_extraction
from src.extract.parser import _as_string_list
from src.redact import redact_secrets

from .email_html import save_html, split_body
from .greek import search_fold
from .normalizer import find_or_create_person, find_or_create_topic, normalize_topic
from .person_identity import link_role
from .source_class import stored_class


def load_extractions(
    db_path: str,
    extracted_dir: str,
    staging_dir: str,
    touched_people: set[int] | None = None,
) -> int:
    """Load all extracted emails from JSON files into the database.

    Reads batch files from staging_dir to get email metadata, then loads
    corresponding extraction files from extracted_dir. Uses transactions
    for batch commits (every 100 emails).

    Args:
        db_path: Path to SQLite database
        extracted_dir: Directory containing extracted JSON files (see extraction_files.py)
        staging_dir: Directory containing staged batch files (batch-NNNNN.json)
        touched_people: When given, filled with the ids of the people rows this load
            added or whose name or address it changed, which the sync's people dedup
            takes (src/store/dedup_people.py run_dedup).

    Returns:
        Number of emails successfully loaded

    Raises:
        FileNotFoundError: If directories don't exist
        json.JSONDecodeError: If JSON files are malformed
    """
    extracted_path = Path(extracted_dir)
    staging_path = Path(staging_dir)

    if not extracted_path.exists():
        raise FileNotFoundError(f"Extracted directory not found: {extracted_dir}")
    if not staging_path.exists():
        raise FileNotFoundError(f"Staging directory not found: {staging_dir}")

    # Open database connection, at the schema this code writes (email_html, v23)
    from .schema import ensure_schema, get_connection

    conn = get_connection(db_path)
    ensure_schema(conn)
    if touched_people is not None:
        _record_people_writes(conn)

    # Build index of staged emails by message_id.
    # Also remember which message_ids each batch contains, so we can prune
    # fully-loaded batch files at the end (no extra IO — same pass).
    staging_index: dict[str, dict] = {}
    batch_to_msgids: dict[Path, set] = {}
    staging_im: dict[str, str] = {}  # message_id -> RFC822 internet_message_id
    for batch_file in sorted(staging_path.glob("batch-*.json")):
        batch = load_json_or_quarantine(batch_file)
        if batch is None:
            continue
        emails = batch.get("emails", batch) if isinstance(batch, dict) else batch
        msgids = set()
        for email in emails:
            msgid = str(email["message_id"])
            staging_index[msgid] = email
            staging_im[msgid] = email.get("internet_message_id") or ""
            msgids.add(msgid)
        batch_to_msgids[batch_file] = msgids

    loaded_count = 0
    batch_count = 0
    unextracted: list[dict] = []

    for message_id, metadata in staging_index.items():
        # By the exact id, never the lowercased one: two ids can differ in case
        # alone, and matching them folded handed one email its twin's extraction
        # (see src/extract/extraction_files.py).
        extraction = read_extraction(extracted_path, message_id)
        if extraction is None:
            unextracted.append(metadata)  # staged but not yet extracted
            continue

        # Load into database
        if load_single_email(conn, metadata, extraction):
            loaded_count += 1
            batch_count += 1

            # Commit every 100 emails
            if batch_count >= 100:
                conn.commit()
                batch_count = 0

    # A copy of a stored email gets no extraction (src/extract/local.py skips it),
    # so its move and its alias are noted from the staged batch alone. After the
    # loads above, so a copy staged beside its original finds it stored.
    for metadata in unextracted:
        _note_stored(conn, metadata)

    # Final commit, whatever loaded: a stored email's move to another folder is
    # written too, and whatever transaction a write opened is closed.
    conn.commit()

    # Prune fully-resolved batch files — keeps staging dir from growing
    # forever. A staged email is "resolved" when it's already represented in
    # the emails table, either by its source message_id OR by its RFC822
    # internet_message_id (a cross-source duplicate captured via another
    # export path under a different message_id — which load_single_email
    # correctly declines to re-insert, but whose batch must still drain).
    db_msgids = {str(row[0]) for row in conn.execute("SELECT message_id FROM emails")}
    db_imids = {
        str(row[0])
        for row in conn.execute(
            "SELECT internet_message_id FROM emails "
            "WHERE internet_message_id IS NOT NULL AND internet_message_id != ''"
        )
    }
    resolved = set(db_msgids)
    for msgid, im in staging_im.items():
        if im and im in db_imids:
            resolved.add(msgid)
    # Older than the forget floor (issue 286): never loads, so its batch drains too.
    from . import forget_floor

    email_floor = forget_floor.floor(conn, "email")
    resolved.update(
        msgid
        for msgid, metadata in staging_index.items()
        if forget_floor.below(email_floor, metadata.get("date_received"))
    )
    pruned, freed = _prune_loaded_batches(batch_to_msgids, resolved)
    if pruned > 0:
        print(f"  Pruned {pruned} fully-loaded batch files ({freed / 1024 / 1024:.1f} MB freed)")

    if touched_people is not None:
        touched_people.update(row[0] for row in conn.execute("SELECT id FROM temp.people_written"))
    conn.close()
    return loaded_count


def _record_people_writes(conn: sqlite3.Connection) -> None:
    """Note in temp.people_written every people row this connection inserts, or whose name
    or address it changes, whichever path writes it (find_or_create_person for the sender,
    the recipients and the model's people). TEMP objects belong to this connection alone
    and go with it: no other writer pays for them, and the schema does not change."""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS people_written (id INTEGER PRIMARY KEY)")
    conn.execute(
        "CREATE TEMP TRIGGER IF NOT EXISTS people_written_insert AFTER INSERT ON main.people"
        " BEGIN INSERT OR IGNORE INTO people_written (id) VALUES (NEW.id); END"
    )
    conn.execute(
        "CREATE TEMP TRIGGER IF NOT EXISTS people_written_update"
        " AFTER UPDATE OF name, email ON main.people"
        " BEGIN INSERT OR IGNORE INTO people_written (id) VALUES (NEW.id); END"
    )


def _prune_loaded_batches(
    batch_to_msgids: dict[Path, set],
    db_msgids: set,
) -> tuple[int, int]:
    """Delete batch files whose message_ids are ALL present in the DB.

    Args:
        batch_to_msgids: {Path: set of message_ids in that batch}
        db_msgids: set of message_ids currently in the emails table

    Returns:
        (count_pruned, bytes_freed)
    """
    pruned_count = 0
    pruned_bytes = 0
    for batch_file, msgids in batch_to_msgids.items():
        if not msgids:
            continue  # empty batch — skip rather than risk false-positive prune
        if msgids.issubset(db_msgids):
            try:
                pruned_bytes += batch_file.stat().st_size
                batch_file.unlink()
                pruned_count += 1
            except OSError:
                # Race with another process or file already gone — non-fatal.
                pass
    return pruned_count, pruned_bytes


def prune_staged_batches(db_path: str, staging_dir: str) -> tuple[int, int]:
    """One-shot prune of historical staging directory.

    Used by the `prune-staged` CLI command for backfill. Reads every batch
    once to build the {batch: msgids} map, queries DB for loaded msgids,
    deletes anything fully covered.

    Returns:
        (count_pruned, bytes_freed)
    """
    from .schema import get_connection

    staging_path = Path(staging_dir)
    if not staging_path.exists():
        return 0, 0

    batch_to_msgids: dict[Path, set] = {}
    for batch_file in sorted(staging_path.glob("batch-*.json")):
        try:
            with open(batch_file, encoding="utf-8") as f:
                batch = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue
        emails = batch.get("emails", batch) if isinstance(batch, dict) else batch
        if not emails:
            continue
        batch_to_msgids[batch_file] = {str(e["message_id"]) for e in emails if "message_id" in e}

    conn = get_connection(db_path)
    db_msgids = {str(row[0]) for row in conn.execute("SELECT message_id FROM emails")}
    conn.close()

    return _prune_loaded_batches(batch_to_msgids, db_msgids)


def _take_the_write_lock(conn: sqlite3.Connection) -> bool:
    """Take the write lock before a loader writes, unless its transaction has it;
    True when this call took it, and the loader then checks again under it. The
    sync units overlap (the noon catch-up and the hourly one), and each found an
    item not stored, stored it, and failed on the other's copy of its unique key,
    which ended that sync. The second now waits for the first (busy_timeout) and
    finds the item stored; an item already stored, in its folder, waits for no one."""
    if conn.in_transaction:
        return False
    conn.execute("BEGIN IMMEDIATE")
    return True


def _moved(stored: str | None, staged: str | None) -> bool:
    """Whether a staged copy moves a stored email to another folder. Never into the
    Inbox: its export takes new arrivals, bar a bootstrap, so a staged Inbox copy of
    a stored email is almost always an old one (a batch stays staged while any
    email in it is unextracted), and a move out of the Inbox is inbox_reconcile's
    to record. The cost: an email moved back into the Inbox and staged again by a
    bootstrap keeps the folder it had."""
    return bool(staged) and staged != stored and (staged != "Inbox" or not stored)


def record_alias(conn: sqlite3.Connection, alias: str, email_id: int) -> bool:
    """Note that the stored email `email_id` also went by the Graph id `alias`;
    whether it was new.

    A move to another folder mints a new id, and the attachment registrar resolves
    a directory named by it through this (src/export/outlook_attachments.py).
    Written once: a pass over copies already noted waits for no writer.
    """
    known = conn.execute(
        "SELECT 1 FROM email_aliases WHERE message_id = ?", (str(alias),)
    ).fetchone()
    if known:
        return False
    cur = conn.execute(
        "INSERT OR IGNORE INTO email_aliases (message_id, email_id, recorded_at)"
        " VALUES (?, ?, datetime('now'))",
        (str(alias), email_id),
    )
    return cur.rowcount > 0


def _note_stored(conn: sqlite3.Connection, metadata: dict) -> bool:
    """Whether the store holds this staged email already, noting what the copy says.

    By its own message_id, or by its RFC822 Message-ID under another one: the same
    message from another source (AppleScript vs outlook-cli), or a copy the Archive
    export staged under the new id a move gave it, which is recorded as an alias.
    A copy in another folder records the move (e.g. Inbox to Archive by
    /triage-inbox), so the store does not go stale on the original folder.
    """
    message_id = metadata["message_id"]
    internet_message_id = metadata.get("internet_message_id") or None
    new_mailbox = metadata.get("mailbox_name") or metadata.get("mailbox")

    row = conn.execute(
        "SELECT id, mailbox_name FROM emails WHERE message_id = ?", (message_id,)
    ).fetchone()
    if row is None and internet_message_id:
        row = conn.execute(
            "SELECT id, mailbox_name FROM emails WHERE internet_message_id = ?",
            (internet_message_id,),
        ).fetchone()
        if row is not None:
            record_alias(conn, message_id, row[0])
    if row is None:
        return False
    if _moved(row[1], new_mailbox):
        conn.execute(
            "UPDATE emails SET mailbox_name = ? WHERE id = ?",
            (new_mailbox, row[0]),
        )
    return True


def conversation_id_of(metadata: dict) -> str:
    """The thread a staged email is stored under.

    Primary: Outlook ConversationId (authoritative — set by the Outlook server).
    Fallback: references/in_reply_to/subject normalization (handles Greek
    Re:/Fwd:/Απ: when ConversationId is missing — rare for Outlook, common for
    legacy Apple Mail exports)."""
    from .thread_identity import fallback_id

    return fallback_id(metadata)


def load_single_email(conn: sqlite3.Connection, metadata: dict, extraction: dict) -> bool:
    """Load a single email with its extraction into the database.

    Args:
        conn: Database connection
        metadata: Email metadata from staging (message_id, date_received, sender, etc.)
        extraction: Extracted data from LLM (summary, topics, decisions, etc.)

    Returns:
        True if loaded successfully, False if duplicate (message_id exists)
    """
    message_id = metadata["message_id"]
    internet_message_id = metadata.get("internet_message_id") or None

    # A duplicate: its move and alias are noted (see _note_stored).
    if _note_stored(conn, metadata):
        return False

    # Older than the email forget floor (issue 286): forgotten, so not stored again.
    from . import forget_floor

    if forget_floor.refuse(
        "email", forget_floor.floor(conn, "email"), metadata.get("date_received")
    ):
        return False

    # Not stored: about to write, so the checks again under the write lock.
    if _take_the_write_lock(conn):
        return load_single_email(conn, metadata, extraction)

    # Extract sender info
    sender_name = metadata.get("sender", {}).get("name")
    sender_address = metadata.get("sender", {}).get("address")

    in_reply_to = metadata.get("in_reply_to", "")
    references = metadata.get("references", "")
    # Outlook's ConversationId, else the fallback; with the gated step thread_identity the
    # fallback re-roots on a held Message-ID and cuts a subject at a silence (issue 179).
    from .thread_identity import thread_id

    conversation_id, thread_rule = thread_id(conn, metadata)

    # The body as the text a reader sees; an HTML body is kept beside it.
    body, html = split_body(metadata.get("content"))

    # What the row is (src/store/source_class.py), stored with it so no read has to work it out.
    mailbox = metadata.get("mailbox_name", metadata.get("mailbox"))
    source_class = stored_class(
        conn, mailbox, sender_address, metadata.get("subject"), _header_addresses(metadata)
    )

    # Insert email record. With the gated extraction_item_kind (issue 211), what a v2
    # extraction says the email is goes in the same INSERT, so no UPDATE re-indexes it.
    from .extraction_fields import applied as kind_applied
    from .extraction_fields import item_kind

    kind = (", item_kind", ", ?", (item_kind(extraction),)) if kind_applied(conn) else ("", "", ())
    cursor = conn.execute(
        f"""
        INSERT INTO emails (
            message_id, internet_message_id, date_received, sender_name, sender_address,
            subject, summary, sentiment, urgency, language, mailbox_name, content,
            in_reply_to, "references", conversation_id, source_class{kind[0]}
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?{kind[1]})
        """,
        (
            message_id,
            internet_message_id,
            metadata.get("date_received"),
            sender_name,
            sender_address,
            metadata.get("subject"),
            extraction.get("summary"),
            extraction.get("sentiment"),
            extraction.get("urgency"),
            extraction.get("language"),
            mailbox,
            body,
            in_reply_to or None,
            references or None,
            conversation_id,
            source_class,
            *kind[2],
        ),
    )
    email_id = cursor.lastrowid
    assert email_id is not None  # mypy: INSERT always sets it
    if html is not None and email_id is not None:
        save_html(conn, email_id, html)
    if thread_rule is not None:
        from .thread_identity import record as record_thread

        record_thread(conn, email_id, metadata, conversation_id, thread_rule)

    commitments = _write_extraction(conn, email_id, metadata, extraction)

    # Also add sender as a person. The header names below are the only ones that
    # may rename a person found by address (display_name=True): the model's
    # people_roles names above never do. A sender with no display name is named by
    # the address, as a recipient is: required, it left system mail with no sender.
    if sender_address:
        sender_id = find_or_create_person(
            conn, sender_name or sender_address, sender_address, display_name=True
        )
        conn.execute(
            "INSERT OR IGNORE INTO email_people (email_id, person_id, role_in_email) VALUES (?, ?, ?)",
            (email_id, sender_id, "sender"),
        )

    # Add all recipients
    for recipient in metadata.get("to_recipients", metadata.get("to", [])):
        if recipient.get("address"):
            recipient_id = find_or_create_person(
                conn,
                recipient.get("name") or recipient["address"],
                recipient["address"],
                display_name=True,
            )
            conn.execute(
                "INSERT OR IGNORE INTO email_people (email_id, person_id, role_in_email) VALUES (?, ?, ?)",
                (email_id, recipient_id, "recipient"),
            )

    for cc_recipient in metadata.get("cc_recipients", metadata.get("cc", [])):
        if cc_recipient.get("address"):
            cc_id = find_or_create_person(
                conn,
                cc_recipient.get("name") or cc_recipient["address"],
                cc_recipient["address"],
                display_name=True,
            )
            conn.execute(
                "INSERT OR IGNORE INTO email_people (email_id, person_id, role_in_email) VALUES (?, ?, ?)",
                (email_id, cc_id, "cc"),
            )
    _link_commitment_people(conn, metadata, commitments)
    # What the newest message changes about the thread's stored items (issue 164), once its
    # own items and people are written, through the consolidation checks.
    from .thread_updates import apply as apply_thread_updates

    apply_thread_updates(conn, email_id, conversation_id, extraction)
    # The thread's rollup, now that it holds this email (a no-op before the gated step).
    from .thread_rollups import refresh as refresh_rollup

    refresh_rollup(conn, conversation_id)

    # Forward hook: Stage 1 image classification for inline images
    try:
        from src.config import ATTACHMENTS_DIR
        from src.extract.image_pipeline import (
            compute_position_in_body,
            process_single_image,
        )
        from src.store.file_hashes import locate_file

        image_attachments = conn.execute(
            """SELECT id, file_path, filename, message_id
               FROM attachments
               WHERE email_id = ? AND mime_type LIKE 'image/%' AND file_path IS NOT NULL""",
            (email_id,),
        ).fetchall()

        for att in image_attachments:
            img_path = locate_file(att[1], ATTACHMENTS_DIR)
            if img_path:
                position = compute_position_in_body(metadata.get("content"), att[2])
                process_single_image(
                    conn=conn,
                    attachment_id=att[0],
                    img_path=img_path,
                    sender_email=metadata.get("sender", {}).get("address", ""),
                    message_id=str(att[3]),
                    position_in_body=position,
                    run_vision=False,
                )
    except Exception as e:
        import logging

        logging.getLogger(__name__).debug("Image hook: %s", e)

    return True


def _iso_day(value) -> str | None:
    """The YYYY-MM-DD a stored time starts with, or None."""
    from src.extract.schema_v2 import is_date

    day = str(value or "")[:10]
    return day if is_date(day) else None


def _evidence(item: dict, schema2: bool) -> str | None:
    """A v2 item's quote, masked, when the parser found it in the text the model read; None
    otherwise, a v1 item's always. A quote the text does not hold is a paraphrase, and the
    column holds only passages the source states."""
    quote = item.get("evidence")
    if not (schema2 and item.get("evidence_found") and isinstance(quote, str) and quote.strip()):
        return None
    return redact_secrets(quote)


def _v2_field(item: dict, key: str, schema2: bool):
    """A schema v2 field of an item, None for a v1 item: v1's parser keeps keys it does not
    know, and a v1 row keeps NULL in the v35 columns."""
    value = item.get(key) if schema2 else None
    return value if isinstance(value, str) and value else None


# A v2 commitment written, for _link_commitment_people: its id, who gave it, who received
# it, and the people the model named, by folded name.
_Pending = tuple[int, str | None, str | None, dict[str, int]]


def _write_extraction(
    conn: sqlite3.Connection,
    email_id: int,
    metadata: dict,
    extraction: dict,
    *,
    items_only: bool = False,
) -> list[_Pending]:
    """Write the rows an extraction gives a stored email: its topics, decisions,
    action items, the people the model named with their roles, its commitments, and
    its key facts. The header people (sender, recipients) are the caller's.

    The texts of decisions, action items, commitments and key facts are masked
    (src/redact.py) as they are stored: the model may copy a card number, an IBAN
    or a password out of text read before the masking, or despite its prompt.

    A schema v2 extraction (src/extract/schema_v2.py) also fills the v35 columns: a
    decision's status, owner_role and quote, dated by the email that states it (v2 takes
    decisions from the newest message alone); an action's direction and quote; a
    commitment's due date, direction, status 'open' and quote. A v1 extraction leaves them
    NULL. News and the owner's automation mail give no decisions, action items or
    commitments (src/store/source_class.py takes_items); their topics and key facts are
    kept. A key fact whose text is known boilerplate (src/store/item_cleanup.py) is marked
    as it is stored.

    With `items_only` the topics and the people are left as they are (replace_items).

    Returns the v2 commitments written, which _link_commitment_people gives their people
    once the header people exist.
    """
    from .item_cleanup import is_boilerplate
    from .source_class import classes_of, takes_items

    schema2 = extraction.get("extraction_schema") == 2
    takes = takes_items(classes_of(conn, [email_id]).get(email_id))
    message_day = _iso_day(metadata.get("date_received")) if schema2 else None

    # Load topics
    for topic_name in [] if items_only else extraction.get("topics", []):
        topic_id = find_or_create_topic(conn, topic_name)
        conn.execute(
            "INSERT OR IGNORE INTO email_topics (email_id, topic_id) VALUES (?, ?)",
            (email_id, topic_id),
        )

    # Load decisions
    for decision in extraction.get("decisions", []) if takes else []:
        if isinstance(decision, dict):
            decision_text = decision.get("decision")
            if not decision_text:
                continue
            decided_by = decision.get("decided_by")
            if isinstance(decided_by, list):
                decided_by = ", ".join(str(d) for d in decided_by)
            decision_date = decision.get("decision_date")
            if isinstance(decision_date, list):
                decision_date = decision_date[0] if decision_date else None
            conn.execute(
                """
                INSERT INTO decisions (email_id, decision, decided_by, decision_date,
                                       status, owner_role, evidence)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    email_id,
                    redact_secrets(decision_text),
                    decided_by,
                    decision_date or message_day,
                    _v2_field(decision, "status", schema2),
                    _v2_field(decision, "owner_role", schema2),
                    _evidence(decision, schema2),
                ),
            )
        elif decision:
            conn.execute(
                "INSERT INTO decisions (email_id, decision) VALUES (?, ?)",
                (email_id, redact_secrets(decision)),
            )

    # Load action items
    for action in extraction.get("action_items", []) if takes else []:
        if isinstance(action, dict):
            task_text = action.get("task")
            if not task_text:
                continue
            owner = action.get("owner")
            if isinstance(owner, list):
                owner = ", ".join(str(o) for o in owner)
            deadline = action.get("deadline")
            if isinstance(deadline, list):
                deadline = deadline[0] if deadline else None
            status = action.get("status", "open")
            if isinstance(status, list):
                status = status[0] if status else "open"
            conn.execute(
                """
                INSERT INTO action_items (email_id, task, owner, deadline, status,
                                          direction, evidence)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    email_id,
                    redact_secrets(task_text),
                    owner,
                    deadline,
                    status,
                    _v2_field(action, "direction", schema2),
                    _evidence(action, schema2),
                ),
            )
        elif action:
            conn.execute(
                "INSERT INTO action_items (email_id, task) VALUES (?, ?)",
                (email_id, redact_secrets(action)),
            )

    # Load people and their roles: people_roles in schema v1, people in schema v2
    people_ids: dict[str, int] = {}
    named = [] if items_only else _named_people(extraction, metadata)
    # The names a v2 extraction gives a person, as written and in Latin letters, are
    # noted as that person's identifiers (issue 211) on a store with the gated
    # person_identity (issue 170); a v1 extraction's are not.
    from .person_identity import active as identities_active
    from .person_identity import record as record_identifier

    note_names = extraction.get("extraction_schema") == 2 and identities_active(conn)
    for person_name, person_email, roles, names in named:
        person_id = find_or_create_person(conn, person_name, person_email)
        for name in names:
            people_ids.setdefault(search_fold(name), person_id)
            if note_names:
                record_identifier(conn, person_id, "name", name, "extraction_v2")

        for role in roles:
            if isinstance(role, dict):
                role = role.get("role", str(role))
            if not isinstance(role, str):
                role = str(role)
            # The model's words: the role itself on a legacy store, role_text beside the
            # enum 'mentioned' with the gated person_identity (issue 170).
            link_role(conn, email_id, person_id, role)

    # Load commitments (extracted by the LLM; previously parsed then dropped)
    pending: list[_Pending] = []
    for commitment in extraction.get("commitments", []) if takes else []:
        if isinstance(commitment, dict):
            commitment_text = commitment.get("commitment")
            if not commitment_text:
                continue
            by_person = commitment.get("by")
            if isinstance(by_person, list):
                by_person = ", ".join(str(b) for b in by_person)
            to_person = commitment.get("to")
            if isinstance(to_person, list):
                to_person = ", ".join(str(t) for t in to_person)
            cursor = conn.execute(
                """
                INSERT INTO commitments (email_id, commitment, by_person, to_person,
                                         due, direction, status, evidence)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    email_id,
                    redact_secrets(commitment_text),
                    by_person,
                    to_person,
                    _v2_field(commitment, "due", schema2),
                    _v2_field(commitment, "direction", schema2),
                    "open" if schema2 else None,
                    _evidence(commitment, schema2),
                ),
            )
            if schema2 and cursor.lastrowid is not None:
                pending.append((cursor.lastrowid, by_person, to_person, people_ids))
        elif commitment:
            conn.execute(
                "INSERT INTO commitments (email_id, commitment) VALUES (?, ?)",
                (email_id, redact_secrets(commitment)),
            )

    # Load key facts
    for fact in extraction.get("key_facts", []):
        if fact:
            masked = redact_secrets(fact)
            conn.execute(
                "INSERT INTO key_facts (email_id, fact, boilerplate) VALUES (?, ?, ?)",
                (email_id, masked, int(is_boilerplate(conn, masked))),
            )
    return pending


def _link_commitment_people(
    conn: sqlite3.Connection, metadata: dict, pending: list[_Pending]
) -> None:
    """Give each v2 commitment the people rows of who gave and who received it: a person
    the model named, by any of the names it gave them, else a header person, by the name
    the headers show; NULL for a name neither holds (a team, a committee). Run after the
    header people are written, so a recipient the model did not list is found too."""

    def person(name: str | None, ids: dict[str, int]) -> int | None:
        name = (name or "").strip()
        if not name:
            return None
        found = ids.get(search_fold(name))
        if found is not None:
            return found
        address = _find_person_email(name, metadata)
        if not address:
            return None
        row = conn.execute(
            "SELECT id FROM people WHERE lower(email) = lower(?)", (address,)
        ).fetchone()
        return row[0] if row else None

    for commitment_id, by_person, to_person, ids in pending:
        conn.execute(
            "UPDATE commitments SET by_person_id = ?, to_person_id = ? WHERE id = ?",
            (person(by_person, ids), person(to_person, ids), commitment_id),
        )


def _stored_texts(items, key: str | None) -> list:
    """The text _write_extraction stores for each item: a dict's `key`, or the item,
    masked; and the text as it was, which rows stored before the masking hold."""
    texts = []
    for item in items or []:
        text = item.get(key) if isinstance(item, dict) else item
        if text:
            texts.append(text)
            masked = redact_secrets(text)
            if masked != text:
                texts.append(masked)
    return texts


def replace_extraction(
    conn: sqlite3.Connection, email_id: int, metadata: dict, *, wrong: dict, right: dict
) -> None:
    """Give a stored email the extraction `right` in place of `wrong`, the one it holds.

    For emails the loader handed a case twin's extraction (extraction_files.py).
    The rows `wrong` wrote go, matched by their text and topic names, because an
    attachment's decisions, key facts and topics sit on the same email and those
    written before attachment_id existed carry none; an attachment's row with the
    same text or topic goes with them. The model's people go, and so does a person
    it named sender, recipient or cc who has no address: the headers' people always
    have one, and they stay. The email keeps its id, and with it its attachments,
    HTML and thread; its vector is the caller's to drop.
    """
    from .extraction_fields import applied as kind_applied
    from .extraction_fields import item_kind

    kind = (", item_kind = ?", (item_kind(right),)) if kind_applied(conn) else ("", ())
    conn.execute(
        "UPDATE emails SET summary = ?, sentiment = ?, urgency = ?, language = ?"
        f"{kind[0]} WHERE id = ?",
        (
            right.get("summary"),
            right.get("sentiment"),
            right.get("urgency"),
            right.get("language"),
            *kind[1],
            email_id,
        ),
    )
    for table, column, key, own_rows in (
        ("decisions", "decision", "decision", " AND attachment_id IS NULL"),
        ("action_items", "task", "task", " AND attachment_id IS NULL"),
        ("commitments", "commitment", "commitment", ""),
        ("key_facts", "fact", None, " AND attachment_id IS NULL"),
    ):
        for text in _stored_texts(wrong.get(table), key):
            conn.execute(
                f"DELETE FROM {table} WHERE email_id = ? AND {column} = ?{own_rows}",
                (email_id, text),
            )
    for topic_name in wrong.get("topics") or []:
        conn.execute(
            "DELETE FROM email_topics WHERE email_id = ? AND topic_id IN"
            " (SELECT id FROM topics WHERE name = ?)",
            (email_id, normalize_topic(topic_name)),
        )
    conn.execute(
        "DELETE FROM email_people WHERE email_id = ?"
        " AND (role_in_email NOT IN ('sender', 'recipient', 'cc')"
        " OR person_id IN (SELECT id FROM people WHERE COALESCE(email, '') = ''))",
        (email_id,),
    )
    _link_commitment_people(conn, metadata, _write_extraction(conn, email_id, metadata, right))


def replace_items(
    conn: sqlite3.Connection, email_id: int, metadata: dict, extraction: dict
) -> dict:
    """Give a stored email the decisions, action items, commitments and key facts of
    `extraction`, a new extraction of its body, in place of the ones its body gave it.

    Every row of the email that no attachment wrote goes: its key facts, decisions and
    action items with attachment_id NULL, and its commitments, which only a body gives.
    Rows an attachment wrote, which carry its attachment_id, stay. Before schema v28 an
    attachment's rows carried none, so the rows that go include those older generations,
    which a later summary of the attachment had left beside its new rows. Nothing tells them
    from the body's own rows, so this is the only way they go: with the body's rows written
    again from `extraction` in the same transaction, which the caller holds. The summary,
    topics, people and vector stay as they are. Returns the untagged key facts before and
    after.
    """
    before = conn.execute(
        "SELECT COUNT(*) FROM key_facts WHERE email_id = ? AND attachment_id IS NULL", (email_id,)
    ).fetchone()[0]
    for table in ("key_facts", "decisions", "action_items"):
        conn.execute(
            f"DELETE FROM {table} WHERE email_id = ? AND attachment_id IS NULL", (email_id,)
        )
    conn.execute("DELETE FROM commitments WHERE email_id = ?", (email_id,))
    pending = _write_extraction(conn, email_id, metadata, extraction, items_only=True)
    _link_commitment_people(conn, metadata, pending)
    after = conn.execute(
        "SELECT COUNT(*) FROM key_facts WHERE email_id = ? AND attachment_id IS NULL", (email_id,)
    ).fetchone()[0]
    return {"facts_before": before, "facts_after": after}


def stored_email(conn: sqlite3.Connection, email_id: int) -> dict:
    """The email as the loader was given it, rebuilt from the store: what the
    extraction prompt reads, and the header people replace_extraction names from.

    A header person always has an address, so one without is the model's. The message id
    is text, as staging gives it: emails.message_id is declared INTEGER, so the store holds
    an id of digits as a number.
    """
    row = conn.execute(
        "SELECT message_id, subject, date_received, sender_name, sender_address, content,"
        " mailbox_name FROM emails WHERE id = ?",
        (email_id,),
    ).fetchone()
    people = conn.execute(
        "SELECT ep.role_in_email, p.name, p.email FROM email_people ep"
        " JOIN people p ON p.id = ep.person_id"
        " WHERE ep.email_id = ? AND ep.role_in_email IN ('recipient', 'cc')"
        " AND COALESCE(p.email, '') != '' ORDER BY ep.rowid",
        (email_id,),
    ).fetchall()
    return {
        "message_id": str(row[0]),
        "subject": row[1],
        "date_received": row[2],
        "sender": {"name": row[3] or "", "address": row[4] or ""},
        "content": row[5],
        "mailbox_name": row[6],
        "to_recipients": [{"name": n, "address": a} for r, n, a in people if r == "recipient"],
        "cc_recipients": [{"name": n, "address": a} for r, n, a in people if r == "cc"],
    }


def load_conversations(db_path: str) -> int:
    """Load extracted conversations from JSON files into the database.

    Reads the staged copies in staging/conversations/ (src/export/conversation_export.py)
    and the extractions in extracted/conversations/ of the sessions staged there, the only
    ones that can load. Then removes the staged copies nothing can use any more
    (_prune_staged_conversations): the staging dir held every batch ever written, 773 MB on
    the producer, and every load and extraction parsed all of it.

    Args:
        db_path: Path to SQLite database

    Returns:
        Number of conversations successfully loaded
    """
    from src.config import DATA_ROOT
    from src.export.conversation_export import read_staged_conversations

    from .schema import ensure_schema, get_connection

    staging_dir = DATA_ROOT / "staging" / "conversations"
    extracted_dir = DATA_ROOT / "extracted" / "conversations"

    if not staging_dir.exists() or not extracted_dir.exists():
        return 0

    conn = get_connection(db_path)
    ensure_schema(conn)

    # Each extraction loads with the copy of its session it read, where that is
    # still staged, not with the newest copy, which is ahead of it when the
    # session went on between the two; else with the newest. Only those two
    # copies of a session are kept in memory, each with where it was staged
    # (file, position); of every file, which sessions it held where.
    extractions: dict[str, dict] = {}
    newest: dict[str, tuple[Path, int, dict]] = {}
    read: dict[str, tuple[Path, int, dict]] = {}
    held_by: dict[Path, list[tuple[str, int]]] = {}
    for path, conversations in read_staged_conversations(staging_dir):
        places = held_by.setdefault(path, [])
        for index, conv in enumerate(conversations):
            session_id = conv["session_id"]
            if session_id not in newest:  # first seen: its extraction, if any
                extraction = _staged_session_extraction(extracted_dir, session_id)
                if extraction is not None:
                    extractions[session_id] = extraction
            places.append((session_id, index))
            newest[session_id] = (path, index, conv)
            extraction = extractions.get(session_id)
            ended_at = str(conv.get("ended_at") or "")
            if extraction is not None and extraction.get("transcript_ended_at") == ended_at:
                read[session_id] = (path, index, conv)

    loaded_count = 0
    # In the order of the extraction files' names, as the directory was read.
    for session_id in sorted(extractions, key=lambda s: f"{s}.json"):
        _, _, metadata = read.get(session_id) or newest[session_id]
        if load_single_conversation(conn, metadata, extractions[session_id]):
            loaded_count += 1

    conn.commit()
    stored = {
        row[0]: (row[1], row[2])
        for row in conn.execute("SELECT session_id, ended_at, turn_count FROM conversations")
    }
    from . import forget_floor

    floor = forget_floor.floor(conn, "conversation")
    conn.close()
    pruned, freed = _prune_staged_conversations(staging_dir, held_by, newest, read, stored, floor)
    if pruned:
        print(f"  Pruned {pruned} staged conversation files ({freed / 1024 / 1024:.1f} MB freed)")
    return loaded_count


def _staged_session_extraction(extracted_dir: Path, session_id: str) -> dict | None:
    """The extraction written for a staged session, or None. Read only for the sessions
    staged, the only ones that can load, where every extraction file was read before."""
    path = extracted_dir / f"{session_id}.json"
    if path.parent != extracted_dir or not path.is_file():
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _prune_staged_conversations(
    staging_dir: Path,
    held_by: dict[Path, list[tuple[str, int]]],
    newest: dict[str, tuple[Path, int, dict]],
    read: dict[str, tuple[Path, int, dict]],
    stored: dict[str, tuple[str | None, int | None]],
    floor: str | None = None,
) -> tuple[int, int]:
    """Remove the staged copies nothing can use any more, and split each batch written
    before one file per session into those files. Returns (files removed, bytes freed).

    A copy is of use while it is its session's newest (extraction takes that one) or the
    one its extraction read (the load pairs those), and the store holds neither it nor a
    later version: load_single_conversation loads only a copy that went on past what the
    store holds. So a loaded copy goes, and so does one a newer copy replaced before any
    extraction read it, and one older than the forget `floor`, which never loads (issue 286).
    """
    from src.export.conversation_export import staged_path

    from .forget_floor import below

    usable = {(path, index): conv for path, index, conv in [*newest.values(), *read.values()]}

    def of_use(path: Path, session_id: str, index: int) -> dict | None:
        conv = usable.get((path, index))
        if conv is None or below(floor, _conversation_time(conv)):
            return None
        in_store = stored.get(session_id)
        return conv if in_store is None or conversation_went_on(conv, *in_store) else None

    pruned = freed = 0
    for path, places in held_by.items():
        keep = [conv for sid, index in places if (conv := of_use(path, sid, index)) is not None]
        if keep and not path.name.startswith("conversation-batch-"):
            continue
        for conv in keep:
            target = staged_path(staging_dir, conv)
            if not target.exists():
                write_json_atomic(target, {"conversations": [conv]}, redact=True)
        try:
            size = path.stat().st_size
            path.unlink()
        except OSError:  # removed meanwhile
            continue
        pruned += 1
        freed += size
    return pruned, freed


def conversation_went_on(metadata: dict, ended_at: str | None, turns: int | None) -> bool:
    """Whether a transcript has gone on past a copy that ended at `ended_at` with
    `turns` turns: it ends later AND holds more turns. A later end alone comes
    from trailing events that add no conversation, and more turns alone would
    follow any change in how the parser counts them. A copy with no end on
    record never counts as overtaken."""
    if not ended_at:
        return False
    count = metadata.get("turn_count") or len(metadata.get("turns", []))
    return (metadata.get("ended_at") or "") > ended_at and count > (turns or 0)


def _conversation_time(metadata: dict) -> str | None:
    """What a conversation is dated by, as forget dates it: its end, else its start."""
    return metadata.get("ended_at") or metadata.get("started_at") or None


def delete_conversation(conn: sqlite3.Connection, conversation_id: int) -> None:
    """A conversation and everything loaded from it; the triggers update the
    full-text indexes. Its vector goes the next time build_index saves."""
    conn.execute("DELETE FROM conversation_topics WHERE conversation_id = ?", (conversation_id,))
    turns = "SELECT id FROM conversation_turns WHERE conversation_id = ?"
    for table in ("decisions", "action_items", "key_facts"):
        conn.execute(
            f"DELETE FROM {table} WHERE conversation_turn_id IN ({turns})", (conversation_id,)
        )
    conn.execute("DELETE FROM conversation_turns WHERE conversation_id = ?", (conversation_id,))
    conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))


def load_single_conversation(
    conn: sqlite3.Connection,
    metadata: dict,
    extraction: dict,
) -> bool:
    """Load a single conversation with its extraction into the database.

    Args:
        conn: Database connection
        metadata: Conversation metadata from staging (session_id, turns, etc.)
        extraction: Extracted data from LLM (summary, topics, decisions, etc.)

    Returns:
        True if loaded, False if the store holds it and it has not gone on since
    """
    session_id = metadata["session_id"]
    # Older than the conversation forget floor (issue 286): forgotten, not stored again.
    from . import forget_floor

    if forget_floor.refuse(
        "conversation", forget_floor.floor(conn, "conversation"), _conversation_time(metadata)
    ):
        return False

    existing = conn.execute(
        "SELECT id, ended_at, turn_count FROM conversations WHERE session_id = ?", (session_id,)
    ).fetchone()
    # An extraction names the end and turn count of the transcript it read
    # (run_conversation_extraction). One of a transcript this one went on past
    # waits to be done again, as extraction's own rule has it: loaded, the new
    # turns would carry the old summary, and the new extraction would find the
    # store already holding them. One that names no end, written before it did,
    # may still make a first load.
    described = extraction.get("transcript_ended_at")
    if described is None:
        stale = existing is not None
    elif extraction.get("transcript_turn_count") is None:
        stale = str(described) < str(metadata.get("ended_at") or "")
    else:
        stale = conversation_went_on(metadata, described, extraction["transcript_turn_count"])
    if stale:
        return False
    if existing and not conversation_went_on(metadata, existing[1], existing[2]):
        return False
    # About to write: the checks again under the write lock.
    if _take_the_write_lock(conn):
        return load_single_conversation(conn, metadata, extraction)
    new_id = None  # SQLite's next
    if existing:
        delete_conversation(conn, existing[0])
        # Loaded again, whole, under an id above every one in use, read once the
        # delete holds the write lock: SQLite would give the top id to the next
        # row, and build_index embeds only an id it holds no vector for.
        top = conn.execute("SELECT MAX(id) FROM conversations").fetchone()[0]
        new_id = max(top or 0, existing[0]) + 1

    # Insert conversation record
    cursor = conn.execute(
        """
        INSERT INTO conversations (
            id, session_id, started_at, ended_at, workspace, project_name,
            turn_count, summary, topics_summary, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        """,
        (
            new_id,
            session_id,
            metadata.get("started_at", ""),
            metadata.get("ended_at"),
            metadata.get("workspace"),
            metadata.get("project_name"),
            metadata.get("turn_count", len(metadata.get("turns", []))),
            extraction.get("summary"),
            ", ".join(extraction.get("topics") or []),
        ),
    )
    conversation_id = cursor.lastrowid

    # Insert turns
    for i, turn in enumerate(metadata.get("turns", [])):
        cursor = conn.execute(
            """
            INSERT INTO conversation_turns (
                conversation_id, turn_index, timestamp, speaker,
                content, content_length, has_code, has_tool_use
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conversation_id,
                i,
                turn.get("timestamp", ""),
                turn["speaker"],
                turn["content"],
                len(turn["content"]),
                1 if turn.get("has_code") else 0,
                1 if turn.get("has_tool_use") else 0,
            ),
        )

    # Link topics (reuse existing topics table)
    for topic_name in extraction.get("topics") or []:
        topic_id = find_or_create_topic(conn, topic_name)
        conn.execute(
            "INSERT OR IGNORE INTO conversation_topics (conversation_id, topic_id) VALUES (?, ?)",
            (conversation_id, topic_id),
        )

    # Load decisions (linked to conversation, not email)
    for decision in extraction.get("decisions") or []:
        if isinstance(decision, dict) and decision.get("decision"):
            decided_by = decision.get("decided_by")
            if isinstance(decided_by, list):
                decided_by = ", ".join(str(d) for d in decided_by)
            conn.execute(
                """
                INSERT INTO decisions (decision, decided_by, conversation_turn_id)
                VALUES (?, ?, (SELECT id FROM conversation_turns
                              WHERE conversation_id = ? ORDER BY turn_index DESC LIMIT 1))
                """,
                (redact_secrets(decision["decision"]), decided_by, conversation_id),
            )

    # Load action items
    for action in extraction.get("action_items") or []:
        if isinstance(action, dict) and action.get("task"):
            owner = action.get("owner")
            if isinstance(owner, list):
                owner = ", ".join(str(o) for o in owner)
            conn.execute(
                """
                INSERT INTO action_items (task, owner, deadline, status, conversation_turn_id)
                VALUES (?, ?, ?, 'open',
                        (SELECT id FROM conversation_turns
                         WHERE conversation_id = ? ORDER BY turn_index DESC LIMIT 1))
                """,
                (redact_secrets(action["task"]), owner, action.get("deadline"), conversation_id),
            )

    # Load key facts
    for fact in _as_string_list(extraction.get("key_facts")):
        if fact:
            conn.execute(
                """
                INSERT INTO key_facts (fact, conversation_turn_id)
                VALUES (?, (SELECT id FROM conversation_turns
                           WHERE conversation_id = ? ORDER BY turn_index DESC LIMIT 1))
                """,
                (redact_secrets(fact), conversation_id),
            )

    # Store preferences and technical decisions as key_facts with prefix
    # Conversation extractions are read from disk without parse_extraction, and
    # files written before it normalised these lists hold dict items (stored as
    # a repr) or nulls (which stopped every conversation load).
    # Only the owner states his preferences: a session with no turn he typed (an
    # agent session, staged only with --include-agents) keeps none, whatever the
    # model returned, since the prompt's rule is an instruction and not a control.
    owner_spoke = any(turn.get("speaker") == "user" for turn in metadata.get("turns", []))
    preferences = extraction.get("preferences_expressed") if owner_spoke else None
    for pref in _as_string_list(preferences):
        if pref:
            conn.execute(
                """
                INSERT INTO key_facts (fact, conversation_turn_id)
                VALUES (?, (SELECT id FROM conversation_turns
                           WHERE conversation_id = ? ORDER BY turn_index DESC LIMIT 1))
                """,
                (redact_secrets(f"[PREFERENCE] {pref}"), conversation_id),
            )

    for tech in _as_string_list(extraction.get("technical_decisions")):
        if tech:
            conn.execute(
                """
                INSERT INTO key_facts (fact, conversation_turn_id)
                VALUES (?, (SELECT id FROM conversation_turns
                           WHERE conversation_id = ? ORDER BY turn_index DESC LIMIT 1))
                """,
                (redact_secrets(f"[TECHNICAL] {tech}"), conversation_id),
            )

    return True


def _header_addresses(metadata: dict) -> list[str]:
    """The To and Cc addresses the staged email carries."""
    people = (metadata.get("to_recipients", metadata.get("to")) or []) + (
        metadata.get("cc_recipients", metadata.get("cc")) or []
    )
    return [p["address"] for p in people if isinstance(p, dict) and p.get("address")]


def _header_people(metadata: dict) -> dict[str, str]:
    """The name each address in the headers (sender, To, Cc) is shown with, by the address
    folded to lower case; the address itself when no name is shown."""
    sender = metadata.get("sender") or {}
    entries = [sender] + (metadata.get("to_recipients", metadata.get("to")) or [])
    entries += metadata.get("cc_recipients", metadata.get("cc")) or []
    out: dict[str, str] = {}
    for entry in entries:
        if isinstance(entry, dict) and entry.get("address"):
            address = str(entry["address"]).strip()
            out.setdefault(address.lower(), str(entry.get("name") or address))
    return out


def _named_people(
    extraction: dict, metadata: dict
) -> list[tuple[str, str | None, list, tuple[str, ...]]]:
    """(name, address or None, roles, names) of each person the model named; `names` are
    every name the extraction gives them (the name stored, and in schema v2 its name as
    written and in Latin letters), by which a commitment's giver or receiver is found.

    Schema v1 names them in `people_roles`, a role or a list of roles by name. Schema v2
    (src/extract/schema_v2.py) lists them in `people`, each with its name as written, its
    name in Latin letters, an address and one role. The model's address is taken only
    when it is one of the email's own header addresses, and then the person is the
    header's: its name as the headers show it, so a name the model transliterated or
    wrote in the body never becomes anyone's name on record. Any other address is
    dropped, since a body can carry a planted one, and the person is looked up by name
    in the headers as v1 does, its name as written first, then its Latin form. The Latin
    name has no column yet; it stays in the extraction file. A v2 extraction is known by
    its `extraction_schema` mark, never by a `people` key: v1's parser keeps keys it does
    not know.
    """
    people = extraction.get("people")
    if extraction.get("extraction_schema") == 2 and isinstance(people, list):
        headers = _header_people(metadata)
        out: list[tuple[str, str | None, list, tuple[str, ...]]] = []
        for person in people:
            if not isinstance(person, dict):
                continue
            written = str(person.get("name_as_written") or "").strip()
            latin = str(person.get("name_latin") or "").strip()
            if not (written or latin):
                continue
            role = person.get("role")
            roles = [role if isinstance(role, str) else ""]
            address = str(person.get("email") or "").strip().lower()
            if address not in headers:
                found = (written and _find_person_email(written, metadata)) or (
                    latin and _find_person_email(latin, metadata)
                )
                address = str(found or "").strip().lower()
            names = tuple(n for n in (written, latin) if n)
            if address in headers:
                out.append((headers[address], address, roles, (headers[address], *names)))
            else:
                out.append((written or latin, None, roles, names))
        return out

    people_roles = extraction.get("people_roles", {})
    if not isinstance(people_roles, dict):
        return []
    named: list[tuple[str, str | None, list, tuple[str, ...]]] = []
    for person_name, roles in people_roles.items():
        # Try to get email from recipients
        person_email = _find_person_email(person_name, metadata)
        # Add roles (could be string or list)
        roles = [roles] if isinstance(roles, str) else roles
        named.append((person_name, person_email, roles, (person_name,)))
    return named


def _find_person_email(person_name: str, metadata: dict) -> str | None:
    """Find email address for a person from metadata recipients.

    Args:
        person_name: Name to search for
        metadata: Email metadata with to/cc/sender fields

    Returns:
        Email address if found, None otherwise
    """
    name_lower = person_name.lower()

    # Check sender. A name staged as null is a key that holds None, which
    # .get()'s default does not replace.
    sender = metadata.get("sender", {})
    if (sender.get("name") or "").lower() == name_lower:
        return sender.get("address")

    # Check recipients
    for recipient in metadata.get("to_recipients", metadata.get("to", [])) + metadata.get(
        "cc_recipients", metadata.get("cc", [])
    ):
        if (recipient.get("name") or "").lower() == name_lower:
            return recipient.get("address")

    return None
