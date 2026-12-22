from __future__ import annotations

import asyncio
import sqlite3

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

EXPECTED_TOOLS = {
    "goldfish_search", "goldfish_context", "goldfish_remember", "goldfish_save_chat",
    "goldfish_read", "goldfish_recall", "goldfish_reflect", "goldfish_persona", "goldfish_status",
    "goldfish_wiki", "goldfish_wiki_write", "goldfish_wiki_lint",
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
    assert "no transcript index" in server.goldfish_reflect()["error"]


def test_persona(server):
    assert server.goldfish_persona()["available"] is False
    server.goldfish_remember("short-answers", "Asks for brevity late in the day", "insight", "Seen in 3 sessions.")
    persona = server.goldfish_persona()
    assert persona["available"] is True
    assert persona["insight_count"] == 1
    assert "## short-answers" in persona["content"]


def test_context_without_claude_mem(server):
    assert server.goldfish_context()["available"] is False


def test_context_appends_claude_mem_archive(server, tmp_path, monkeypatch):
    db = tmp_path / "claude-mem.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE session_summaries (id INTEGER PRIMARY KEY, request TEXT, created_at TEXT)")
    con.executemany("INSERT INTO session_summaries (request, created_at) VALUES (?, ?)",
                    [("older", "2026-01-01T00:00:00Z"), ("newer", "2026-02-01T00:00:00Z")])
    con.commit()
    con.close()
    monkeypatch.setenv("CLAUDE_MEM_DB", str(db))
    out = server.goldfish_context(limit=1)
    # No transcript recorder in the test environment: context reports why, and the
    # claude-mem archive is still appended and labelled.
    assert out["available"] is False and "reason" in out
    assert [s["request"] for s in out["claude_mem_archive"]["summaries"]] == ["newer"]


def test_status(server):
    server.goldfish_remember("a", "d", "project", "b")
    status = server.goldfish_status()
    assert status["brain"]["ok"] is False
    assert status["claude_mem"]["archive_present"] is False
    assert status["memory_notes"]["count"] == 1
    assert status["persona"]["insight_count"] == 0


def test_unsafe_note_name_is_refused_with_a_reason(server, tmp_path):
    args = {"name": "../../.claude/CLAUDE", "description": "d", "type": "project", "content": "c"}
    try:
        asyncio.run(server.mcp.call_tool("goldfish_remember", args))
    except ToolError as e:
        assert not isinstance(e, UnexpectedToolError)
        assert "invalid note name" in str(e)
    else:
        raise AssertionError("goldfish_remember accepted a path as a note name")
    assert not list(tmp_path.rglob("CLAUDE.md"))


def test_bad_note_type_is_refused_with_a_reason(server):
    args = {"name": "a", "description": "d", "type": "fact", "content": "c"}
    try:
        asyncio.run(server.mcp.call_tool("goldfish_remember", args))
    except ToolError as e:
        assert not isinstance(e, UnexpectedToolError)
        assert "type must be one of" in str(e)
    else:
        raise AssertionError("goldfish_remember accepted an unknown type")


def test_other_crashes_stay_generic(server, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("internal detail")

    monkeypatch.setattr(server._store, "list", boom)
    try:
        asyncio.run(server.mcp.call_tool("goldfish_status", {}))
    except UnexpectedToolError as e:
        assert "internal detail" not in str(e)
    else:
        raise AssertionError("expected the crash to surface as UnexpectedToolError")


def test_bad_supersedes_name_is_refused_before_anything_is_written(server, tmp_path):
    args = {"name": "plan-v2", "description": "d", "type": "project", "content": "c",
            "supersedes": ["../outside"]}
    try:
        asyncio.run(server.mcp.call_tool("goldfish_remember", args))
    except ToolError as e:
        assert not isinstance(e, UnexpectedToolError)
        assert "invalid note name" in str(e)
    else:
        raise AssertionError("expected the call to be refused")
    assert not (server._store.root / "plan-v2.md").exists()


def test_supersede_hides_old_note_from_index(server):
    server.goldfish_remember("plan-v1", "old plan", "project", "a")
    out = server.goldfish_remember("plan-v2", "new plan", "project", "b", supersedes=["plan-v1", "missing"])
    assert out["superseded"] == ["plan-v1"] and out["not_found"] == ["missing"]
    old = server.goldfish_recall(name="plan-v1")
    assert old["superseded_by"] == "plan-v2"


def test_read_only_env_drops_write_tools(monkeypatch):
    import asyncio

    from goldfish import server

    monkeypatch.setenv("GOLDFISH_READ_ONLY", "1")
    server.apply_read_only()
    try:
        names = {t.name for t in asyncio.run(server.mcp.list_tools())}
        assert "goldfish_search" in names and "goldfish_recall" in names
        assert not names & set(server.WRITE_TOOLS)
    finally:
        server.mcp.add_tool(server.goldfish_remember, title="Write a curated, durable memory note")
        server.mcp.add_tool(server.goldfish_save_chat, title="Save a summary of this conversation")
        server.mcp.add_tool(server.goldfish_wiki_write, title="Create or update a wiki page")
        server.mcp.add_tool(server.goldfish_wiki_lint, title="Wiki health check and ingest queue")
