from __future__ import annotations

import sqlite3

import pytest

from goldfish import context_bridge


def _summaries_db(path, *, created_at=True):
    con = sqlite3.connect(path)
    extra = ", created_at TEXT" if created_at else ""
    con.execute(f"CREATE TABLE session_summaries (id INTEGER PRIMARY KEY, request TEXT{extra})")
    rows = [("first", "2026-03-01T00:00:00Z"), ("second", "2026-01-01T00:00:00Z"), ("third", "2026-02-01T00:00:00Z")]
    for request, ts in rows:
        if created_at:
            con.execute("INSERT INTO session_summaries (request, created_at) VALUES (?, ?)", (request, ts))
        else:
            con.execute("INSERT INTO session_summaries (request) VALUES (?)", (request,))
    con.commit()
    con.close()
    return path


def test_missing_database(tmp_path):
    db = tmp_path / "missing.db"
    assert context_bridge.is_available(db) is False
    assert context_bridge.recent_session_summaries(db) == []
    assert context_bridge.search_observations(db, "x") == []


def test_summaries_newest_first(tmp_path):
    db = _summaries_db(tmp_path / "cm.db")
    rows = context_bridge.recent_session_summaries(db, limit=2)
    assert [r["request"] for r in rows] == ["first", "third"]


def test_summaries_fall_back_to_id_order(tmp_path):
    db = _summaries_db(tmp_path / "cm.db", created_at=False)
    rows = context_bridge.recent_session_summaries(db)
    assert [r["request"] for r in rows] == ["third", "second", "first"]


def test_unexpected_schema_returns_nothing(tmp_path):
    db = tmp_path / "cm.db"
    sqlite3.connect(db).close()
    assert context_bridge.recent_session_summaries(db) == []
    assert context_bridge.search_observations(db, "x") == []


def test_search_observations(tmp_path):
    db = tmp_path / "cm.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE observations (id INTEGER PRIMARY KEY, content TEXT)")
    con.executemany("INSERT INTO observations (content) VALUES (?)", [("fixed the flaky test",), ("wrote docs",)])
    con.commit()
    con.close()
    assert [r["content"] for r in context_bridge.search_observations(db, "flaky")] == ["fixed the flaky test"]


def test_connection_is_read_only(tmp_path):
    db = _summaries_db(tmp_path / "cm.db")
    con = context_bridge._connect_ro(db)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            con.execute("DELETE FROM session_summaries")
    finally:
        con.close()
