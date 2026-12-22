"""Goldfish MCP server — one set of tools over four memory tiers:

  goldfish_wiki       -> wiki (compiled knowledge: index, pages, backlinks; read first)
  goldfish_wiki_write -> wiki (create or update a page; index and log kept by goldfish)
  goldfish_wiki_lint  -> wiki (health check plus the queue of notes/sessions to ingest)

  goldfish_search    -> brain (full transcript history, cited file+line+sha256)
  goldfish_read      -> brain (a cited message in full, with its neighbours)
  goldfish_context   -> brain (newest sessions: opening ask + latest reply)
  goldfish_remember  -> memory_notes (write a curated, durable note)
  goldfish_recall    -> memory_notes (read/search curated notes)
  goldfish_save_chat -> memory_notes (conversation summary, for chat apps
                        that keep no transcripts on disk)
  goldfish_reflect   -> brain (raw cited evidence of the user's own recurring
                        language — frustration, habit, drive, goal talk —
                        never a synthesized conclusion; see its docstring)
  goldfish_persona   -> memory_notes (PERSONA.md — every insight note
                        accumulated so far, as one evolving document)
  goldfish_status    -> health across all backends

brain-mcp and claude-mem each remain independently installable and useful; this
server does not replace them, it gives a caller one place to ask "what do we
know" without deciding up front which tier holds the answer.
"""

from __future__ import annotations

import asyncio
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.server.stdio import stdio_server

from . import config
from . import context_bridge
from .wiki import CATEGORIES as WIKI_CATEGORIES, WikiStore
from memory_notes import MemoryStore, Note
from memory_notes.store import check_name


class _MCPServer(MCPServer):
    """MCPServer that tells the model why a call was rejected.

    The SDK replaces the text of any exception it does not expect with "Error executing
    tool <name>". goldfish raises ValueError for bad arguments (an unknown note type, an
    unsafe note name), and the model needs that text to retry with valid ones.
    """

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as e:
            if isinstance(e.__cause__, ValueError):
                raise ToolError(f"Error executing tool {name}: {e.__cause__}") from e.__cause__
            raise


mcp = _MCPServer(
    "goldfish",
    title="goldfish — unified memory",
    instructions=(
        "One MCP server over four memory tiers for AI coding agents: "
        "goldfish_wiki (compiled wiki: interlinked pages you write and keep current), "
        "goldfish_search (brain-mcp: full cited transcript history), "
        "goldfish_context (brain-mcp: newest sessions, opening ask + latest reply), "
        "goldfish_remember/goldfish_recall (memory_notes: curated durable facts). "
        "\n\n"
        "The wiki is the compiled layer (the LLM Wiki pattern): knowledge is built once "
        "from notes and sessions and then kept current, instead of being re-derived from "
        "fragments on every question. You are its maintainer; goldfish does the "
        "bookkeeping (index, log, sources, backlinks). Three operations. "
        "QUERY: for any question about the user, a project, a person, a tool or a past "
        "decision, call goldfish_wiki() for the index, open the pages that fit, and go "
        "to goldfish_search / goldfish_recall only for what the pages lack. When your "
        "answer is a synthesis worth keeping (a comparison, an analysis, a connection), "
        "file it back with goldfish_wiki_write(category='answer'). "
        "INGEST: when a session decided, built, learnt or changed something that "
        "outlives it, update every page it touches before you finish (the project page's "
        "'## Now', '## Decisions', a new page for a new entity), citing "
        "session:<id>, note:<name>, url: or file: sources. Read the page first and keep "
        "what is still true: goldfish_wiki_write replaces the body. When a new source "
        "disagrees with a page, record both sides under '## Contradictions'; never "
        "silently pick one. "
        "LINT: goldfish_wiki_lint() lists broken links, orphans, pages older than their "
        "sources and the queue of notes and sessions no page cites yet. Work it when the "
        "user asks to tidy or compile memory, or when you have spare turns. "
        "Conventions live in SCHEMA.md (returned by goldfish_wiki(page='schema')). Never "
        "write secrets into a page. "
        "\n\n"
        "Persona evaluation — entirely at your own discretion, never required: "
        "goldfish_reflect gathers raw cited evidence of the user's own recurring "
        "language (frustration, habit, drive, goal talk); it never concludes "
        "anything itself. If a real pattern holds up across multiple genuine "
        "citations, you may write it via goldfish_remember(type='insight', ...) — "
        "phrased as tentative noticing anchored to evidence, never diagnosis. "
        "goldfish_persona reads back everything accumulated this way so far as "
        "one evolving document — over time it can end up holding patterns the "
        "user has never explicitly named themselves. You decide, in each moment, "
        "whether drawing on it would genuinely improve your response or help the "
        "user — the way a good long-term collaborator notices things without "
        "narrating them. When you do use it, keep it rare, well-placed, and tied "
        "to real evidence; never a running commentary on who the user is. "
        "\n\n"
        "Corrections and confirmed preferences from the user: save them right away "
        "with goldfish_remember(type='feedback', ...), body = the rule, then "
        "'**Why:**' and '**How to apply:**' lines. MEMORY.md indexes durable notes "
        "only (not chat summaries or insights), so keep names and descriptions "
        "specific enough to decide relevance from the one-liner. "
        "\n\n"
        "goldfish_status reports which backends are actually installed and healthy."
        "\n\n"
        "Chat apps (e.g. Claude Desktop's chat, any plan including free) don't "
        "write transcripts to disk, so brain has nothing to search there. In that "
        "case goldfish is the only memory: at the start of a conversation call "
        "goldfish_recall (no args) to see what's known, save lasting facts with "
        "goldfish_remember as they come up, and before a meaningful conversation "
        "ends call goldfish_save_chat with a short summary so goldfish_search can "
        "find it later."
    ),
)

_store = MemoryStore(config.memory_home())
_wiki = WikiStore(config.wiki_home())


@mcp.tool(title="Search full transcript history (cited or abstained)",
          annotations={"readOnlyHint": True})
def goldfish_search(query: str, agent: Optional[str] = None, limit: int = 10) -> dict[str, Any]:
    """Search full AI conversation history (Claude Code, Codex, etc.) via brain-mcp.

    Every hit is a passage of a real message with its citation (file under ~/.brain, line,
    sha256 of that line) — never a synthesized/paraphrased claim. goldfish_read(file, line)
    gives the whole message and the ones around it.

    Also matches saved notes (including goldfish_save_chat summaries) under
    "notes" — the only history available to chat apps that keep no transcripts.
    """
    out: dict[str, Any] = {}
    # Curated notes are hand-picked and current; raw transcript is evidence. Notes go first.
    if notes := _search_notes(query, min(limit, 3)):
        out["notes_first"] = ("curated notes are the current record, transcript hits are supporting evidence; "
                              "whole note: goldfish_recall(name)")
        out["notes"] = notes
    if pages := _wiki.search(query, limit=3):
        out["wiki_first"] = "compiled pages match: open them with goldfish_wiki(page=...) before reading raw hits"
        out["wiki"] = pages
    try:
        found = _brain_api().search(query, agent=agent, limit=limit, chars=EXCERPT_CHARS)
    except Exception as e:  # noqa: BLE001 - no brain data must not hide note matches
        return {**out, "error": f"transcript search unavailable: {e}"}
    if found["abstained"]:
        return {**out, **{k: found[k] for k in ("abstained", "reason", "coverage", "hint", "hits")}}
    cov = found["coverage"]
    out["searched"] = f"{cov['rows']} messages, {cov['time_range'][0][:10]} to {cov['time_range'][1][:10]}"
    if found["unmeasured"]:
        out["unmeasured"] = found["unmeasured"]
    out["hits"] = [{"excerpt": h["excerpt"], "file": h["citation"]["file"], "line": h["citation"]["lines"][0],
                    "sha256": h["citation"]["sha256"], "by": f"{h['citation']['agent']} {h['citation']['role']}",
                    "ts": h["citation"]["ts"]} for h in found["hits"]]
    return {"abstained": False, **out}


EXCERPT_CHARS = 420


@mcp.tool(title="Read a cited message in full, with its neighbours", annotations={"readOnlyHint": True})
def goldfish_read(file: str, line: int, around: int = 1, max_chars: int = 6000) -> dict[str, Any]:
    """The message behind a goldfish_search hit (its `file` and `line`) and the `around`
    messages before and after it in that session. Each is cut at `max_chars`."""
    return _brain_api().read_messages(file, line, around=around, chars=max_chars)


def _brain_api():
    """brain's API, or RuntimeError when there's no transcript DB to read.

    Chat-app-only installs (Claude Desktop) never create the DB.
    """
    try:
        from brain_mcp.recorder import api as brain_api
        from brain_mcp.recorder.paths import db_path
    except ImportError:
        raise RuntimeError("brain-mcp not installed — see packages/brain in the goldfish repo") from None
    if not db_path().exists():
        raise RuntimeError("no transcript index on this machine (only Claude Code / Codex sessions are recorded; "
                           "after an install or upgrade the recorder's first tick builds it in a few minutes)")
    return brain_api


def _search_notes(query: str, limit: int) -> list[dict[str, Any]]:
    """Notes matching most of the query words, best match first, then newest.

    A note need not contain every word (a real question rarely matches a note
    verbatim): it must hit at least 60% of the meaningful words. Hits in the
    name or description count double; superseded notes sink to the bottom.
    """
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2 and w not in _NOTE_STOP]
    if not words:
        return []
    scored = []
    for n in _store.list():
        head = f"{n.name} {n.description}".lower()
        body = n.body.lower()
        matched = [w for w in words if w in head or w in body]
        if len(matched) / len(words) < 0.6:
            continue
        score = sum(2 if w in head else 1 for w in matched) / (2 * len(words))
        scored.append((bool(n.superseded_by), -score, n))
    scored.sort(key=lambda t: (t[0], t[1], _neg_date(t[2].updated)))
    return [{"name": n.name, "type": n.type, "description": n.description, "updated": n.updated,
             **({"superseded_by": n.superseded_by} if n.superseded_by else {}),
             "excerpt": _best_passage(n.body, words)} for _, _, n in scored[:limit]]


def _best_passage(body: str, words: list[str], chars: int = 500) -> str:
    """The run of whole lines, about `chars` long, that holds most of the words."""
    if len(body) <= chars:
        return body
    lines = [x for x in body.splitlines() if x.strip()]
    best, passage = -1, ""
    for i in range(len(lines)):
        run = lines[i]
        for more in lines[i + 1:]:
            if len(run) + len(more) >= chars:
                break
            run += "\n" + more
        found = sum(w in run.lower() for w in words)
        if found > best:
            best, passage = found, run
    if len(passage) > chars:  # one long line: start near its first match
        at = min((i for w in words if (i := passage.lower().find(w)) >= 0), default=0)
        passage = passage[max(0, at - 80):][:chars]
    return passage + " …"


_NOTE_STOP = frozenset("the and for with that this what when where which who how was were are did does has have "
                       "about from into our you your his her its not but can".split())


def _neg_date(d: str) -> int:
    try:
        return -datetime.fromisoformat(d).toordinal()
    except ValueError:
        return 0


@mcp.tool(title="Recent sessions: what we have been doing", annotations={"readOnlyHint": True})
def goldfish_context(limit: int = 5) -> dict[str, Any]:
    """Newest Claude Code / Codex sessions from the transcript recorder, each with its
    opening ask and latest reply. Old claude-mem summaries, if that archive still
    exists, are appended and labelled as archive."""
    out: dict[str, Any] = {}
    try:
        out["sessions"] = _brain_api().session_digests(limit=limit)["sessions"]
        out["available"] = True
    except Exception as e:  # noqa: BLE001 - surface backend failure, keep the archive path
        out["available"] = False
        out["reason"] = f"transcript recorder unavailable: {e}"
    db = config.claude_mem_db()
    if context_bridge.is_available(db):
        fresh = context_bridge.freshness(db)
        out["claude_mem_archive"] = {
            "note": "goldfish reads recent context from the transcript recorder; these claude-mem summaries are an archive, not recent context",
            "newest_summary": fresh.get("newest_summary"),
            "summaries": context_bridge.recent_session_summaries(db, limit=min(limit, 3)),
        }
    return out


@mcp.tool(title="Write a curated, durable memory note")
def goldfish_remember(name: str, description: str, type: str, content: str,
                      supersedes: Optional[list[str]] = None) -> dict[str, Any]:
    """Write a curated, durable memory note (user/feedback/project/reference/insight).

    Use this for facts worth carrying into future sessions — not for raw
    transcript or session context (both come from the recorder automatically)
    — only hand-picked, still-true facts.

    type="insight" is for tentative, evidence-linked pattern observations about
    the user (see goldfish_reflect) — distinct from type="user" (settled facts)
    because insights are interpretive and should be revisited/pruned over time,
    not treated as permanent truth.

    `supersedes`: names of older notes this one replaces (e.g. a new "current
    plan" retiring earlier plans). They stay on disk and searchable but leave
    MEMORY.md, so outdated plans stop loading into every session.
    """
    # Check every name before writing anything, so a bad name in `supersedes`
    # cannot leave the new note saved and the call reported as failed.
    for old in supersedes or []:
        check_name(old)
    note = Note(name=name, description=description, type=type, body=content)
    path = _store.write(note)
    out: dict[str, Any] = {"written": str(path)}
    if supersedes:
        out["superseded"] = [old for old in supersedes if _store.supersede(old, name)]
        out["not_found"] = [old for old in supersedes if old not in out["superseded"]]
    return out


@mcp.tool(title="Save a summary of this conversation")
def goldfish_save_chat(title: str, summary: str) -> dict[str, Any]:
    """Save a summary of the current conversation so future chats can find it.

    For chat apps that don't record transcripts (e.g. Claude Desktop chat).
    Call it before a meaningful conversation ends, or when the user asks to
    save/remember this chat. `summary` should cover what was discussed,
    decided, and left to do — enough to pick the thread back up later.
    Coding agents with transcript capture (Claude Code, Codex) don't need it.
    """
    now = datetime.now(timezone.utc)
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:50] or "chat"
    name = f"chat-{now:%Y%m%d-%H%M%S}-{slug}"
    note = Note(name=name, description=title.replace("\n", " "), type="chat", body=summary)
    path = _store.write(note)
    return {"written": str(path), "name": name}


@mcp.tool(title="Read or search curated memory notes", annotations={"readOnlyHint": True})
def goldfish_recall(name: Optional[str] = None, query: Optional[str] = None, type: Optional[str] = None) -> dict[str, Any]:
    """Read a curated memory note by name, or search/list curated notes."""
    if name:
        try:
            note = _store.read(name)
        except FileNotFoundError as e:
            return {"error": str(e)}
        out = {"name": note.name, "description": note.description, "type": note.type, "body": note.body}
        if note.superseded_by:
            out["superseded_by"] = note.superseded_by
            out["warning"] = f"superseded: read {note.superseded_by} for the current version"
        return out
    if query:
        notes = _store.search(query)
    else:
        notes = _store.list(type=type)
    notes = sorted(notes, key=lambda n: bool(n.superseded_by))  # current notes first
    return {"notes": [{"name": n.name, "description": n.description, "type": n.type,
                       **({"superseded_by": n.superseded_by} if n.superseded_by else {})} for n in notes]}


@mcp.tool(title="Read the compiled wiki: index, a page, or a search", annotations={"readOnlyHint": True})
def goldfish_wiki(page: Optional[str] = None, query: Optional[str] = None) -> dict[str, Any]:
    """The compiled wiki — read this before raw notes or transcripts.

    No arguments: the index (every page, one line each, by category) and the last
    log entries. `page`: that page in full, with its sources and the pages linking
    to it (`page="schema"` returns the conventions). `query`: pages matching it.

    Pages are the maintained synthesis of notes and sessions: current state,
    decisions, contradictions already flagged, links to related pages. Cite a page
    as wiki:<name>; follow its sources when the user needs the primary record.
    """
    if page:
        if page.lower() == "schema":
            _wiki.ensure()
            return {"schema": _wiki.schema_path.read_text()}
        try:
            p = _wiki.read(page)
        except FileNotFoundError as e:
            return {"error": str(e), "similar": _wiki.search(page.replace("-", " "), limit=5)}
        return {"page": p.name, "title": p.title, "category": p.category, "summary": p.summary,
                "created": p.created, "updated": p.updated, "sources": p.sources, "links": p.links(),
                "backlinks": _wiki.backlinks(p.name), "body": p.body}
    if query:
        return {"pages": _wiki.search(query, limit=8)}
    if not _wiki.exists():
        return {"pages": 0, "empty": "the wiki has no pages yet: call goldfish_wiki_lint() for the ingest queue, "
                                     "then create pages with goldfish_wiki_write",
                "categories": list(WIKI_CATEGORIES)}
    _wiki.ensure()
    return {"index": _wiki.index_path.read_text(), "recent_log": _wiki.log_tail(8), **_wiki.status()}


@mcp.tool(title="Create or update a wiki page")
def goldfish_wiki_write(page: str, title: str, category: str, summary: str, content: str,
                        sources: Optional[list[str]] = None, op: str = "ingest",
                        log_note: str = "") -> dict[str, Any]:
    """Create or replace one wiki page; goldfish updates index.md and log.md.

    `page`: lowercase-hyphenated name ("my-app"). `category`: person, project,
    client, tool, concept, decision, howto, answer or topic. `summary`: one line that
    lets a reader decide from the index whether to open the page. `content`: the
    markdown body without the H1 — sections "## Now", "## Details", "## Decisions",
    "## Contradictions", "## Open questions", "## Related" as they apply; link other
    pages as [[page-name]].

    `content` REPLACES the body: to update a page, read it first and send the whole
    revised body. `sources` are merged with the page's existing ones — pass the new
    ones: "note:<name>", "session:<id>", "url:<link>", "file:<path>". `op` is what
    this write is: "ingest" (folding in a source), "query" (filing an answer back),
    "lint" (a fix from the health check) or "edit". A single source usually touches
    several pages; write each one.
    """
    return _wiki.write(page, title, category, summary, content, sources=sources, op=op, note=log_note)


@mcp.tool(title="Wiki health check and ingest queue", annotations={"readOnlyHint": False})
def goldfish_wiki_lint(stale_days: int = 30, recent_sessions: int = 15) -> dict[str, Any]:
    """Health-check the wiki and list what is waiting to be compiled.

    Findings: broken [[links]], orphan pages, pages with no sources, pages older
    than a note they cite, pages not updated in `stale_days`, pages with open
    contradictions or open questions. The ingest queue lists curated notes and
    recent sessions that no page cites yet. `next_steps` says what to do, in order.
    The check is deterministic (no model call); the fixing is yours. Each run is
    recorded in the wiki log.
    """
    sessions: list[dict[str, Any]] = []
    try:
        for s in _brain_api().session_digests(limit=recent_sessions, chars=160)["sessions"]:
            sessions.append({"session_id": s["session_id"], "agent": s["agent"], "last": s["last_ts"],
                             "messages": s["n_messages"], "opening_ask": s["opening_ask"]})
    except Exception:  # noqa: BLE001 - no transcript DB: lint the pages and notes we do have
        pass
    return _wiki.lint(notes=_store.list(), sessions=sessions, stale_days=stale_days)


DEFAULT_REFLECTION_QUERIES = [
    "frustrated", "annoying", "I hate when", "why does this keep happening",
    "I always", "I never", "every time I", "I keep",
    "should have", "I need to", "burnt out", "overwhelmed", "tired of",
    "excited about", "proud of", "love this",
]


@mcp.tool(title="Gather raw cited evidence of the user's own recurring language",
          annotations={"readOnlyHint": True})
def goldfish_reflect(focus: Optional[str] = None, limit_per_query: int = 5) -> dict[str, Any]:
    """Evidence for behavioral/preference patterns — never this tool's own conclusion.

    Searches role='user' only (their words, not the agent's) across full transcript
    history via brain. Pass `focus` for one specific angle (e.g. "decisions I keep
    reversing"); omit it to run a default battery covering frustration, habit, drive,
    and goal language.

    This tool does not diagnose, summarize, or conclude anything about the user —
    it hands back excerpts with citations, same as goldfish_search. Turning that
    into an actual observation — and judging whether it's even worth keeping — is
    the calling agent's job. If a real pattern shows up across multiple citations,
    write it with goldfish_remember(type="insight", ...), phrased as tentative
    pattern-noticing anchored to the evidence, never as a firm psychological claim.
    Mention it in conversation rarely, only when it's genuinely useful in the
    moment — this is not a running personality commentary.
    """
    try:
        brain_api = _brain_api()
    except RuntimeError as e:
        return {"error": str(e)}

    queries = [focus] if focus else DEFAULT_REFLECTION_QUERIES
    results = []
    for q in queries:
        hits = brain_api.search(q, role="user", limit=limit_per_query)
        if not hits.get("abstained"):
            results.append({"query": q, "hits": hits.get("hits", [])})
    return {
        "note": "raw cited evidence only — pattern synthesis is the calling agent's job, not this tool's",
        "queries_run": len(queries),
        "queries_with_hits": len(results),
        "results": results,
    }


@mcp.tool(title="Persona evaluation — everything learned about the user so far",
          annotations={"readOnlyHint": True})
def goldfish_persona() -> dict[str, Any]:
    """The cumulative persona file: every insight note, aggregated into one document.

    Entirely optional and at your own discretion — nothing requires you to
    call this or to use what it returns. It exists so a capable agent can
    occasionally draw on real, evidence-linked patterns about the user built
    up over goldfish_reflect calls over time — to shape tone, or catch
    something worth mentioning — the way a good long-term collaborator would.

    Every entry traces back to cited evidence (see goldfish_reflect); nothing
    here is a diagnosis, and entries are meant to be revisited as they age,
    not treated as permanent truth. Use judgment about whether and when
    surfacing something from this file actually helps the user in the
    moment — this is not a mandate to comment on who they are.
    """
    if not _store.persona_path.exists():
        return {"available": False, "reason": "no persona notes recorded yet — see goldfish_reflect"}
    content = _store.persona_path.read_text()
    insight_count = len(_store.list(type="insight"))
    return {"available": True, "insight_count": insight_count, "content": content}


@mcp.tool(title="Health across all memory tiers", annotations={"readOnlyHint": True})
def goldfish_status() -> dict[str, Any]:
    """Health summary across all memory tiers."""
    status: dict[str, Any] = {}

    try:
        status["brain"] = _brain_api().health()
    except Exception as e:  # noqa: BLE001 - surface any backend failure as status, not a crash
        status["brain"] = {"ok": False, "error": str(e)}

    db = config.claude_mem_db()
    # goldfish no longer reads claude-mem for recent context. Its DB, if present, is
    # an archive: report it, but a missing archive is not a health failure.
    status["claude_mem"] = {"retired": True, "archive_present": context_bridge.is_available(db),
                            "db_path": str(db)}

    notes = _store.list()
    status["memory_notes"] = {"ok": True, "count": len(notes), "root": str(_store.root),
                              "superseded": sum(1 for n in notes if n.superseded_by)}
    status["wiki"] = _wiki.status()
    status["persona"] = {
        "insight_count": len(_store.list(type="insight")),
        "path": str(_store.persona_path),
    }

    return status


WRITE_TOOLS = ("goldfish_remember", "goldfish_save_chat", "goldfish_wiki_write", "goldfish_wiki_lint")


def apply_read_only() -> None:
    """Drop the write tools when GOLDFISH_READ_ONLY=1 (e.g. for a chat app that should only read)."""
    if os.environ.get("GOLDFISH_READ_ONLY", "").strip().lower() in ("1", "true", "yes"):
        for name in WRITE_TOOLS:
            mcp.remove_tool(name)


async def serve_socket(path: Path) -> None:
    """One process for every client on this machine: each connection is its own MCP session,
    in the same newline-delimited JSON as stdio, so `nc -U <path>` is a complete client-side
    server command. The socket is a file only this user can open; nothing listens on a network."""

    class Out:
        def __init__(self, writer: asyncio.StreamWriter):
            self.writer = writer

        async def write(self, text: str) -> None:
            self.writer.write(text.encode())

        async def flush(self) -> None:
            await self.writer.drain()

    async def session(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        low = mcp._lowlevel_server
        try:
            async with stdio_server(reader, Out(writer)) as (read, write):
                await low.run(read, write, low.create_initialization_options())
        except* (ConnectionError, BrokenPipeError):
            pass  # the client went away
        finally:
            writer.close()

    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    old = os.umask(0o177)
    try:
        listener = await asyncio.start_unix_server(session, path, limit=64 * 1024 * 1024)
    finally:
        os.umask(old)
    async with listener:
        await listener.serve_forever()


def main(socket: str | None = None) -> None:
    apply_read_only()
    if socket:
        asyncio.run(serve_socket(Path(socket).expanduser()))
    else:
        mcp.run()


if __name__ == "__main__":
    main()
