"""A keyword search short of its limit tops up with rows holding only some words.

The fallback to any meaningful word ran only when no row held every word, so
three full matches and a limit of fifteen came back as three rows, and newer
mail holding two of the three words stayed hidden. A dated listing (search with
since or until) had no fallback at all. Full matches still come first; the rows
added after them are flagged partial_match and never repeat a row already shown.

All data is synthetic.
"""

import pytest

from src.store.schema import create_database

# (id, date, subject): 1-2 hold every word, 3-5 only some, 6 none.
_MAIL = [
    (1, "2026-03-01T09:00:00Z", "Orion Kestrel incident review"),
    (2, "2026-03-02T09:00:00Z", "Orion Kestrel incident follow-up"),
    (3, "2026-03-10T09:00:00Z", "Orion Kestrel weekly figures"),
    (4, "2026-03-11T09:00:00Z", "Kestrel outage timeline"),
    (5, "2026-03-12T09:00:00Z", "Orion planning notes"),
    (6, "2026-03-13T09:00:00Z", "Lunch menu"),
]
_QUERY = "Orion Kestrel incident"


def _fill(c):
    for i, date, subject in _MAIL:
        c.execute(
            "INSERT INTO emails (id, message_id, conversation_id, date_received, subject, summary)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (i, f"m{i}", f"thread-{i}", date, subject, f"Notes about {subject}"),
        )
    c.commit()
    return c


@pytest.fixture
def conn():
    return _fill(create_database(":memory:"))


def _ids(rows):
    return [r["email_id"] for r in rows]


def test_a_short_keyword_page_is_topped_up_with_partial_rows_after_the_full_ones(conn):
    from src.store.query import query_by_keyword

    rows = query_by_keyword(conn, _QUERY, limit=15)

    ids = _ids(rows)
    assert sorted(ids[:2]) == [1, 2]
    assert not any(r.get("partial_match") for r in rows[:2])
    assert sorted(ids[2:]) == [3, 4, 5]
    assert all(r["partial_match"] is True for r in rows[2:])
    assert len(ids) == len(set(ids))


def test_a_full_keyword_page_takes_no_partial_rows(conn):
    from src.store.query import query_by_keyword

    rows = query_by_keyword(conn, _QUERY, limit=2)

    assert sorted(_ids(rows)) == [1, 2]
    assert not any(r.get("partial_match") for r in rows)


def test_the_top_up_stops_at_the_limit(conn):
    from src.store.query import query_by_keyword

    rows = query_by_keyword(conn, _QUERY, limit=3)

    assert len(rows) == 3
    assert rows[2]["partial_match"] is True


def test_a_dated_listing_tops_up_with_partial_rows_inside_the_window(conn):
    from src.store.query import query_combined

    rows = query_combined(conn, keyword=_QUERY, start_date="2026-03-02", limit=15)

    ids = _ids(rows)
    assert ids[0] == 2 and not rows[0].get("partial_match")
    assert sorted(ids[1:]) == [3, 4, 5]
    assert all(r["partial_match"] is True for r in rows[1:])
    assert 1 not in ids and 6 not in ids


def test_a_dated_listing_with_only_partial_matches_still_answers(conn):
    from src.store.query import query_combined

    rows = query_combined(conn, keyword=_QUERY, start_date="2026-03-10", limit=15)

    assert sorted(_ids(rows)) == [3, 4, 5]
    assert all(r["partial_match"] is True for r in rows)


def test_the_search_tool_with_a_since_filter_tops_up(tmp_path, monkeypatch):
    from src import mcp_server, mcp_surface
    from src.store.schema import get_connection

    path = str(tmp_path / "brain.db")
    _fill(create_database(path)).close()
    monkeypatch.setattr(mcp_server, "_get_conn", lambda: get_connection(path))

    out = mcp_surface.search(_QUERY, filter={"since": "2026-03-02"}, limit=15)

    ids = [r["email_id"] for r in out["result"]]
    assert ids[0] == 2
    assert sorted(ids[1:]) == [3, 4, 5]
