from __future__ import annotations

import asyncio
import sqlite3

EXPECTED_TOOLS = {
    "goldfish_search", "goldfish_context", "goldfish_remember", "goldfish_save_chat",
    "goldfish_recall", "goldfish_reflect", "goldfish_persona", "goldfish_status",
}


def test_server_exposes_every_tool(server):
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert set(tools) == EXPECTED_TOOLS
    for name in ("goldfish_search", "goldfish_recall", "goldfish_status"):
        assert tools[name].annotations.read_only_hint is True


def test_remember_then_recall(server):
    out = server.goldfish_remember("setup", "Dev env notes", "project", "Use uv.")
    assert out["written"].endswith("setup.md")
    assert server.goldfish_recall(name="setup") == {
        "name": "setup", "description": "Dev env notes", "type": "project", "body": "Use uv.",
    }
    assert [n["name"] for n in server.goldfish_recall(query="uv")["notes"]] == ["setup"]
    assert server.goldfish_recall(type="user") == {"notes": []}


def test_recall_unknown_note(server):
    assert "no memory named" in server.goldfish_recall(name="missing")["error"]


def test_saved_chat_is_searchable_but_not_indexed(server):
    out = server.goldfish_save_chat("Trip planning", "Booked flights. Hotel still open.")
    assert out["name"].startswith("chat-") and out["name"].endswith("-trip-planning")
    result = server.goldfish_search("hotel")
    # The sandbox has no transcript DB: brain says why, and the note still comes back.
    assert "transcript search unavailable" in result["error"]
    assert [n["name"] for n in result["notes"]] == [out["name"]]
    assert out["name"] not in server._store.index_path.read_text()


def test_reflect_without_transcripts(server):
    assert "no transcript history" in server.goldfish_reflect()["error"]


def test_persona(server):
    assert server.goldfish_persona()["available"] is False
    server.goldfish_remember("short-answers", "Asks for brevity late in the day", "insight", "Seen in 3 sessions.")
    persona = server.goldfish_persona()
    assert persona["available"] is True
    assert persona["insight_count"] == 1
    assert "## short-answers" in persona["content"]


def test_context_without_claude_mem(server):
    assert server.goldfish_context()["available"] is False


def test_context_reads_claude_mem_summaries(server, tmp_path, monkeypatch):
    db = tmp_path / "claude-mem.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE session_summaries (id INTEGER PRIMARY KEY, request TEXT, created_at TEXT)")
    con.executemany("INSERT INTO session_summaries (request, created_at) VALUES (?, ?)",
                    [("older", "2026-01-01T00:00:00Z"), ("newer", "2026-02-01T00:00:00Z")])
    con.commit()
    con.close()
    monkeypatch.setenv("CLAUDE_MEM_DB", str(db))
    out = server.goldfish_context(limit=1)
    assert out["available"] is True
    assert [s["request"] for s in out["summaries"]] == ["newer"]


def test_status(server):
    server.goldfish_remember("a", "d", "project", "b")
    status = server.goldfish_status()
    assert status["brain"]["ok"] is False
    assert status["claude_mem"]["ok"] is False
    assert status["memory_notes"]["count"] == 1
    assert status["persona"]["insight_count"] == 0
