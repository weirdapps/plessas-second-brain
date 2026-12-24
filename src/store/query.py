"""Query interface for the second-brain knowledge store.

Provides rich query functions for the /recall skill to search emails, topics,
people, decisions, and action items. All queries return structured results
optimized for CLI display.
"""

import json
import logging
import sqlite3
from collections.abc import Hashable
from typing import Any

from src.config import USER_EMAIL_PATTERN
from src.store import envelope, pages, ranking, sender_trust
from src.store.calendar_query import utc_bound
from src.store.consolidate import current_sql, history_left_out, open_status_sql
from src.store.cross_script import NameForms, name_forms
from src.store.entities import entity_person_ids
from src.store.fusion import reciprocal_rank_fusion
from src.store.greek import register_sql_functions, search_fold
from src.store.item_cleanup import not_boilerplate_sql
from src.store.normalizer import normalize_topic
from src.store.ordering import (
    EMAIL_DATE,
    ISO_DATE,
    PARENT_DATE,
    action_order,
    decision_date,
    decision_dates,
    decision_order,
    fact_order,
    parent_dates,
    today_sql,
)
from src.store.owner import owner_address_sql
from src.store.schema import subject_to_conversation_id
from src.store.source_class import class_counts, visible_sql, with_source_class
from src.store.topic_canon import family_of_matching_sql

# The emails of every people row of a person's entity (src/store/entities.py), given their
# ids as a JSON list.
_ENTITY_EMAILS = (
    "(SELECT email_id FROM email_people WHERE person_id IN (SELECT value FROM json_each(?)))"
)

logger = logging.getLogger(__name__)

# An agent session: none of its turns is the owner's and some are another's
# (src/export/conversation_export.py), a teammate's or a subagent's session or one
# the owner typed nothing into. A conversation stored with no turns says nothing
# either way. The unary + keeps SQLite on the conversation_id index. `c` is the
# conversations row.
AGENT_SESSION = (
    "(NOT EXISTS (SELECT 1 FROM conversation_turns k WHERE k.conversation_id = c.id"
    " AND +k.speaker = 'user')"
    " AND EXISTS (SELECT 1 FROM conversation_turns k WHERE k.conversation_id = c.id"
    " AND +k.speaker = 'agent'))"
)


def name_like_sql(conn: sqlite3.Connection, column: str, name: str, params: list) -> str:
    """The condition that a free-text name column (an action's owner, a decision's
    decided_by) holds `name`, in either script; its values go onto `params`.

    The column is what the model wrote, Greek in one item and Latin in the next: a folded
    LIKE found 174 actions for one person's surname in Latin and 179 in Greek, of the
    349 that were theirs. Every word must be there, as written or in a form the store's names give it in
    the other script (cross_script.name_forms).
    """
    folded = search_fold(name)
    params.append(f"%{folded}%")
    phrase = f"sb_fold({column}) LIKE ?"
    forms = name_forms(conn)
    words = folded.split()
    spellings = [(word, *forms.alternatives(word)[:3]) for word in words] if forms else []
    if not any(len(group) > 1 for group in spellings):
        return phrase
    each = []
    for group in spellings:
        each.append("(" + " OR ".join(f"sb_fold({column}) LIKE ?" for _ in group) + ")")
        params.extend(f"%{spelling}%" for spelling in group)
    return f"({phrase} OR ({' AND '.join(each)}))"


def owner_item_sql(alias: str) -> str:
    """The condition that leaves out a decision or action taken from an agent session,
    as every read of conversations leaves those sessions out: what a subagent told its
    lead to do is not what the owner owes or decided, and `read` refuses its parent."""
    return (
        f"({alias}.conversation_turn_id IS NULL OR NOT EXISTS ("
        "SELECT 1 FROM conversation_turns act JOIN conversations c ON c.id = act.conversation_id"
        f" WHERE act.id = {alias}.conversation_turn_id AND {AGENT_SESSION}))"
    )


# The loader threads an email with no conversation id and no references by the
# hash of its normalized subject, so every blank subject shares this id: 92
# unrelated emails on the replica.
_BLANK_SUBJECT_THREAD = subject_to_conversation_id("")

# The thread an email row belongs to, for one row per thread and for the thread
# view: NULL for an email with none (no id, a blank one, the blank-subject hash),
# and for News, whose conversation_id is a day per pipeline rather than a thread.
# Anything else is the id as stored, which is what query_thread selects on.
_THREAD = (
    "CASE WHEN e.mailbox_name = 'News' OR TRIM(e.conversation_id) = '' "
    f"OR e.conversation_id = '{_BLANK_SUBJECT_THREAD}' THEN NULL ELSE e.conversation_id END"
)


def _sanitize_fts5_query(keyword: str, names: NameForms | None = None) -> str:
    """Sanitize a keyword for safe FTS5 MATCH queries.

    FTS5 has special syntax characters (*, ", OR, AND, NOT, NEAR, -, ^, :)
    that can cause unexpected behavior or errors. This splits the input on
    whitespace and wraps each token in double quotes — defanging operators
    while preserving FTS5's implicit AND semantics across tokens (every token
    must appear somewhere in the row).

    Stopwords are dropped when anything else is left, as the folded buckets
    drop them: a question holds words no row does ('what', 'the', 'για'), and
    requiring them flagged every full-text answer partial.

    A Greek word with a stem (greek.query_stem) is the word or its stem as a
    prefix term, and the terms are then joined by an explicit AND. With `names`
    (cross_script.name_forms), a name word is also its forms in the other script.

    Examples:
        "Mylonas"             -> '"Mylonas"'
        "earnings release"    -> '"earnings" "release"'   (both required)
        "ACME Q1 2026"         -> '"ACME" "Q1" "2026"'      (all three required)
        "what about the ACME" -> '"ACME"'
        "ACME κάρτες"         -> '"ACME" AND ("καρτες" OR "καρτ"*)'
        ""                    -> '""'                     (matches nothing)
    """
    from src.store.greek import is_stopword

    words = keyword.split()
    if not words:
        return '""'
    kept = [w for w in words if not is_stopword(w)] or words
    return _all_of([_fts5_word(w, names) for w in kept])


def fts5_quote(text: str) -> str:
    """Text as one FTS5 string: internal double quotes doubled, NUL dropped. SQLite ends
    a string at a NUL, so a query holding one failed every search with "unterminated
    string" instead of matching."""
    return '"' + text.replace("\x00", "").replace('"', '""') + '"'


def _fts5_word(word: str, names: NameForms | None = None) -> str:
    """One query word in FTS5 syntax: its folded form quoted, with its stem beside it
    as a prefix term when it has one (greek.query_stem), and with `names` the word's
    forms in the other script when it is a name word (cross_script), any one matching."""
    # Fold Greek accents to match how the index stores them (schema v20). Both
    # sides fold, so an accented query still works: folding it yields the same
    # form the index holds. Without this the index would be folded and the query
    # would not, which is the strictly worse version of the bug being fixed.
    from src.store.greek import fold, query_stem

    # Escape any internal double quotes per FTS5 phrase syntax
    exact = fts5_quote(fold(word))
    stem = query_stem(word)
    terms = [exact] + ([f'"{stem}"*'] if stem else [])
    for form in names.alternatives(word) if names else ():
        form_stem = query_stem(form)
        terms.append(f'"{form_stem}"*' if form_stem else f'"{form}"')
    terms = list(dict.fromkeys(terms))
    return terms[0] if len(terms) == 1 else "(" + " OR ".join(terms) + ")"


def _all_of(terms: list[str]) -> str:
    """Every term required. FTS5 reads two phrases side by side as AND, but a group in
    parentheses after a phrase is a syntax error, so a group asks for an explicit AND."""
    return (" AND " if any(term.startswith("(") for term in terms) else " ").join(terms)


def _any_token_fts5_query(keyword: str, names: NameForms | None = None) -> str | None:
    """An FTS5 expression matching ANY meaningful token, or None if there is none.

    Every token required is right for the short queries people type, and wrong
    for the long, reformulated, mixed-language ones agents write: about half of
    those found nothing. Searches retry with this when the strict form finds
    nothing. None for a single-token query, where "any" would equal "all", and
    when no token survives search_tokens (stopwords, numbers, short words).
    """
    from src.store.greek import fold, search_tokens

    if len(fold(keyword).split()) < 2:
        return None
    tokens = search_tokens(keyword)
    if not tokens:
        return None
    return " OR ".join(_fts5_word(token, names) for token in tokens)


def fts5_query_variants(keyword: str, names: NameForms | None = None) -> list[tuple[str, bool]]:
    """(MATCH expression, partial) pairs to try in order: every token, then any.

    A caller stops at the first variant that returns rows, or (the email searches)
    tops a short page up from the next, and flags the rows of the any-token one
    with partial_match. `names` (cross_script.name_forms of the store searched)
    adds each name word's forms in the other script.
    """
    variants = [(_sanitize_fts5_query(keyword, names), False)]
    loose = _any_token_fts5_query(keyword, names)
    if loose:
        variants.append((loose, True))
    return variants


def fts5_phrase(keyword: str) -> str:
    """The query as one FTS5 phrase: its words side by side, in order.

    A word with a stem (greek.query_stem) is its stem as a prefix, so the phrase holds
    in any inflection: "πιστωτικές κάρτες" finds "πιστωτικών καρτών". Without a stem
    the phrase is the folded query quoted whole, as it always was. A word with no
    letter or digit is left out: a phrase element holding no token matches nothing.
    """
    from src.store.greek import fold, query_stem

    words = [w for w in keyword.split() if any(c.isalnum() for c in w)]
    stems = [query_stem(w) for w in words]
    if not any(stems):
        return fts5_quote(fold(keyword))
    return " + ".join(
        f'"{stem}"*' if stem else fts5_quote(fold(word))
        for word, stem in zip(words, stems, strict=True)
    )


def _mark_partial(rows: list[dict], partial: bool) -> list[dict]:
    if partial:
        for row in rows:
            row["partial_match"] = True
    return rows


def _has_attachment_fts(conn: sqlite3.Connection) -> bool:
    """Whether attachment_content_fts exists in this DB.

    Older DBs created before the attachment-extraction feature lack it;
    keyword search must skip the attachment branch in that case.
    """
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='attachment_content_fts'"
        ).fetchone()
        is not None
    )


def _has_subject_index(conn: sqlite3.Connection) -> bool:
    """Whether emails_fts indexes the subject (schema v22).

    A replica runs whatever code its checkout holds against whatever database it
    last pulled, and the two do not move together: newer code must still search
    a store the producer has not migrated yet.
    """
    return any(r[1] == "subject_f" for r in conn.execute("PRAGMA table_info(emails_fts)"))


def query_thread(conn: sqlite3.Connection, email_id: int, limit: int = 50) -> list[dict]:
    """Get the conversation thread for an email.

    Given an email_id, finds its conversation_id and returns the emails in that
    conversation ordered chronologically. A thread longer than `limit` gives the
    `limit` emails centred on this one: the oldest could leave it out, and a
    search usually hits a recent one. An email with no thread (_THREAD: News, no
    or a blank conversation id) is a thread of one; an unknown id gives [].

    Args:
        conn: Database connection
        email_id: ID of any email in the thread
        limit: Maximum number of results to return

    Returns:
        List of dicts with keys: email_id, date, subject, summary,
        sender_name, sender_address, sentiment, source_class, and the row
        envelope (src/store/envelope.py). A thread asked for by id comes back
        whole, whatever its class.
    """
    row = conn.execute(f"SELECT {_THREAD} FROM emails e WHERE e.id = ?", (email_id,)).fetchone()
    if not row:
        return []
    thread = row[0]
    ids = (
        [
            r[0]
            for r in conn.execute(
                "SELECT id FROM emails WHERE conversation_id = ? ORDER BY date_received ASC, id ASC",
                (thread,),
            )
        ]
        if thread is not None
        else [email_id]
    )
    if 0 <= limit < len(ids):
        at = ids.index(email_id) if email_id in ids else len(ids) - 1
        start = max(0, min(at - limit // 2, len(ids) - limit))
        ids = ids[start : start + limit]

    cursor = conn.execute(
        """
        SELECT
            id as email_id,
            date_received as date,
            subject,
            summary,
            sender_name,
            sender_address,
            sentiment
        FROM emails
        WHERE id IN (SELECT value FROM json_each(?))
        ORDER BY date_received ASC, id ASC
        """,
        (json.dumps(ids),),
    )
    return envelope.emails(conn, with_source_class(conn, [dict(r) for r in cursor.fetchall()]))


def count_thread(conn: sqlite3.Connection, email_id: int) -> int:
    """How many emails query_thread's thread holds, however many it returned: 1
    for an email with no thread, 0 for an unknown id."""
    row = conn.execute(f"SELECT {_THREAD} FROM emails e WHERE e.id = ?", (email_id,)).fetchone()
    if not row:
        return 0
    if row[0] is None:
        return 1
    return conn.execute(
        "SELECT COUNT(*) FROM emails WHERE conversation_id = ?", (row[0],)
    ).fetchone()[0]


# A person filter picks its plan by how many emails the people it means are on.
# Walking emails newest first until LIMIT suits the mailbox owner, who is on
# nearly every email; collecting and sorting all of theirs took 0.4 s. For
# anyone else the walk can cover the whole mailbox: a name that fits hundreds of
# rarely emailed people took 0.8-1.3 s on the replica. Up to this many links,
# their emails are collected and sorted instead. Someone on many emails, all of
# them old, still gets the walk; reading each email's few links, it costs about
# 50 ms over 100K emails.
DENSE_PERSON_LINKS = 5000

# The people a filter means, as a CTE over a JSON list of their ids.
_IDS_CTE = "WITH ids(id) AS MATERIALIZED (SELECT value FROM json_each(?)) "


def _person_ids(conn: sqlite3.Connection, name_or_email: str) -> list[int]:
    """Every person a name or an address means, each name folded once.

    Folded in a pass of its own over people: inside the email query, joined
    through email_people, SQLite could fold once per link (1.3M rows).
    """
    if not any(ch.isalnum() for ch in search_fold(name_or_email)):
        return []  # '%', '_' and '.' fit everyone
    if "@" in name_or_email:
        sql = "SELECT id FROM people WHERE LOWER(email) = LOWER(?)"
        arg = name_or_email.strip()
    else:
        sql = "SELECT id FROM people WHERE sb_fold(name) LIKE ?"
        arg = f"%{search_fold(name_or_email)}%"
    return [row[0] for row in conn.execute(sql, (arg,))]


def _linked_to_ids(conn: sqlite3.Connection, ids_json: str) -> str:
    """A WHERE clause for emails linked to `ids`, planned by DENSE_PERSON_LINKS."""
    links = conn.execute(
        _IDS_CTE
        + "SELECT COUNT(*) FROM (SELECT 1 FROM email_people WHERE person_id IN ids LIMIT ?)",
        (ids_json, DENSE_PERSON_LINKS + 1),
    ).fetchone()[0]
    if links > DENSE_PERSON_LINKS:
        # The unary + stops SQLite probing every id for every email: it reads the
        # email's few links and looks each one up in ids instead.
        return (
            "EXISTS (SELECT 1 FROM email_people ep "
            "WHERE ep.email_id = e.id AND +ep.person_id IN ids)"
        )
    return "e.id IN (SELECT email_id FROM email_people WHERE person_id IN ids)"


def query_by_person(
    conn: sqlite3.Connection,
    name_or_email: str,
    limit: int = 20,
    *,
    include_news: bool = False,
    include_automation: bool = False,
) -> list[dict]:
    """Find emails involving a person (as sender, recipient, or mentioned in people_roles).

    Searches by partial name match (case-insensitive) or exact email address match.

    Args:
        conn: Database connection
        name_or_email: Person's name (partial match OK) or email address
        limit: Maximum number of results to return
        include_news, include_automation: Include news items and the owner's
            automation mail, left out by default (src/store/source_class.py)

    Returns:
        List of dicts with keys: email_id, date, subject, summary, person_role,
        sentiment, source_class
    """
    register_sql_functions(conn)  # sb_fold et al., whoever opened conn
    ids = _person_ids(conn, name_or_email)
    if not ids:
        return []
    ids_json = json.dumps(ids)
    # One row per email. person_role is one of the roles they hold on it, sender
    # first: the lowest in sort order used to win, so 'recipient' hid 'sender'.
    query = (
        _IDS_CTE
        + """
        SELECT
            e.id as email_id,
            e.date_received as date,
            e.subject,
            e.summary,
            (SELECT ep.role_in_email FROM email_people ep
              WHERE ep.email_id = e.id AND +ep.person_id IN ids
              ORDER BY ep.role_in_email <> 'sender', ep.role_in_email LIMIT 1) as person_role,
            e.sentiment
        FROM emails e
        WHERE """
        + _linked_to_ids(conn, ids_json)
        + f"""
          AND {visible_sql(conn, "e.id", include_news, include_automation)}
        ORDER BY e.date_received DESC
        LIMIT ?
    """
    )
    return with_source_class(conn, [dict(row) for row in conn.execute(query, (ids_json, limit))])


def query_by_topic(
    conn: sqlite3.Connection,
    topic: str,
    limit: int = 20,
    *,
    include_news: bool = False,
    include_automation: bool = False,
) -> list[dict]:
    """Find emails tagged with a topic.

    Matches against normalized topic name (partial match OK).

    Args:
        conn: Database connection
        topic: Topic name (partial match OK)
        limit: Maximum number of results to return
        include_news, include_automation: Include news items and the owner's
            automation mail, left out by default (src/store/source_class.py)

    Returns:
        List of dicts with keys: email_id, date, subject, summary, topic, source_class
    """
    query = f"""
        SELECT DISTINCT
            e.id as email_id,
            e.date_received as date,
            e.subject,
            e.summary,
            t.display_name as topic
        FROM emails e
        JOIN email_topics et ON e.id = et.email_id
        JOIN topics t ON et.topic_id = t.id
        WHERE t.name LIKE ?
          AND {visible_sql(conn, "e.id", include_news, include_automation)}
        ORDER BY e.date_received DESC
        LIMIT ?
    """

    # Normalize search term
    topic_normalized = normalize_topic(topic)
    params = (f"%{topic_normalized}%", limit)

    cursor = conn.execute(query, params)
    return with_source_class(conn, [dict(row) for row in cursor.fetchall()])


def query_by_keyword(
    conn: sqlite3.Connection,
    keyword: str,
    limit: int = 20,
    search_content_only: bool = False,
    *,
    include_news: bool = False,
    include_automation: bool = False,
    classes: tuple[str, ...] | None = None,
    probe: bool = False,
) -> list[dict]:
    """Full-text search using FTS5 on email subjects, summaries, content, key facts
    and attachments.

    Args:
        conn: Database connection
        keyword: Search keyword or phrase
        limit: Maximum number of results to return
        search_content_only: When True, only match against the content column
        include_news, include_automation: Include news items and the owner's
            automation mail, left out by default (src/store/source_class.py)
        classes: Only emails of these source classes (a search's `kinds`,
            envelope.classes_for), applied in the query before its limit
        probe: Rows for counting only (a tool's `excluded`): each match's
            email_id, source and source_class by the stage waterfall, which stops
            once its page is full, with no snippet of an attachment, no
            thread_matches, no summary filled in and no envelope

    Returns:
        List of dicts with keys: email_id, date, subject, summary, snippet, source,
        source_class, where source is 'subject', 'summary', 'content', 'mixed'
        (every word, but across those three fields), 'key_fact' or 'attachment';
        a row whose thread has more than one email matching across its subject,
        summary and body adds thread_matches, that count. source is the first
        stage, in that order, that matched the row's thread. Every stage is ranked
        on its own and the stages fused with recency (_keyword_fused); one row a
        series of dated subjects, a set of unthreaded documents of one subject, or
        one file mailed to several threads, with older_editions and editions. A row
        with no summary of its own (a document) carries its attachment's.
        BRAIN_QUERY_RANKING=relevance keeps the stage waterfall (_keyword_waterfall). When fewer
        rows than `limit` carry every token, rows matching any meaningful token fill
        the rest of the page after them, each flagged partial_match, none repeating
        an email, an edition or a thread already shown. Each row carries the envelope
        (src/store/envelope.py), matched_in repeating source.
    """
    visible = visible_sql(conn, "e.id", include_news, include_automation, classes)
    fused = ranking.fused_ranking() and not probe
    page: list[dict] = []
    # What the page already shows, so a later variant adds no row of it: its emails,
    # their older editions, and their threads.
    shown_ids: set[int] = set()
    shown_threads: set[str] = set()
    for expression, partial in fts5_query_variants(keyword, name_forms(conn)):
        room = limit - len(page)
        if room <= 0:
            break
        # The any-word variant matches every full match again: ask for enough to fill
        # the page after they are dropped.
        want = limit + len(page) if page else limit
        if fused:
            results, thread_of = _keyword_fused(
                conn, expression, want, search_content_only, visible, keyword
            )
        else:
            results, thread_of = _keyword_waterfall(
                conn, expression, want, search_content_only, visible
            )
        if page:
            results = [
                r
                for r in results
                if r["email_id"] not in shown_ids
                and thread_of.get(r["email_id"]) not in shown_threads
                and not shown_ids.intersection(r.get("editions") or ())
            ]
        results = results[:room]
        if not results:
            continue
        for r in results:
            shown_ids.add(r["email_id"])
            shown_ids.update(r.get("editions") or ())
            if r["email_id"] in thread_of:
                shown_threads.add(thread_of[r["email_id"]])
        if probe:
            for r in results:
                r.pop("content_id", None)
        else:
            _count_thread_matches(conn, expression, results, thread_of, search_content_only)
            _attachment_snippets(conn, expression, results)
        page.extend(_mark_partial(results, partial))
    if not page:
        return []
    if probe:
        return with_source_class(conn, page)
    document_summaries(conn, page)
    return envelope.emails(conn, with_source_class(conn, page))


def _attachment_snippets(conn: sqlite3.Connection, expression: str, rows: list[dict]) -> None:
    """The snippet of each row the attachment stage found, for the rows shown only, in
    one query; the stage's content_id leaves every row."""
    wanted = {r["content_id"]: r for r in rows if r.get("content_id") is not None}
    for r in rows:
        r.pop("content_id", None)
    if not wanted:
        return
    found = conn.execute(
        "SELECT rowid, snippet(attachment_content_fts, 0, '<b>', '</b>', '...', 30)"
        " FROM attachment_content_fts WHERE attachment_content_fts MATCH ?"
        " AND rowid IN (SELECT value FROM json_each(?))",
        (expression, json.dumps(sorted(wanted))),
    )
    for content_id, snippet in found:
        wanted[content_id]["snippet"] = snippet


# The keyword stages, in the order a waterfall fills a page and a fused row names the
# stage that found it first.
_STAGES = ("subject", "summary", "content", "mixed", "key_fact", "attachment")


def _count_thread_matches(
    conn: sqlite3.Connection,
    expression: str,
    rows: list[dict],
    thread_of: dict[int, str],
    search_content_only: bool,
) -> None:
    """Add thread_matches to each row whose thread has more than one email matching.

    The row shown stands for all of its thread's matches, in any field: a reply chain
    holds the words in one subject or summary and in every quoting body, and half the
    corpus is threaded by subject alone (recurring reports). Say how many matched, so a
    caller knows to open email_thread. Counted for the page shown, after the cut.
    """
    shown = {thread_of[r["email_id"]] for r in rows if r["email_id"] in thread_of}
    if not shown:
        return
    counts = _matching_emails_per_thread(conn, expression, shown, search_content_only)
    for r in rows:
        matched = counts.get(thread_of.get(r["email_id"]), 0)
        if matched > 1:
            r["thread_matches"] = matched


# Leaves out the threads already on the page: in the query, not after it, since
# skipped after the LIMIT they used it up. One parameter, a JSON list.
_NOT_TAKEN = f"AND COALESCE({_THREAD}, '') NOT IN (SELECT value FROM json_each(?))"


def _best_of_each_thread(rank: str, then: str = "") -> str:
    """Numbers each thread's rows by `rank`, so nth = 1 is its best match.

    Equal ranks go to the newest email, as a subject match does, then to `then`
    (the newest attachment of one email). An email with no thread partitions by
    its id, an integer, which no conversation_id (always text) can equal. SQLite
    refuses snippet() in a query with a window function, so the sources that
    need one pick their rows first, in a CTE, and take the snippet in the query
    around it.
    """
    order = f"{rank}, e.date_received DESC, e.id DESC" + (f", {then}" if then else "")
    return f"ROW_NUMBER() OVER (PARTITION BY COALESCE({_THREAD}, e.id) ORDER BY {order})"


# Up to this many emails in the page's threads, their matches are counted one
# full-text seek per email; past it, from one pass over each column's matches.
_SEEKS_UP_TO = 200


def _matching_emails_per_thread(
    conn: sqlite3.Connection, expression: str, keys: set, search_content_only: bool
) -> dict:
    """Thread key -> how many of its emails match `expression` across the subject,
    the summary and the body, as the waterfall's whole-row stage matches them (the
    body alone for a content-only search). A whole-row match holds every
    single-column one, so it counts each stage's matches too.

    The page's threads are read through the conversation_id index, then their
    emails are checked one seek each, or, past _SEEKS_UP_TO emails, against one
    pass over the matches. On the replica a page's threads hold 2 to 122 emails:
    seeks take 0 to 5 ms, a pass 22 to 111 ms. A seek costs 0.03 to 1 ms by the
    query, so 20 threads of 700 emails took 1.6 to 14 s by seeks and 20 to 87 ms
    in one pass; the counts are the same.
    """
    columns = ["emails_fts.content_f" if search_content_only else "emails_fts"]
    members = (
        "SELECT e.id AS id, j.value AS thread FROM json_each(?) j "
        f"JOIN emails e ON e.conversation_id = j.value AND {_THREAD} = j.value"
    )
    threads = json.dumps(sorted(keys))
    (count,) = conn.execute(f"SELECT COUNT(*) FROM ({members})", (threads,)).fetchone()
    if count <= _SEEKS_UP_TO:
        matched = " OR ".join(
            f"EXISTS (SELECT 1 FROM emails_fts WHERE emails_fts.rowid = m.id AND {column} MATCH ?)"
            for column in columns
        )
    else:
        matched = (
            "m.id IN ("
            + " UNION ".join(
                f"SELECT rowid FROM emails_fts WHERE {column} MATCH ?" for column in columns
            )
            + ")"
        )
    rows = conn.execute(
        f"WITH m AS ({members}) SELECT m.thread, COUNT(*) FROM m WHERE {matched} GROUP BY m.thread",
        (threads, *[expression] * len(columns)),
    )
    return dict(rows)


def thread_keys(conn: sqlite3.Connection, email_ids) -> dict:
    """Each email's thread as keyword search counts threads (_THREAD), by id;
    None for an email with none."""
    rows = conn.execute(
        f"SELECT e.id, {_THREAD} FROM emails e WHERE e.id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(email_ids)),),
    )
    return {row[0]: row[1] for row in rows}


# --- the keyword stages ---------------------------------------------------------------------
#
# Each stage is one MATCH over one source, one row per thread, best match first. The
# subject stage takes (expression, cap); the others (expression, taken, cap) and, the
# ones that pick their rows before a snippet, the expression again. `taken` is the JSON
# list of threads already on a waterfall's page (_NOT_TAKEN); a fused search passes "[]".


def _stage_sql(conn: sqlite3.Connection, stage: str, visible: str) -> str:
    """The query of one keyword stage, its conditions in place."""
    if stage == "subject":
        # The words someone remembers an email by, and until v22 not indexed at all.
        # snippet() is not needed; the subject is the row. The thread ranks by its best
        # match and is shown by its newest email, where it stands now; within a thread
        # the ranks differ only by how many RE:/FW: prefixes a subject carries. Equal
        # ranks (a recurring subject) go newest first.
        return f"""
            SELECT email_id, date, subject, summary, snippet, source, thread FROM (
                SELECT
                    e.id as email_id,
                    e.date_received as date,
                    e.subject,
                    e.summary,
                    e.subject as snippet,
                    'subject' as source,
                    {_THREAD} as thread,
                    MIN(emails_fts.rank) OVER t as score,
                    ROW_NUMBER() OVER (t ORDER BY e.date_received DESC, e.id DESC) as nth
                FROM emails_fts
                JOIN emails e ON e.id = emails_fts.rowid
                WHERE emails_fts.subject_f MATCH ? AND {visible}
                WINDOW t AS (PARTITION BY COALESCE({_THREAD}, e.id))
            )
            WHERE nth = 1
            ORDER BY score, date DESC, email_id DESC
            LIMIT ?
        """
    if stage == "summary":
        # Ranked by FTS5 BM25 relevance (ORDER BY rank), not recency. rank is only
        # comparable within a single MATCH query, so each source is ranked on its own.
        return f"""
            SELECT email_id, date, subject, summary, snippet, source, thread FROM (
                SELECT
                    e.id as email_id,
                    e.date_received as date,
                    e.subject,
                    e.summary,
                    e.summary as snippet,
                    'summary' as source,
                    {_THREAD} as thread,
                    emails_fts.rank as score,
                    {_best_of_each_thread("emails_fts.rank")} as nth
                FROM emails_fts
                JOIN emails e ON e.id = emails_fts.rowid
                -- Column names carry the _f suffix from schema v20: the FTS indexes
                -- the folded GENERATED columns, and an external-content FTS5's
                -- column names are by definition its content table's column names.
                WHERE emails_fts.summary_f MATCH ? {_NOT_TAKEN} AND {visible}
            )
            WHERE nth = 1
            ORDER BY score, date DESC, email_id DESC
            LIMIT ?
        """
    if stage in ("content", "mixed"):
        # The body, or the whole row: every word somewhere in the email, but not all in
        # one field. The commonest query names a person and a subject, and those split:
        # the name in the summary or the subject line, the subject words in the body.
        # Here and below, the page's picks are MATERIALIZED: as a co-routine SQLite ran
        # them again for every row the outer MATCH yields, so a stage cost the square of
        # its matches (17 s for one query on a replica whose picks took 15 ms), which
        # Greek stems, matching more forms, made common.
        column = "emails_fts.content_f" if stage == "content" else "emails_fts"
        return f"""
            WITH picked AS MATERIALIZED (
                SELECT email_id FROM (
                    SELECT
                        e.id as email_id,
                        emails_fts.rank as score,
                        e.date_received as date,
                        {_best_of_each_thread("emails_fts.rank")} as nth
                    FROM emails e
                    JOIN emails_fts ON emails_fts.rowid = e.id
                    WHERE {column} MATCH ? {_NOT_TAKEN} AND {visible}
                )
                WHERE nth = 1
                ORDER BY score, date DESC, email_id DESC
                LIMIT ?
            )
            SELECT
                e.id as email_id,
                e.date_received as date,
                e.subject,
                e.summary,
                snippet(emails_fts, 1, '<b>', '</b>', '...', 30) as snippet,
                '{stage}' as source,
                {_THREAD} as thread
            FROM emails e
            JOIN picked ON picked.email_id = e.id
            JOIN emails_fts ON emails_fts.rowid = e.id
            WHERE {column} MATCH ?
            ORDER BY rank, e.date_received DESC, e.id DESC
        """
    if stage == "key_fact":
        return f"""
            SELECT email_id, date, subject, summary, snippet, source, thread FROM (
                SELECT
                    e.id as email_id,
                    e.date_received as date,
                    e.subject,
                    e.summary,
                    kf.fact as snippet,
                    'key_fact' as source,
                    {_THREAD} as thread,
                    key_facts_fts.rank as score,
                    {_best_of_each_thread("key_facts_fts.rank")} as nth
                FROM key_facts_fts
                JOIN key_facts kf ON kf.id = key_facts_fts.rowid
                JOIN emails e ON e.id = kf.email_id
                WHERE key_facts_fts MATCH ? {_NOT_TAKEN} AND {visible} AND {not_boilerplate_sql(conn)}
            )
            WHERE nth = 1
            ORDER BY score, date DESC, email_id DESC
            LIMIT ?
        """
    # Attachment content (PDF/Office text + LLM summary), as the parent email row with
    # the matched filename and the file's content hash. The snippet is taken later, for
    # the rows shown (_attachment_snippets): it reads the extracted text, up to 2M
    # characters, about 6 ms a row on the replica.
    return f"""
        WITH picked AS MATERIALIZED (
            SELECT content_id FROM (
                SELECT
                    ac.id as content_id,
                    attachment_content_fts.rank as score,
                    e.date_received as date,
                    e.id as email_id,
                    {_best_of_each_thread("attachment_content_fts.rank", then="ac.id DESC")} as nth
                FROM attachment_content_fts
                JOIN attachment_content ac ON ac.id = attachment_content_fts.rowid
                JOIN attachments a ON a.id = ac.attachment_id
                JOIN emails e ON e.id = a.email_id
                WHERE attachment_content_fts MATCH ? {_NOT_TAKEN} AND {visible}
            )
            WHERE nth = 1
            ORDER BY score, date DESC, email_id DESC
            LIMIT ?
        )
        SELECT
            e.id as email_id,
            e.date_received as date,
            e.subject,
            e.summary,
            NULL as snippet,
            'attachment' as source,
            a.filename as attachment_filename,
            ac.id as content_id,
            a.sha256 as sha256,
            {_THREAD} as thread
        FROM attachment_content_fts
        JOIN picked ON picked.content_id = attachment_content_fts.rowid
        JOIN attachment_content ac ON ac.id = attachment_content_fts.rowid
        JOIN attachments a ON a.id = ac.attachment_id
        JOIN emails e ON e.id = a.email_id
        WHERE attachment_content_fts MATCH ?
        ORDER BY rank, e.date_received DESC, e.id DESC
    """


def _stages(conn: sqlite3.Connection, search_content_only: bool) -> list[str]:
    """The stages a search runs, in _STAGES order: a content-only search the body alone."""
    if search_content_only:
        return ["content"]
    skip = set()
    if not _has_subject_index(conn):
        skip.add("subject")
    if not _has_attachment_fts(conn):
        skip.add("attachment")
    return [s for s in _STAGES if s not in skip]


def _run_stage(
    conn: sqlite3.Connection,
    stage: str,
    expression: str,
    visible: str,
    taken: str,
    cap: int,
) -> list[dict]:
    """One stage's rows, best first, at most `cap`."""
    sql = _stage_sql(conn, stage, visible)
    if stage == "subject":
        params: tuple = (expression, cap)
    elif stage in ("summary", "key_fact"):
        params = (expression, taken, cap)
    else:
        params = (expression, taken, cap, expression)
    return [dict(row) for row in conn.execute(sql, params)]


def _keyword_waterfall(
    conn: sqlite3.Connection,
    safe_keyword: str,
    limit: int,
    search_content_only: bool,
    visible: str = "1",
) -> tuple[list[dict], dict[int, str]]:
    """query_by_keyword's source waterfall for one sanitized MATCH expression, and each
    row's thread: the ranking by relevance alone (BRAIN_QUERY_RANKING=relevance).

    One row per thread, from whichever source found the thread first: a thread's
    emails share its subject and quote each other, and one thread filled the
    page. email_thread shows the rest of it. `visible` is a condition on e, the
    email, that every source applies (source_class.visible_sql). The sources fill
    the page in _STAGES order, each ranked by its own BM25, and a source after the
    one that fills the page is not run.
    """
    results: list[dict] = []
    seen_ids: set[int] = set()
    taken_threads: set[str] = set()
    thread_of: dict[int, str] = {}

    # Every source asks for a whole page of threads not yet on it: of what it returns,
    # only an unthreaded email taken by an earlier source can be here already, so the
    # rest still fills the page, where asking only for the slots left gave them away.
    for stage in _stages(conn, search_content_only):
        if len(results) >= limit:
            break
        taken = json.dumps(sorted(taken_threads))
        for r in _run_stage(conn, stage, safe_keyword, visible, taken, limit):
            if len(results) >= limit:
                break
            thread = r.pop("thread", None)
            r.pop("sha256", None)
            if r["email_id"] in seen_ids:
                continue
            seen_ids.add(r["email_id"])
            if thread is not None:
                taken_threads.add(thread)
                thread_of[r["email_id"]] = thread
            results.append(r)
    return results, thread_of


# Each stage's weight in the fusion across stages, against 1 for the others: a subject
# match is the name an email is remembered by, so it counts twice, and the summary says
# what the email is about, where the body may only mention the words. The order the
# waterfall gave the stages, as a prior rather than a wall. The recency list counts at
# ranking.RECENCY_WEIGHT.
STAGE_WEIGHTS = {"subject": 2.0, "summary": 1.5}

# The classes whose unthreaded rows sharing a subject are one item (shell_key): mail
# and automation with no thread are separate emails that happen to share a subject.
_SHELL_CLASSES = frozenset({"document", "session_note", "news"})


def shell_key(row: dict) -> Hashable | None:
    """The key an unthreaded row shares with the others of its subject and source class:
    a standalone document's anchor, whose subject is its folder or site ('[Document]
    Research'), a session note, or a news item a second feed carried. None for a
    threaded row and for mail (_SHELL_CLASSES)."""
    if row.get("thread") is not None or row.get("source_class") not in _SHELL_CLASSES:
        return None
    subject = search_fold(row.get("subject") or "").strip()
    return ("shell", row.get("source_class"), subject) if subject else None


def _keyword_fused(
    conn: sqlite3.Connection,
    safe_keyword: str,
    limit: int,
    search_content_only: bool,
    visible: str,
    query: str,
) -> tuple[list[dict], dict[int, str]]:
    """query_by_keyword's ranking for one sanitized MATCH expression: every stage ranked
    on its own, fused by reciprocal rank fusion with a recency list, and each row's
    thread.

    Each stage gives its best `pool` threads (ranking.pool_size). A thread is one row,
    shown by the email of the first stage in _STAGES order that found it, which names
    that stage in `source`; it scores in every stage that found it, so an email matching
    in its summary, its body and its key facts is no longer placed after every subject
    match. Rows are one item on the page (src/store/ranking.py editions_ranked) when
    their subjects are dated editions of one series, when they are unthreaded rows of
    one subject and source class (shell_key: shown by the best match), and when an
    attachment-only match is the same file, by content hash, as another's.
    """
    pool = ranking.pool_size(limit)
    by_key: dict[Hashable, dict] = {}
    lists: list[list[Hashable]] = []
    weights: list[float] = []
    for stage in _stages(conn, search_content_only):
        ranked: list[Hashable] = []
        for r in _run_stage(conn, stage, safe_keyword, visible, "[]", pool):
            key = ("thread", r["thread"]) if r["thread"] is not None else ("email", r["email_id"])
            by_key.setdefault(key, r)
            ranked.append(key)
        if ranked:
            lists.append(ranked)
            weights.append(STAGE_WEIGHTS.get(stage, 1.0))
    if not by_key:
        return [], {}
    # The pool by the stages alone, best first: the order a shell's best member is read from.
    keys = [k for k, _ in reciprocal_rank_fusion(lists, weights=weights)]
    rows = [by_key[k] for k in keys]
    with_source_class(conn, rows)
    index = {k: n for n, k in enumerate(keys)}
    picked = ranking.editions_ranked(
        rows,
        limit,
        name=lambda r: r.get("subject"),
        date=lambda r: r.get("date"),
        ref=lambda r: r["email_id"],
        copy=lambda r: r.get("sha256") if r["source"] == "attachment" else None,
        same=shell_key,
        lists=[[index[k] for k in ranked] for ranked in lists],
        weights=weights,
        query=query,
        subject=True,
    )
    thread_of = {}
    for r in picked:
        thread = r.pop("thread", None)
        r.pop("sha256", None)
        r.pop("source_class", None)
        if thread is not None:
            thread_of[r["email_id"]] = thread
    return picked, thread_of


def document_summaries(conn: sqlite3.Connection, rows: list[dict]) -> None:
    """Give a row with no summary of its own its attachment's: a standalone document's
    anchor row holds none, and its file's summary is what it is about."""
    wanted = {r["email_id"]: r for r in rows if not (r.get("summary") or "").strip()}
    if not wanted:
        return
    found = conn.execute(
        """
        SELECT a.email_id, ac.summary FROM attachments a
        JOIN attachment_content ac ON ac.attachment_id = a.id
        WHERE a.email_id IN (SELECT value FROM json_each(?)) AND TRIM(COALESCE(ac.summary, '')) != ''
        ORDER BY a.id DESC
        """,
        (json.dumps(sorted(wanted)),),
    )
    for email_id, summary in found:
        wanted[email_id]["summary"] = summary


def query_by_date_range(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    limit: int = 50,
    *,
    include_news: bool = False,
    include_automation: bool = False,
) -> list[dict]:
    """Find emails within date range (ISO 8601 strings).

    Args:
        conn: Database connection
        start_date: Start date (ISO 8601 format, e.g., '2026-03-01')
        end_date: End date (ISO 8601 format, e.g., '2026-03-31')
        limit: Maximum number of results to return
        include_news, include_automation: Include news items and the owner's
            automation mail, left out by default (src/store/source_class.py)

    Returns:
        List of dicts with keys: email_id, date, subject, summary, sender, source_class
    """
    query = f"""
        SELECT
            e.id as email_id,
            e.date_received as date,
            e.subject,
            e.summary,
            e.sender_name as sender
        FROM emails e
        WHERE DATE(e.date_received) >= DATE(?) AND DATE(e.date_received) <= DATE(?)
          AND {visible_sql(conn, "e.id", include_news, include_automation)}
        ORDER BY e.date_received DESC
        LIMIT ?
    """

    cursor = conn.execute(query, (start_date, end_date, limit))
    return with_source_class(conn, [dict(row) for row in cursor.fetchall()])


# A decision's date: its own when it is one, else its parent's. The extractor
# writes free text too ('null', 'Q3 2026'), which sorted after every date and
# fell to the bound that keeps meetings still to come from deciding anything.
_DECISION_DATE = decision_date(PARENT_DATE)


def query_decisions(
    conn: sqlite3.Connection,
    topic: str | None = None,
    person: str | None = None,
    limit: int = 20,
    days: int | None = None,
    include_news: bool = False,
    *,
    include_automation: bool = False,
    include_history: bool = False,
) -> list[dict]:
    """Find decisions, optionally filtered by topic or person.

    Args:
        conn: Database connection
        topic: Optional topic filter (partial match)
        person: Optional person filter (decided_by field, partial match)
        limit: Maximum number of results to return
        days: Optional lookback window. None means all time, which is what this
            function always did; the MCP tool exposed a `days` argument that
            never reached here.
        include_news: Include decisions extracted from ingested news articles.
            Default False: 15,602 of 104,768 decisions come from market
            commentary, and a decision some company announced is not one this
            user or their colleagues took.
        include_automation: Include decisions extracted from the owner's
            automation mail: bot settings and report lines, not decisions anyone
            took (src/store/source_class.py). Default False.
        include_history: Include decisions a consolidation pass marked duplicate,
            superseded or invalid (src/store/consolidate.py). Default False.

    The topic filter takes the family (src/store/topic_canon.py) of every topic whose name
    holds it.

    Returns:
        List of dicts with keys: decision_id, decision, decided_by, date (its own
        ISO date, else its parent's), parent_date, email_id, email_subject,
        source, source_class (None when the parent is not an email), topics
        (comma-separated), and the envelope of the item it was taken from
        (src/store/envelope.py); newest first
    """
    register_sql_functions(conn)  # sb_fold et al., whoever opened conn
    # Build query with optional filters
    # Same shape as query_action_items: LEFT JOIN every parent and COALESCE for
    # display. The inner JOIN on emails dropped 13,785 decisions whose parent was
    # a Teams thread, a calendar event or a conversation turn, and the 4,674
    # calendar ones had no read path anywhere.
    query = f"""
        SELECT
            d.id as decision_id,
            d.decision,
            d.decided_by,
            {decision_dates(PARENT_DATE)},
            e.id as email_id,
            COALESCE(e.subject, tt.title, wt.title, ce.subject, c.summary) as email_subject,
            CASE
                WHEN e.id IS NOT NULL THEN 'email'
                WHEN tt.id IS NOT NULL THEN 'teams'
                WHEN wt.id IS NOT NULL THEN 'whatsapp'
                WHEN ce.id IS NOT NULL THEN 'calendar'
                WHEN c.id IS NOT NULL THEN 'conversation'
                ELSE 'orphan'
            END as source,
            GROUP_CONCAT(t.display_name, ', ') as topics
        FROM decisions d
        LEFT JOIN emails e ON d.email_id = e.id
        LEFT JOIN teams_threads tt ON d.teams_thread_id = tt.id
        LEFT JOIN whatsapp_threads wt ON d.whatsapp_thread_id = wt.id
        LEFT JOIN calendar_events ce ON d.event_id = ce.id
        LEFT JOIN conversation_turns ct ON d.conversation_turn_id = ct.id
        LEFT JOIN conversations c ON ct.conversation_id = c.id
        LEFT JOIN email_topics et ON e.id = et.email_id
        LEFT JOIN topics t ON et.topic_id = t.id
    """

    where_clauses = []
    params: list[Any] = []

    if topic:
        where_clauses.append(
            "e.id IN (SELECT email_id FROM email_topics et2 WHERE et2.topic_id IN"
            f" ({family_of_matching_sql(conn)}))"
        )
        params.append(f"%{normalize_topic(topic)}%")

    if person:
        where_clauses.append(name_like_sql(conn, "d.decided_by", person, params))

    where_clauses.append(visible_sql(conn, "d.email_id", include_news, include_automation))
    where_clauses.append(owner_item_sql("d"))
    where_clauses.append(current_sql(conn, "d", "decisions", include_history))

    # Nothing has been decided at a date still to come. A meeting next week
    # returned its agenda as decisions, and dated by the meeting they sorted
    # above every real one: on the replica, the whole first page.
    where_clauses.append(f"{_DECISION_DATE} <= strftime('%Y-%m-%dT%H:%M:%S', 'now')")

    if days is not None:
        from datetime import UTC, datetime, timedelta

        # In UTC, as the store holds its times: the host's wall time cut off the first hours.
        cutoff = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
        where_clauses.append(f"{_DECISION_DATE} >= ?")
        params.append(cutoff)

    if where_clauses:
        query += " WHERE " + " AND ".join(where_clauses)

    query += f"""
        GROUP BY d.id
        ORDER BY {decision_order(PARENT_DATE)}
        LIMIT ?
    """

    params.append(limit)

    cursor = conn.execute(query, params)
    rows = with_source_class(conn, [dict(row) for row in cursor.fetchall()])
    return envelope.extracted(conn, rows, "decisions", "decision_id")


# An ISO date this store can actually sort and compare. 3,157 open action items
# carry a deadline that is free text the model wrote ("1 day before", "2-3 days
# after the workshop"). Those are not dates, and because they are not NULL either
# they sorted ahead of every real one: the default page of "my open actions" was
# entirely "1 day before" and "2 days befor", with no genuine deadline visible.
_ISO_DATE = ISO_DATE


def query_action_items(
    conn: sqlite3.Connection,
    owner: str | None = None,
    status: str = "open",
    limit: int = 20,
    include_news: bool = False,
    sources: tuple[str, ...] = ("email", "teams", "whatsapp", "calendar", "conversation"),
    *,
    include_automation: bool = False,
    include_history: bool = False,
) -> list[dict]:
    """Find action items, filtered by owner and/or status.

    Args:
        conn: Database connection
        owner: Optional owner filter (partial match)
        status: Status filter (default: 'open')
        limit: Maximum number of results to return
        include_news: Include items extracted from ingested news articles.
            Default False: news contributes 10,314 of the 141,478 open items and
            they are market commentary, not things this user owes anyone.
        sources: Which parent kinds to include. Defaults to all four. This used
            to INNER JOIN emails, which silently dropped every item whose parent
            was a Teams thread, a calendar event or a conversation turn: 10,654
            open items, of which the 2,555 calendar ones had no read path
            anywhere in the codebase.
        include_automation: Include items extracted from the owner's automation
            mail, which re-creates the same "execute" or "monitor" item in every
            report (src/store/source_class.py). Default False.
        include_history: Include actions a consolidation pass marked duplicate,
            superseded or invalid (src/store/consolidate.py). Default False. An action
            the pass found done has status 'done', closed_by and closed_at.

    Returns:
        List of dicts with keys: action_id, task, owner, deadline, status,
        email_id, email_subject, date and parent_date (both its parent's date),
        source, source_class (None when the parent is not an email), and the
        envelope of the item it was taken from (src/store/envelope.py)
    """
    register_sql_functions(conn)  # sb_fold et al., whoever opened conn
    # LEFT JOIN every parent, then COALESCE for display. `source` tells the
    # caller which kind it got, because "email_subject" on a calendar item would
    # otherwise be a quiet lie.
    query = f"""
        SELECT
            a.id as action_id,
            a.task,
            a.owner,
            a.deadline,
            a.status,
            e.id as email_id,
            COALESCE(e.subject, tt.title, wt.title, ce.subject, c.summary) as email_subject,
            {parent_dates(PARENT_DATE)},
            CASE
                WHEN e.id IS NOT NULL THEN 'email'
                WHEN tt.id IS NOT NULL THEN 'teams'
                WHEN wt.id IS NOT NULL THEN 'whatsapp'
                WHEN ce.id IS NOT NULL THEN 'calendar'
                WHEN c.id IS NOT NULL THEN 'conversation'
                ELSE 'orphan'
            END as source,
            CASE
                WHEN a.deadline GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                     AND a.deadline < {today_sql()} THEN 1 ELSE 0
            END as overdue
        FROM action_items a
        LEFT JOIN emails e ON a.email_id = e.id
        LEFT JOIN teams_threads tt ON a.teams_thread_id = tt.id
        LEFT JOIN whatsapp_threads wt ON a.whatsapp_thread_id = wt.id
        LEFT JOIN calendar_events ce ON a.event_id = ce.id
        LEFT JOIN conversation_turns ct ON a.conversation_turn_id = ct.id
        LEFT JOIN conversations c ON ct.conversation_id = c.id
    """

    where_clauses = []
    params: list[Any] = []

    if status == "open":
        where_clauses.append(open_status_sql("a", include_history))
    elif status:
        where_clauses.append("a.status = ?")
        params.append(status)

    if owner:
        where_clauses.append(name_like_sql(conn, "a.owner", owner, params))

    where_clauses.append(visible_sql(conn, "a.email_id", include_news, include_automation))
    where_clauses.append(owner_item_sql("a"))
    where_clauses.append(current_sql(conn, "a", "action_items", include_history))

    wanted = set(sources)
    if wanted != {"email", "teams", "whatsapp", "calendar", "conversation"}:
        parts = []
        if "email" in wanted:
            parts.append("e.id IS NOT NULL")
        if "teams" in wanted:
            parts.append("tt.id IS NOT NULL")
        if "whatsapp" in wanted:
            parts.append("wt.id IS NOT NULL")
        if "calendar" in wanted:
            parts.append("ce.id IS NOT NULL")
        if "conversation" in wanted:
            parts.append("c.id IS NOT NULL")
        where_clauses.append("(" + " OR ".join(parts) + ")" if parts else "0")

    if where_clauses:
        query += " WHERE " + " AND ".join(where_clauses)

    # Actionable first, in the three buckets every list of actions uses
    # (ordering.action_order): upcoming soonest first, then undated, then overdue
    # most recently missed first. Sorted purely by deadline, overdue items filled
    # every page and "what do I owe" showed not one live item.
    query += f"""
        ORDER BY {action_order(PARENT_DATE)}
        LIMIT ?
    """

    params.append(limit)

    cursor = conn.execute(query, params)
    rows = with_source_class(conn, [dict(row) for row in cursor.fetchall()])
    return envelope.extracted(conn, rows, "action_items", "action_id")


def query_combined(
    conn: sqlite3.Connection,
    person: str | None = None,
    topic: str | None = None,
    keyword: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 20,
    *,
    include_news: bool = False,
    include_automation: bool = False,
    classes: tuple[str, ...] | None = None,
) -> list[dict]:
    """Combined query with multiple filters (AND logic).

    At least one filter must be provided.

    Args:
        conn: Database connection
        person: Optional person filter (partial name match or email)
        topic: Optional topic filter (partial match)
        keyword: Optional keyword for full-text search
        start_date: Optional start date (ISO 8601)
        end_date: Optional end date (ISO 8601)
        limit: Maximum number of results to return
        include_news, include_automation: Include news items and the owner's
            automation mail, left out by default (src/store/source_class.py)
        classes: Only emails of these source classes (envelope.classes_for)

    Returns:
        List of dicts with keys: email_id, date, subject, summary, sender,
        topics (comma-separated), relevance_score, source_class, and the row
        envelope (src/store/envelope.py)

    Raises:
        ValueError: If no filters are provided
    """
    register_sql_functions(conn)  # sb_fold et al., whoever opened conn
    if not any([person, topic, keyword, start_date, end_date]):
        raise ValueError("At least one filter must be provided")

    cte = ""
    cte_params: list[Any] = []
    where_clauses = []
    params: list[Any] = []

    # Person filter, planned as in query_by_person.
    if person:
        ids = _person_ids(conn, person)
        if not ids:
            return []
        ids_json = json.dumps(ids)
        cte = _IDS_CTE
        cte_params.append(ids_json)
        where_clauses.append(_linked_to_ids(conn, ids_json))

    # Topic filter
    if topic:
        topic_normalized = normalize_topic(topic)
        where_clauses.append(
            "e.id IN (SELECT email_id FROM email_topics et2 JOIN topics t2 ON et2.topic_id = t2.id WHERE t2.name LIKE ?)"
        )
        params.append(f"%{topic_normalized}%")

    # Keyword filter (FTS5): emails, key facts, and attachment content. Every word
    # first; when that leaves the page short, any meaningful word fills the rest,
    # flagged partial_match (fts5_query_variants), so a dated listing is not cut to
    # the few rows that hold every word.
    keyword_clause = ""
    variants: list[tuple[str | None, bool]] = [(None, False)]
    if keyword:
        or_branches = [
            "e.id IN (SELECT rowid FROM emails_fts WHERE emails_fts MATCH ?)",
            "e.id IN (SELECT email_id FROM key_facts kf WHERE kf.id IN (SELECT rowid FROM"
            f" key_facts_fts WHERE fact_f MATCH ?) AND {not_boilerplate_sql(conn)})",
        ]
        if _has_attachment_fts(conn):
            or_branches.append(
                "e.id IN (SELECT a.email_id FROM attachments a "
                "JOIN attachment_content ac ON ac.attachment_id = a.id "
                "WHERE ac.id IN (SELECT rowid FROM attachment_content_fts WHERE attachment_content_fts MATCH ?))"
            )
        keyword_clause = "(" + " OR ".join(or_branches) + ")"
        variants = list(fts5_query_variants(keyword))

    # Date range filter
    # date_received is UTC and the bounds are Athens days or instants (utc_bound): compared
    # as DATE() against DATE(), 'since 10 Nov' missed that day's first two hours and
    # 'until 10 Nov' took in the 11th's, and a date-time was cut down to its day.
    for value, op, upper in ((start_date, ">=", False), (end_date, "<", True)):
        if value:
            bound = utc_bound(value, upper=upper)
            if bound is None:
                raise ValueError(f"not a date or an ISO 8601 date-time: {value!r}")
            where_clauses.append(f"e.date_received {op} ?")
            params.append(bound)

    where_clauses.append(visible_sql(conn, "e.id", include_news, include_automation, classes))
    if keyword_clause:
        where_clauses.append(keyword_clause)
    where_clauses.append("e.id NOT IN (SELECT value FROM json_each(?))")

    # The newest `limit` matching emails are picked first, then their topics are
    # joined: grouping every match by topic before the LIMIT sorted them all.
    picked = "SELECT e.id FROM emails e WHERE " + " AND ".join(where_clauses)
    picked += " ORDER BY e.date_received DESC LIMIT ?"
    query = (
        cte
        + """
        SELECT
            e.id as email_id,
            e.date_received as date,
            e.subject,
            e.summary,
            e.sender_name as sender,
            GROUP_CONCAT(t.display_name, ', ') as topics,
            1.0 as relevance_score
        FROM ("""
        + picked
        + """) picked
        JOIN emails e ON e.id = picked.id
        LEFT JOIN email_topics et ON e.id = et.email_id
        LEFT JOIN topics t ON et.topic_id = t.id
        GROUP BY e.id
        ORDER BY e.date_received DESC
    """
    )
    rows: list[dict] = []
    for expression, partial in variants:
        room = limit - len(rows)
        if room <= 0:
            break
        matches = [expression] * keyword_clause.count("MATCH ?")
        taken = json.dumps([r["email_id"] for r in rows])
        found = [
            dict(row) for row in conn.execute(query, cte_params + params + matches + [taken, room])
        ]
        rows.extend(_mark_partial(found, partial))
    return envelope.emails(conn, with_source_class(conn, rows))


def meeting_prep(
    conn: sqlite3.Connection,
    people: list[str],
    topic: str | None = None,
    days: int = 365,
    limit_per_person: int = 10,
    *,
    include_news: bool = False,
    include_automation: bool = False,
    include_history: bool = False,
) -> dict:
    """Generate a meeting prep dossier for attendees.

    Args:
        conn: Database connection
        people: List of attendee names or emails; an address is exact, a name
            may fit several people
        topic: Optional meeting topic to focus on
        days: How far back to look (default: 90 days)
        limit_per_person: Max emails per person (default: 10)
        include_news, include_automation: Include news items and the owner's
            automation mail, left out by default (src/store/source_class.py)
        include_history: Include decisions, actions and facts a consolidation pass
            marked duplicate, superseded or invalid (src/store/consolidate.py), left
            out by default; each dossier's `history_left_out` counts them

    An attendee's mail is that of every people row of their entity
    (src/store/entities.py), and the topic is read with its family
    (src/store/topic_canon.py).

    Returns:
        Dict with keys:
        - attendees: list of per-person dossiers, each with resolved_by,
          match_count and other_candidates as person_context gives them
        - topic_context: topic-related context (if topic provided)
        Every email, decision, fact and action row carries its source_class.
    """
    register_sql_functions(conn)  # sb_fold et al., whoever opened conn
    from datetime import UTC, datetime, timedelta

    cutoff = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
    visible = visible_sql(conn, "e.id", include_news, include_automation)
    current_d = current_sql(conn, "d", "decisions", include_history)
    current_a = current_sql(conn, "a", "action_items", include_history)
    current_f = current_sql(conn, "kf", "key_facts", include_history)
    open_a = open_status_sql("a", include_history)

    result: dict[str, Any] = {"attendees": [], "topic_context": None}

    from src.store.person_resolve import resolve_identity

    for person in people:
        dossier: dict[str, Any] = {
            "name": person,
            "emails": [],
            "decisions": [],
            "open_actions": [],
            "topics": [],
            "sentiment_summary": {},
        }

        # One person per attendee, resolved as person_context resolves a name. A
        # folded LIKE in every query merged every namesake into one dossier.
        resolution = resolve_identity(conn, person)
        person_row = resolution.row
        dossier["resolved_by"] = resolution.resolved_by
        dossier["match_count"] = resolution.match_count
        dossier["other_candidates"] = resolution.other_candidates
        if person_row is None:
            result["attendees"].append(dossier)
            continue
        dossier["resolved_name"] = person_row["name"]
        dossier["resolved_email"] = person_row["email"]
        # Their compiled page (issue 169), when the page layer holds one.
        person_page = pages.brief(pages.page_for_person(conn, person_row["id"]))
        if person_page is not None:
            dossier["page"] = person_page
        rows_of = json.dumps(entity_person_ids(conn, person_row["id"]))

        # One row per email, as in person_context: email_people is keyed by
        # role too, so joined through it an email where the person held two
        # roles came back twice (the DISTINCT took in the role), and so did its
        # decisions and actions. The role shown is one of theirs, sender first.
        cursor = conn.execute(
            f"""
            SELECT e.id as email_id, e.date_received as date, e.subject, e.summary,
                (SELECT ep.role_in_email FROM email_people ep
                  WHERE ep.email_id = e.id AND ep.person_id IN (SELECT value FROM json_each(?))
                  ORDER BY ep.role_in_email <> 'sender', ep.role_in_email LIMIT 1) as role,
                e.sentiment
            FROM emails e
            WHERE e.id IN {_ENTITY_EMAILS}
              AND e.date_received >= ? AND {visible}
            ORDER BY e.date_received DESC LIMIT ?
        """,
            (rows_of, rows_of, cutoff, limit_per_person),
        )
        dossier["emails"] = with_source_class(conn, [dict(r) for r in cursor.fetchall()])

        # Sentiment distribution
        for email in dossier["emails"]:
            s = email.get("sentiment", "unknown") or "unknown"
            dossier["sentiment_summary"][s] = dossier["sentiment_summary"].get(s, 0) + 1

        # Decisions involving this person, newest first (ordering.py): a free-text
        # decision_date ('Q3 2026') sorted above every real one.
        cursor = conn.execute(
            f"""
            SELECT d.decision, d.decided_by, {decision_dates(EMAIL_DATE)},
                e.id as email_id, e.subject as email_subject
            FROM decisions d
            JOIN emails e ON d.email_id = e.id
            WHERE e.id IN {_ENTITY_EMAILS}
              AND e.date_received >= ? AND {visible} AND {current_d}
            ORDER BY {decision_order(EMAIL_DATE)} LIMIT 10
        """,
            (rows_of, cutoff),
        )
        dossier["decisions"] = with_source_class(conn, [dict(r) for r in cursor.fetchall()])
        left_d = conn.execute(
            f"""SELECT COUNT(*) - TOTAL({current_d}) FROM decisions d
            JOIN emails e ON d.email_id = e.id
            WHERE e.id IN {_ENTITY_EMAILS} AND e.date_received >= ? AND {visible}""",
            (rows_of, cutoff),
        ).fetchone()[0]

        # Open action items, the actionable first
        cursor = conn.execute(
            f"""
            SELECT a.task, a.owner, a.deadline, a.status, {parent_dates(EMAIL_DATE)},
                e.id as email_id, e.subject as email_subject
            FROM action_items a
            JOIN emails e ON a.email_id = e.id
            WHERE e.id IN {_ENTITY_EMAILS}
              AND {open_a} AND {visible} AND {current_a}
            ORDER BY {action_order(EMAIL_DATE)} LIMIT 10
        """,
            (rows_of,),
        )
        dossier["open_actions"] = with_source_class(conn, [dict(r) for r in cursor.fetchall()])
        left_a = conn.execute(
            f"""SELECT COUNT(*) - TOTAL({current_a} AND {open_a}) FROM action_items a
            JOIN emails e ON a.email_id = e.id
            WHERE e.id IN {_ENTITY_EMAILS} AND a.status IN ('open', 'done') AND {visible}""",
            (rows_of,),
        ).fetchone()[0]
        left = {
            name: history_left_out(int(n))
            for name, n in (("decisions", left_d), ("open_actions", left_a))
            if n > 0
        }
        if left:
            dossier["history_left_out"] = left

        # Top topics
        cursor = conn.execute(
            f"""
            SELECT t.display_name as topic, COUNT(*) as count
            FROM email_topics et
            JOIN topics t ON et.topic_id = t.id
            JOIN emails e ON et.email_id = e.id
            WHERE e.id IN {_ENTITY_EMAILS}
              AND e.date_received >= ? AND {visible}
            GROUP BY t.id ORDER BY count DESC LIMIT 5
        """,
            (rows_of, cutoff),
        )
        dossier["topics"] = [dict(r) for r in cursor.fetchall()]

        result["attendees"].append(dossier)

    # The meetings the people resolved share with the owner, the next and the last,
    # each with a dozen of its attendees: it listed none, the one thing a meeting
    # prep cannot do without.
    from src.store.calendar_query import shared_meetings

    try:
        result["meetings"] = shared_meetings(
            conn,
            [d["resolved_email"] for d in result["attendees"] if d.get("resolved_email")],
            days=days,
        )
    except sqlite3.OperationalError:  # a store with no calendar
        result["meetings"] = {"next": [], "last": []}

    # Topic context (if provided)
    if topic:
        topic_normalized = normalize_topic(topic)
        topic_ctx: dict[str, Any] = {
            "topic": topic,
            "decisions": [],
            "key_facts": [],
            "action_items": [],
        }

        # t.name LIKE matches every topic whose name holds the words, and joined
        # to them an email tagged with two of those repeated each of its items.
        # Filtered by email instead, each item is listed once.
        cursor = conn.execute(
            f"""
            SELECT d.decision, d.decided_by, {decision_dates(EMAIL_DATE)},
                   e.id as email_id, e.subject as email_subject
            FROM decisions d
            JOIN emails e ON d.email_id = e.id
            WHERE e.id IN (SELECT et.email_id FROM email_topics et
                           WHERE et.topic_id IN ({family_of_matching_sql(conn)}))
              AND e.date_received >= ? AND {visible} AND {current_d}
            ORDER BY {decision_order(EMAIL_DATE)} LIMIT 20
        """,
            (f"%{topic_normalized}%", cutoff),
        )
        topic_ctx["decisions"] = with_source_class(conn, [dict(r) for r in cursor.fetchall()])

        cursor = conn.execute(
            f"""
            SELECT kf.fact, {parent_dates(EMAIL_DATE)}, e.id as email_id, e.subject
            FROM key_facts kf
            JOIN emails e ON kf.email_id = e.id
            WHERE e.id IN (SELECT et.email_id FROM email_topics et
                           WHERE et.topic_id IN ({family_of_matching_sql(conn)}))
              AND e.date_received >= ? AND {visible} AND {not_boilerplate_sql(conn)}
              AND {current_f}
            ORDER BY {fact_order(EMAIL_DATE)} LIMIT 20
        """,
            (f"%{topic_normalized}%", cutoff),
        )
        topic_ctx["key_facts"] = with_source_class(conn, [dict(r) for r in cursor.fetchall()])

        cursor = conn.execute(
            f"""
            SELECT a.task, a.owner, a.deadline, a.status, {parent_dates(EMAIL_DATE)},
                   e.id as email_id
            FROM action_items a
            JOIN emails e ON a.email_id = e.id
            WHERE e.id IN (SELECT et.email_id FROM email_topics et
                           WHERE et.topic_id IN ({family_of_matching_sql(conn)}))
              AND {open_a} AND {visible} AND {current_a}
            ORDER BY {action_order(EMAIL_DATE)} LIMIT 20
        """,
            (f"%{topic_normalized}%",),
        )
        topic_ctx["action_items"] = with_source_class(conn, [dict(r) for r in cursor.fetchall()])

        result["topic_context"] = topic_ctx

    # The pages of the meeting series these meetings belong to (issue 169).
    series_pages = _series_pages(conn, result["meetings"])
    if series_pages:
        result["series_pages"] = series_pages

    # Each row says what it stands for (src/store/envelope.py): its email, or the email
    # a decision, fact or action was taken from; a meeting its own.
    for dossier in result["attendees"]:
        for key in ("emails", "decisions", "open_actions"):
            envelope.emails(conn, dossier[key])
        for key in ("decisions", "open_actions"):
            sender_trust.label(conn, dossier[key])  # who wrote the email it was taken from
    if result["topic_context"]:
        for key in ("decisions", "key_facts", "action_items"):
            envelope.emails(conn, result["topic_context"][key])
        for key in ("decisions", "action_items"):
            sender_trust.label(conn, result["topic_context"][key])
    for meetings in result["meetings"].values():
        envelope.calendar(conn, meetings)
    return result


def _series_pages(conn: sqlite3.Connection, meetings: dict) -> list[dict]:
    """The compiled pages of the series the listed meetings recur in, once each."""
    ids = [m["id"] for rows in meetings.values() for m in rows if m.get("id") is not None]
    if not ids or not pages.enabled(conn):
        return []
    masters = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT recurrence_master_id FROM calendar_events"
            " WHERE id IN (SELECT value FROM json_each(?)) AND recurrence_master_id IS NOT NULL",
            (json.dumps(ids),),
        )
    ]
    found = (pages.brief(pages.page_for_series(conn, m)) for m in masters)
    return [p for p in found if p is not None]


# Replies Outlook sends for the owner when he answers a meeting invitation: the
# organiser owes nothing back. The Greek forms are the ones found on the replica.
_MEETING_RESPONSE_PREFIXES = ("Accepted:", "Tentative:", "Declined:", "Αποδεκτή:", "Αποδοχή:")


def _stale_threads_sql(
    select: str, days: int, max_days: int, visible: str = "1"
) -> tuple[str, tuple]:
    """Threads whose last message the user sent between `days` and `max_days` ago,
    to someone else, and not as a meeting response.

    A threshold at or past the window widens it by 30 days: days=45 against
    the 30-day default was an empty answer with a total of 0, read as 'nobody
    owes you a reply'.

    Mail with no recipient or cc but the owner (health checks and digests he
    sends himself) and meeting responses were about 80% of the list on the
    replica, and nobody will ever answer either; nor will anyone answer his
    automation's mail to others, left out by `visible` (source_class.visible_sql
    on e). The window is cut in UTC, the time the store holds: naive local time
    put a thread 4.9 days old under days=5.
    """
    from datetime import UTC, datetime, timedelta

    if max_days <= days:
        max_days = days + 30
    now = datetime.now(UTC)
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    oldest = (now - timedelta(days=max_days)).strftime("%Y-%m-%dT%H:%M:%S")
    # The owner's listed addresses, each whole (src/store/owner.py): a substring test
    # took a colleague's thread for his, and could not read a list.
    sent_by_owner, sent_params = owner_address_sql("e.sender_address", USER_EMAIL_PATTERN)
    to_owner, to_params = owner_address_sql("p.email", USER_EMAIL_PATTERN)
    not_a_response = " ".join(
        "AND COALESCE(e.subject, '') NOT LIKE ?" for _ in _MEETING_RESPONSE_PREFIXES
    )
    sql = f"""
        WITH latest_per_thread AS (
            SELECT conversation_id,
                   MAX(date_received) as last_date
            FROM emails
            -- A thread by _THREAD's rule: no blank id, nor the hash every email
            -- with neither a conversation id nor references and a blank subject
            -- shares. News never matches the owner as sender.
            WHERE conversation_id IS NOT NULL AND TRIM(conversation_id) <> ''
              AND conversation_id <> ?
            GROUP BY conversation_id
        )
        SELECT {select}
        FROM latest_per_thread lpt
        JOIN emails e ON e.conversation_id = lpt.conversation_id
                     AND e.date_received = lpt.last_date
        WHERE {sent_by_owner}
          AND EXISTS (
              SELECT 1 FROM email_people ep JOIN people p ON p.id = ep.person_id
              WHERE ep.email_id = e.id AND ep.role_in_email IN ('recipient', 'cc')
                AND NOT {to_owner}
          )
          {not_a_response}
          AND lpt.last_date < ?
          AND lpt.last_date >= ?
          AND {visible}
    """
    return sql, (
        _BLANK_SUBJECT_THREAD,
        *sent_params,
        *to_params,
        *(f"{prefix}%" for prefix in _MEETING_RESPONSE_PREFIXES),
        cutoff,
        oldest,
    )


def find_stale_threads(
    conn: sqlite3.Connection,
    days: int = 5,
    max_days: int = 30,
    limit: int = 20,
    *,
    include_news: bool = False,
    include_automation: bool = False,
) -> list[dict]:
    """Threads where the user sent last and nobody replied, newest first.

    Bounded both ways. Unbounded and oldest first, it returned every thread the
    user ever sent last: 8,891 rows and 2.2 MB on the replica once
    BRAIN_USER_EMAIL_PATTERN was set, far past the MCP result cap. A thread last
    touched more than `max_days` ago is history, not a reminder. Use
    count_stale_threads() for the total.

    Args:
        conn: Database connection
        days: Days since the user's message before a thread counts as stale
        max_days: Oldest such message still worth a reminder
        limit: Maximum threads to return
        include_news, include_automation: Include news items and the owner's
            automation mail, left out by default (src/store/source_class.py)

    Returns:
        List of dicts with keys: email_id, conversation_id, subject,
        date_received, sender_address, days_waiting, source_class, and the row
        envelope (src/store/envelope.py)
    """
    if not USER_EMAIL_PATTERN:
        return []
    sql, params = _stale_threads_sql(
        "e.id as email_id, e.conversation_id, e.subject, e.date_received, e.sender_address, "
        "CAST(julianday('now') - julianday(e.date_received) AS INTEGER) as days_waiting",
        days,
        max_days,
        visible_sql(conn, "e.id", include_news, include_automation),
    )
    rows = conn.execute(sql + " ORDER BY e.date_received DESC LIMIT ?", (*params, limit))
    return envelope.emails(conn, with_source_class(conn, [dict(r) for r in rows.fetchall()]))


def count_stale_threads(
    conn: sqlite3.Connection,
    days: int = 5,
    max_days: int = 30,
    *,
    include_news: bool = False,
    include_automation: bool = False,
) -> int:
    """How many threads find_stale_threads would return without its limit."""
    if not USER_EMAIL_PATTERN:
        return 0
    sql, params = _stale_threads_sql(
        "COUNT(*)",
        days,
        max_days,
        visible_sql(conn, "e.id", include_news, include_automation),
    )
    return conn.execute(sql, params).fetchone()[0]


def _overdue_where(
    conn: sqlite3.Connection,
    include_news: bool = False,
    include_automation: bool = False,
    include_history: bool = False,
) -> str:
    """Open, past an ISO date, and not from a news item or the owner's automation
    mail unless asked. Free text sorted to the top with days_overdue = NULL and
    pushed the real answers off the end. A parseable julianday() was not enough
    either: it reads a bare year ('2026') as Julian day 2026 and '10:00' as today,
    so those counted as overdue with days_overdue near 2.46 million. The same ISO
    test query_action_items uses."""
    return f"""
    {open_status_sql("ai", include_history)} AND ai.deadline {_ISO_DATE}
      AND date(substr(ai.deadline, 1, 10)) IS NOT NULL
      AND substr(ai.deadline, 1, 10) < {today_sql()}
      AND {visible_sql(conn, "ai.email_id", include_news, include_automation)}
      AND {owner_item_sql("ai")}
      AND {current_sql(conn, "ai", "action_items", include_history)}
"""


def count_overdue_actions(
    conn: sqlite3.Connection,
    *,
    include_news: bool = False,
    include_automation: bool = False,
    include_history: bool = False,
) -> int:
    """How many open action items are past a parseable deadline, news and the owner's
    automation mail excluded unless asked, and those a consolidation pass marked
    duplicate or superseded unless include_history."""
    return conn.execute(
        "SELECT COUNT(*) FROM action_items ai WHERE "
        + _overdue_where(conn, include_news, include_automation, include_history)
    ).fetchone()[0]


def find_overdue_actions(
    conn: sqlite3.Connection,
    limit: int = 20,
    *,
    include_news: bool = False,
    include_automation: bool = False,
    include_history: bool = False,
) -> list[dict]:
    """Find action items past their deadline, most recently missed first.

    `limit` is not optional in practice. This had no bound until 2026-09-09 and
    the live corpus answers it with 15,618 rows / 7.2 MB, far past the MCP result
    cap, so `stale_threads` (its only caller) failed every single time it ran.
    Use count_overdue_actions() when you want the total.

    Every parent kind, as query_action_items has: this joined emails, which
    dropped every Teams, calendar and conversation item, and it kept news. Most
    overdue first, the list opened on items missed years ago.

    Returns:
        List of dicts with keys: action_id, task, owner, deadline, email_id,
        email_subject, date and parent_date (both its parent's date), source,
        days_overdue, source_class (None when the parent is not an email), and
        the envelope of the item it was taken from (src/store/envelope.py)
    """
    results = conn.execute(
        f"""
        SELECT ai.id as action_id, ai.task, ai.owner, ai.deadline, e.id as email_id,
               COALESCE(e.subject, tt.title, wt.title, ce.subject, c.summary) as email_subject,
               {parent_dates(PARENT_DATE)},
               CASE
                   WHEN e.id IS NOT NULL THEN 'email'
                   WHEN tt.id IS NOT NULL THEN 'teams'
                   WHEN wt.id IS NOT NULL THEN 'whatsapp'
                   WHEN ce.id IS NOT NULL THEN 'calendar'
                   WHEN c.id IS NOT NULL THEN 'conversation'
                   ELSE 'orphan'
               END as source,
               CAST(julianday('now') - julianday(substr(ai.deadline, 1, 10)) AS INTEGER)
                   as days_overdue
        FROM action_items ai
        LEFT JOIN emails e ON ai.email_id = e.id
        LEFT JOIN teams_threads tt ON ai.teams_thread_id = tt.id
        LEFT JOIN whatsapp_threads wt ON ai.whatsapp_thread_id = wt.id
        LEFT JOIN calendar_events ce ON ai.event_id = ce.id
        LEFT JOIN conversation_turns ct ON ai.conversation_turn_id = ct.id
        LEFT JOIN conversations c ON ct.conversation_id = c.id
        WHERE """
        + _overdue_where(conn, include_news, include_automation, include_history)
        + """
        ORDER BY ai.deadline DESC
        LIMIT ?
    """,
        (limit,),
    ).fetchall()
    rows = with_source_class(conn, [dict(r) for r in results])
    return envelope.extracted(conn, rows, "action_items", "action_id")


def get_stats(conn: sqlite3.Connection) -> dict:
    """Return database statistics.

    Returns:
        Dict with keys: total_emails, total_news_articles, total_documents,
        total_topics, total_people, total_decisions, total_action_items,
        earliest_email, latest_email, source_class (emails per class, or
        'pending migration' on a store older than the class)
    """
    stats = {}

    # Count emails. News articles and ingested standalone documents share the
    # `emails` table, so an unfiltered COUNT(*) is not a mail count: it read
    # 74,424 against the health check's 65,363 on the same DB. Same predicate as
    # scripts/health_check.py's `real_mail`, and the two extra keys keep the
    # split visible instead of hiding 9,061 rows.
    cursor = conn.execute(
        "SELECT COUNT(*) as count FROM emails "
        "WHERE message_id > 0 AND (mailbox_name IS NULL OR mailbox_name <> 'News')"
    )
    stats["total_emails"] = cursor.fetchone()["count"]

    cursor = conn.execute("SELECT COUNT(*) as count FROM emails WHERE mailbox_name = 'News'")
    stats["total_news_articles"] = cursor.fetchone()["count"]

    cursor = conn.execute("SELECT COUNT(*) as count FROM emails WHERE message_id <= 0")
    stats["total_documents"] = cursor.fetchone()["count"]

    # Count topics
    cursor = conn.execute("SELECT COUNT(*) as count FROM topics")
    stats["total_topics"] = cursor.fetchone()["count"]

    # Count people
    cursor = conn.execute("SELECT COUNT(*) as count FROM people")
    stats["total_people"] = cursor.fetchone()["count"]

    # Count decisions
    cursor = conn.execute("SELECT COUNT(*) as count FROM decisions")
    stats["total_decisions"] = cursor.fetchone()["count"]

    # Count action items
    cursor = conn.execute("SELECT COUNT(*) as count FROM action_items")
    stats["total_action_items"] = cursor.fetchone()["count"]

    # Get date range
    cursor = conn.execute(
        "SELECT MIN(date_received) as earliest, MAX(date_received) as latest FROM emails"
    )
    row = cursor.fetchone()
    stats["earliest_email"] = row["earliest"]
    stats["latest_email"] = row["latest"]
    stats["source_class"] = class_counts(conn)
    stats["coverage"] = get_coverage(conn)
    stats.update(get_freshness(conn))

    return stats


def _calendar_density(conn: sqlite3.Connection) -> dict:
    """The calendar's events per month and its months not held in full; nothing
    on a store without a calendar."""
    from src.store.calendar_coverage import density

    try:
        return density(conn)
    except sqlite3.OperationalError:
        return {}


def get_coverage(conn: sqlite3.Connection) -> dict:
    """The first and last date each source holds, and how many items.

    Sources start at different dates, most of them later than the earliest
    email suggests: 19 old documents made that '2018', while mail starts years
    later. An agent that cannot see where a source starts reads an empty answer
    as 'nothing happened'.
    """
    from src.store.whatsapp_query import whatsapp_span

    def span(sql: str) -> dict:
        try:
            first, last, n = conn.execute(sql).fetchone()
        except sqlite3.OperationalError:
            return {"first": None, "last": None, "items": 0}
        return {"first": first, "last": last, "items": n}

    mailboxes = {
        name or "(none)": {"first": first, "last": last, "emails": n}
        for name, first, last, n in conn.execute(
            "SELECT mailbox_name, MIN(date_received), MAX(date_received), COUNT(*) "
            "FROM emails GROUP BY mailbox_name ORDER BY MIN(date_received)"
        )
    }
    return {
        "mailboxes": mailboxes,
        "teams": span("SELECT MIN(started_at), MAX(ended_at), COUNT(*) FROM teams_threads"),
        # From where its history starts, not from the last messages of older chats the
        # bridge was handed when it was linked (src/store/whatsapp_query.py).
        "whatsapp": whatsapp_span(conn),
        # Meetings Outlook no longer lists are kept as cancelled, not deleted.
        # The span alone read four months of ten meetings each as covered: the
        # months beside it say which ones are not held in full.
        "calendar": {
            **span(
                "SELECT MIN(start_at), MAX(start_at), COUNT(*) FROM calendar_events "
                "WHERE is_cancelled = 0"
            ),
            **_calendar_density(conn),
        },
        "conversations": span(
            "SELECT MIN(started_at), MAX(COALESCE(ended_at, started_at)), COUNT(*) "
            "FROM conversations"
        ),
    }


# How far behind the producer the replica may drift before a caller should be
# told. The Mac pulls hourly during the day and not at all overnight, so a few
# hours is normal and 3 is the first value that is not.
STALE_AFTER_HOURS = 3.0


def get_freshness(conn: sqlite3.Connection) -> dict:
    """How current this database is, and whether a caller should say so.

    This file is usually a REPLICA: the VPS produces it and the Mac rsyncs it
    down on a schedule. Nothing used to expose that. A search tool answering off
    a replica that stopped updating 29 hours ago looks exactly like one answering
    off a live corpus in which nothing happened, and on 2026-09-07 the pull did
    stop, for a day and a half, with no signal to any caller.

    Returns data_as_of / age_hours / stale, plus a `stale_warning` sentence when
    the replica is behind, so it can be surfaced verbatim.

    Two clocks, because either can stop on its own. Every `sync` stamps
    last_sync_date whether or not any mail was exported: while the Outlook
    session was dead the daily sync still stamped it, and the replica read fresh
    for hours over an inbox a day old. mail_export_ok_at is the Inbox export's
    last success, which sync copies in. data_as_of is the older of the two, the
    warning names the one behind, and both are returned as they are stored.
    """
    from datetime import UTC, datetime

    def moment(stamp) -> datetime:
        # last_sync_date is naive local time on the producer; the export's
        # stamp is UTC with a Z. Aware, the two can be compared.
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.astimezone()

    out: dict = {"data_as_of": None, "age_hours": None, "stale": False}
    try:
        row = conn.execute(
            "SELECT value FROM sync_metadata WHERE key = 'last_sync_date'"
        ).fetchone()
        export_row = conn.execute(
            "SELECT value FROM sync_metadata WHERE key = 'mail_export_ok_at'"
        ).fetchone()
    except sqlite3.OperationalError:
        return out
    if not row or not row[0]:
        return out

    out["data_as_of"] = out["last_sync_date"] = row[0]
    try:
        as_of = moment(row[0])
    except ValueError:
        return out
    export_behind = False
    if export_row and export_row[0]:
        out["mail_export_ok_at"] = export_row[0]
        try:
            export_ok = moment(export_row[0])
        except ValueError:  # reported above, not guessed at
            export_ok = None
        if export_ok is not None and export_ok < as_of:
            as_of, export_behind = export_ok, True
            out["data_as_of"] = export_row[0]
    age_hours = round((datetime.now(UTC) - as_of).total_seconds() / 3600.0, 1)
    out["age_hours"] = age_hours
    if age_hours > STALE_AFTER_HOURS:
        out["stale"] = True
        if export_behind:
            out["stale_warning"] = (
                f"The Outlook mail export last succeeded {age_hours}h ago "
                f"({export_row[0]}), although the corpus was last updated at {row[0]}. "
                "Mail more recent than the export is missing. Use outlook_live_search "
                "for very recent mail, and say so if the answer depends on recent items."
            )
        else:
            out["stale_warning"] = (
                f"This corpus was last updated {age_hours}h ago ({row[0]}). Anything "
                "more recent than that is missing. Use outlook_live_search for very "
                "recent mail, and say so if the answer depends on recent items."
            )
    return out


def search_attachments(
    conn: sqlite3.Connection,
    keyword: str,
    limit: int = 20,
    *,
    include_news: bool = False,
    include_automation: bool = False,
    semantic_candidates=None,
) -> list[dict]:
    """Search attachment content using FTS5, and with a semantic provider their vectors too.

    Args:
        conn: Database connection
        keyword: Search term
        limit: Maximum results
        include_news, include_automation: Include the attachments of news items
            and of the owner's automation mail, left out by default
            (src/store/source_class.py)
        semantic_candidates: Optional provider (conn, query, n) -> ranked candidates, as
            recall takes one (embeddings.semantic_email_candidates). When given, and the
            ranking fuses, the keyword rows are fused with the attachments its query vector
            ranks, as recall's attachments bucket fuses them: a row semantic search alone
            found says matched_in 'semantic', or 'chunk' with chunk_no, chunk_offset and
            chunk_end when a passage of the document matched. A provider that fails leaves
            the search keyword-only. None (default) is keyword-only.

    Returns:
        List of dicts with: attachment_id, filename, mime_type, email_id,
        email_subject, email_date, snippet, summary, source_class (the email's),
        and the row envelope (src/store/envelope.py), ingested_at the export.
        Rows from the any-token fallback carry partial_match. Ranked by relevance
        and recency, the editions of one report (filenames apart only by a date)
        one row, the newest, with older_editions and editions (src/store/ranking.py).
    """
    switches = {"include_news": include_news, "include_automation": include_automation}
    if semantic_candidates is None or not ranking.fused_ranking():
        return _keyword_attachments(conn, keyword, limit, **switches)
    from src.store.recall import SIBLING_HEADROOM, _fuse_attachments

    pool = max(limit * 4, limit)
    rows = _keyword_attachments(conn, keyword, pool, **switches)
    try:
        candidates = semantic_candidates(conn, keyword, pool * SIBLING_HEADROOM)
    except Exception as e:  # the index or the model is down; the words still match
        logger.warning("search_attachments semantic half skipped: %s", type(e).__name__)
        return rows[:limit]
    by_kind = getattr(candidates, "by_kind", None) or {}
    chunks = getattr(candidates, "chunks", None) or {}
    return _fuse_attachments(conn, rows, list(by_kind.get("attachment", [])), limit, pool, chunks)


def _keyword_attachments(
    conn: sqlite3.Connection,
    keyword: str,
    limit: int,
    *,
    include_news: bool = False,
    include_automation: bool = False,
) -> list[dict]:
    """search_attachments by its words alone (FTS5), as it always ranked."""
    # Check if attachment_content_fts exists
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='attachment_content_fts'"
        ).fetchall()
    ]
    if "attachment_content_fts" not in tables:
        return []

    visible = visible_sql(conn, "a.email_id", include_news, include_automation)
    pool = ranking.pool_size(limit) if ranking.fused_ranking() else limit
    for safe_kw, partial in fts5_query_variants(keyword, name_forms(conn)):
        # The pool first, without snippets: snippet() reads the text, up to 2M
        # characters of a spreadsheet, and only the rows shown need one.
        picked = conn.execute(
            f"""
            SELECT ac.id AS content_id, ac.attachment_id, a.filename, a.sha256,
                   COALESCE(e.date_received, a.exported_at) AS date
            FROM attachment_content_fts
            JOIN attachment_content ac ON ac.id = attachment_content_fts.rowid
            JOIN attachments a ON a.id = ac.attachment_id
            LEFT JOIN emails e ON e.id = a.email_id
            WHERE attachment_content_fts MATCH ? AND {visible}
            ORDER BY rank
            LIMIT ?
        """,
            (safe_kw, pool),
        ).fetchall()
        if not picked:
            continue
        ranked = ranking.editions_ranked(
            [dict(r) for r in picked],
            limit,
            name=lambda r: r["filename"],
            date=lambda r: r["date"],
            ref=lambda r: r["attachment_id"],
            copy=lambda r: r["sha256"],
            query=keyword,
        )
        rows = {
            r[0]: r
            for r in conn.execute(
                """
            SELECT ac.id, ac.attachment_id, a.filename, a.mime_type,
                   e.subject, e.date_received,
                   snippet(attachment_content_fts, 0, '>>>', '<<<', '...', 40) as text_snippet,
                   ac.summary, a.email_id
            FROM attachment_content_fts
            JOIN attachment_content ac ON ac.id = attachment_content_fts.rowid
            JOIN attachments a ON a.id = ac.attachment_id
            LEFT JOIN emails e ON e.id = a.email_id
            WHERE attachment_content_fts MATCH ?
              AND attachment_content_fts.rowid IN (SELECT value FROM json_each(?))
        """,
                (safe_kw, json.dumps([r["content_id"] for r in ranked])),
            )
        }
        found = []
        for pick in ranked:
            r = rows[pick["content_id"]]
            row = {
                "attachment_id": r[1],
                "filename": r[2],
                "mime_type": r[3],
                "email_id": r[8],
                "email_subject": r[4],
                "email_date": r[5],
                "snippet": r[6],
                "summary": r[7],
            }
            for key in ("older_editions", "editions"):
                if key in pick:
                    row[key] = pick[key]
            found.append(row)
        return envelope.attachments(conn, with_source_class(conn, _mark_partial(found, partial)))
    return []
