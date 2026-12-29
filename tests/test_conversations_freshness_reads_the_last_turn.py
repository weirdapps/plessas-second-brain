"""Conversations freshness reads the newest loaded turn, not the newest session start.

On 2026-12-28 23:52 the mini's health check sent sb-brain-freshness a /fail for
"Conversations 2d 1h STALE", and the estate page carried it red all day. Nothing
was broken: the owner had worked for two days in sessions continued across
compactions (one started 12-23), each pushed and regrown into the store, its
ended_at 12-29 03:46Z. Only one new session had been started, and it was too
short to export yet. MAX(started_at) measures how recently a session BEGAN, which
is the owner's habit, not whether the export works. MAX(ended_at) measures the
newest turn the store holds, which is what a broken sync would freeze.
"""

import importlib.util
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

HEALTH_CHECK_PATH = Path(__file__).parent.parent / "scripts" / "health_check.py"


@pytest.fixture
def hc():
    spec = importlib.util.spec_from_file_location("health_check", HEALTH_CHECK_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _db(rows):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE conversations (session_id TEXT, started_at TEXT, ended_at TEXT)")
    db.execute("CREATE TABLE conversation_turns (id INTEGER)")
    db.executemany("INSERT INTO conversations VALUES (?, ?, ?)", rows)
    return db


def _iso(delta):
    return (datetime.now(UTC) - delta).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def test_a_long_session_that_went_on_today_is_fresh(hc):
    db = _db([("s1", _iso(timedelta(days=6)), _iso(timedelta(hours=3)))])
    assert hc.check_conversations(db)["status"] == "OK"


def test_nothing_loaded_for_three_days_is_stale(hc):
    db = _db([("s1", _iso(timedelta(days=6)), _iso(timedelta(days=3)))])
    assert hc.check_conversations(db)["status"] == "STALE"


def test_a_row_without_an_end_falls_back_to_its_start(hc):
    db = _db([("s1", _iso(timedelta(hours=5)), None)])
    assert hc.check_conversations(db)["status"] == "OK"
