"""The index: where each transcript has been read to, its messages, and their full text.

One SQLite file. It is a cache: the first tick that finds none (a new install, or a new
paths.INDEX_VERSION) makes it from lake/ and manifest/. Write-ahead logging lets searches read while the recorder writes, and FTS5
takes new messages one at a time, so there is no index to rebuild and nothing to wait for.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from bisect import bisect_left
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .messages import Parser, clean
from .paths import brain_home, db_path, lake_dir, manifest_path

SCHEMA = """
CREATE TABLE lanes (
  lane TEXT PRIMARY KEY, agent TEXT NOT NULL, mode TEXT NOT NULL,
  root_glob TEXT NOT NULL, enabled INTEGER NOT NULL);
-- one row per transcript: the generation now growing and how far it has been read
CREATE TABLE files (
  lane TEXT NOT NULL, session TEXT NOT NULL, agent TEXT NOT NULL, abs_path TEXT NOT NULL,
  gen INTEGER NOT NULL, offset INTEGER NOT NULL, line_no INTEGER NOT NULL,
  prefix_sha256 TEXT NOT NULL,   -- sha256 of bytes [0, offset)
  captured_at TEXT NOT NULL,
  shared INTEGER NOT NULL DEFAULT 0,  -- the lake file is a clone of abs_path, or cannot be (share.py)
  PRIMARY KEY (lane, session));
CREATE TABLE messages (
  id INTEGER PRIMARY KEY, lane TEXT NOT NULL, session_id TEXT NOT NULL, gen INTEGER NOT NULL,
  line_no INTEGER NOT NULL, agent TEXT NOT NULL, role TEXT NOT NULL, model TEXT,
  event_time TEXT, captured_at TEXT NOT NULL, text TEXT NOT NULL, hash INTEGER NOT NULL,
  UNIQUE (session_id, gen, line_no, lane));
CREATE INDEX messages_hash ON messages(hash);
CREATE INDEX messages_time ON messages(event_time);
CREATE VIRTUAL TABLE fts USING fts5(
  text, content='messages', content_rowid='id', tokenize='porter unicode61 remove_diacritics 2');
"""

DEFAULT_LANES = [
    # Codex and Pi have no hook, so the scanner is their only source; for Claude Code it is the backstop.
    ("cc_transcript", "cc", "hook", "~/.claude/projects/**/*.jsonl"),
    ("codex_rollout", "codex", "watch", "~/.codex/sessions/**/*.jsonl"),
    ("pi_session", "pi", "watch", "~/.pi/agent/sessions/**/*.jsonl"),
]


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=60)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


@contextmanager
def write_conn(path: Path | None = None):
    """One transaction: committed on success, rolled back on an error."""
    conn = _connect(path or db_path())
    try:
        with conn:
            yield conn
    finally:
        conn.close()


@contextmanager
def read_conn():
    conn = sqlite3.connect(f"file:{db_path()}?mode=ro", uri=True, timeout=10)
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> dict | None:
    """Make sure an index exists. Returns rebuild()'s report when it had to build one."""
    return None if db_path().exists() else rebuild()


# ── writing ───────────────────────────────────────────────────────────────────

def _hash(text: str) -> int:
    normal = " ".join(text.lower().split())
    return int.from_bytes(hashlib.sha256(normal.encode("utf-8", "replace")).digest()[:8], "big", signed=True)


def add_messages(c: sqlite3.Connection, lane: str, session: str, gen: int, parser: Parser,
                 lines: Iterable[tuple[int, str, bytes]]) -> int:
    """Index the (line number, captured_at, bytes) lines that are messages. Returns how many were new."""
    added = 0
    for line_no, captured_at, raw in lines:
        m = parser.parse(raw)
        text = clean(m["text"], m["role"]) if m else ""
        if not text:
            continue
        text = text.encode("utf-8", "replace").decode()  # lone surrogates cannot be stored
        h = _hash(text)
        # A resumed Codex session writes its whole history again, and a rewritten file opens a new
        # generation: keep every row, but let search see each text once, where it was first said.
        seen = c.execute("SELECT 1 FROM messages WHERE hash = ? LIMIT 1", (h,)).fetchone()
        cur = c.execute(
            "INSERT OR IGNORE INTO messages (lane, session_id, gen, line_no, agent, role, model, event_time, "
            "captured_at, text, hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (lane, session, gen, line_no, m["agent"], m["role"], m["model"], m["event_time"], captured_at, text, h))
        if not cur.rowcount:
            continue
        added += 1
        if not seen:
            c.execute("INSERT INTO fts (rowid, text) VALUES (?, ?)", (cur.lastrowid, text))
    return added


def get_state(lane: str, session: str) -> dict | None:
    keys = ("gen", "offset", "line_no", "prefix_sha256")
    with read_conn() as c:
        row = c.execute(f"SELECT {', '.join(keys)} FROM files WHERE lane = ? AND session = ?",
                        (lane, session)).fetchone()
    return dict(zip(keys, row)) if row else None


def known_sizes(lane: str) -> dict[str, int]:
    """session -> bytes already read. One query, so a tick never asks file by file."""
    with read_conn() as c:
        return dict(c.execute("SELECT session, offset FROM files WHERE lane = ?", (lane,)))


def save_state(c: sqlite3.Connection, *row) -> None:
    """(lane, session, agent, abs_path, gen, offset, line_no, prefix_sha256, captured_at).
    A real origin path replaces a spool:// one and is never replaced by it."""
    c.execute(
        "INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,0) ON CONFLICT (lane, session) DO UPDATE SET "
        "abs_path = CASE WHEN excluded.abs_path LIKE 'spool://%' THEN abs_path ELSE excluded.abs_path END, "
        "gen = excluded.gen, offset = excluded.offset, line_no = excluded.line_no, "
        "prefix_sha256 = excluded.prefix_sha256, captured_at = excluded.captured_at, shared = 0", row)


# ── rebuilding ────────────────────────────────────────────────────────────────

LAKE_NAME = re.compile(r"^(?P<session>.+?)(?:\.g(?P<gen>\d+))?\.jsonl$")


def _manifest_chunks() -> dict[tuple, list[tuple]]:
    """(lane, session, gen) -> [(last line, captured_at, origin path, first event time)]"""
    chunks: dict[tuple, list[tuple]] = defaultdict(list)
    if manifest_path().exists():
        with open(manifest_path(), "rb") as f:
            for raw in f:
                e = json.loads(raw)
                if "line_to" in e:
                    chunks[e["lane"], e["session"], e["gen"]].append(
                        (e["line_to"], e["captured_at"], e["origin_path"], e.get("event_ts_first") or ""))
    for c in chunks.values():
        c.sort()
    return chunks


def _lanes_so_far() -> list[tuple]:
    """The lanes table of the index being replaced: someone may have disabled a lane or moved its folder."""
    for old in sorted(db_path().parent.glob("index-v*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True):
        conn = sqlite3.connect(f"file:{old}?mode=ro", uri=True, timeout=10)
        try:
            return conn.execute("SELECT lane, agent, mode, root_glob, enabled FROM lanes").fetchall()
        finally:
            conn.close()
    return [(*lane, 1) for lane in DEFAULT_LANES]


def rebuild() -> dict:
    """Build the index from lake/ + manifest/, then put it in place in one step."""
    new, lanes = db_path().with_suffix(".building"), _lanes_so_far()
    for left_by_a_crash in new.parent.glob(new.name + "*"):
        left_by_a_crash.unlink()
    chunks = _manifest_chunks()
    files = []
    for lane, agent, *_ in lanes:
        for p in lake_dir(lane).glob("*.jsonl"):
            m = LAKE_NAME.match(p.name)
            session, gen = m["session"], int(m["gen"] or 1)
            known = chunks.get((lane, session, gen)) or [
                (0, datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat(), f"spool://{lane}/{session}", "")]
            files.append((known[0][3] or known[0][1], session, gen, lane, agent, p, known))
    files.sort(key=lambda f: f[:3])  # oldest first: the first copy of a text is the one search shows
    newest_gen: dict[tuple, int] = {}
    for _, session, gen, lane, *_ in files:
        newest_gen[lane, session] = max(gen, newest_gen.get((lane, session), 0))
    total = 0
    conn = _connect(new)
    conn.executescript(SCHEMA)
    conn.executemany("INSERT INTO lanes VALUES (?,?,?,?,?)", lanes)
    for _, session, gen, lane, agent, path, known in files:
        ends, sha, size, n = [k[0] for k in known], hashlib.sha256(), 0, 0

        def lines():
            nonlocal size, n
            with open(path, "rb") as f:
                for raw in f:
                    sha.update(raw)
                    size, n = size + len(raw), n + 1
                    yield n, known[min(bisect_left(ends, n), len(known) - 1)][1], raw

        with conn:
            total += add_messages(conn, lane, session, gen, Parser(agent), lines())
            if gen == newest_gen[lane, session]:
                save_state(conn, lane, session, agent, known[-1][2], gen, size, n, sha.hexdigest(), known[-1][1])
    with conn:
        conn.execute("INSERT INTO fts (fts) VALUES ('optimize')")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    os.chmod(new, 0o600)
    os.replace(new, db_path())
    for old in db_path().parent.glob("index-v*.sqlite*"):
        if not old.name.startswith(db_path().name):
            old.unlink()
    return {"rebuilt_from_files": len(files), "messages": total}


# ── searching ─────────────────────────────────────────────────────────────────

_STOP = frozenset(
    "a about after again all also am an and any are as at be because been before being below between both but by can "
    "could did do does during each few for from further get got had has have he her here his how i if in into is it its "
    "just me more most my no not of off on once only or other our out over own same she should so some such than that "
    "the their them then there these they this through to too under until up us very was we were what when where which "
    "while who whom why will with would you your".split())

CANDIDATES = 100        # BM25 hits that are ranked again; more did not find more right answers
WINDOW = 500            # characters in which the query's words should stand together
PER_SESSION = 3         # hits from one session
RECENCY = (0.3, 30)     # share of the rank that fades, and its half-life in days
WEIGHTS = {"claude-code-subagent": 0.6, "user": 0.8}  # briefs and questions repeat a topic; answers settle it


def _terms(query: str) -> list[str]:
    """The query's words, without filler. "toll-free" stays one term and is searched as a phrase."""
    words = list(dict.fromkeys(re.findall(r"[^\W_]+(?:[-_./'][^\W_]+)*", query.lower())))
    return [w for w in words if w not in _STOP] or words


def _stem(word: str) -> str:
    return re.sub(r"(ing|ed|es|s)$", "", word) if len(word) > 4 else word


def _best_window(text: str, stems: list[str]) -> tuple[int, int]:
    """(how many of the stems stand within WINDOW characters of each other, where that is)."""
    low, found = text.lower(), []
    for i, stem in enumerate(stems):
        at = low.find(stem)
        while at != -1 and len(found) < 200 * (i + 1):
            found.append((at, i))
            at = low.find(stem, at + 1)
    found.sort()
    best = (0, 0)
    for a, (start, _) in enumerate(found):
        inside = {i for at, i in found[a:a + 200] if at < start + WINDOW}
        if len(inside) > best[0]:
            best = (len(inside), start)
            if len(inside) == len(stems):
                break
    return best


def _same(a: set[str], b: set[str]) -> bool:
    return min(len(a), len(b)) > 0.65 * max(len(a), len(b)) and len(a & b) > 0.8 * len(a | b)


COLUMNS = ("lane", "session_id", "gen", "line_no", "agent", "role", "model", "event_time", "captured_at", "text")


def search(query: str, limit: int = 10, agent: str | None = None, role: str | None = None) -> list[dict]:
    """Best messages for a query, best first, each with "rank" and "at" (where the matching passage starts).

    BM25 picks the candidates. They are ranked again by how many of the query's words they hold, how close
    together, how recent they are and who wrote them. A near copy of a better hit is left out."""
    terms = _terms(query)
    if not terms:
        return []
    where, args = "", [" OR ".join(f'"{t}"' for t in terms)]
    for column, value in (("agent", agent), ("role", role)):
        if value:
            where += f" AND m.{column} = ?"
            args.append(value)
    with read_conn() as c:
        rows = c.execute(
            f"SELECT {', '.join('m.' + x for x in COLUMNS)}, -bm25(fts) FROM fts JOIN messages m ON m.id = fts.rowid "
            f"WHERE fts MATCH ?{where} ORDER BY bm25(fts) LIMIT ?", (*args, CANDIDATES)).fetchall()
    stems, now, hits = [_stem(t) for t in terms], datetime.now(timezone.utc), []
    for row in rows:
        h = dict(zip(COLUMNS, row))
        low = h["text"].lower()
        together, h["at"] = _best_window(h["text"], stems)
        age = (now - datetime.fromisoformat(h["event_time"])).days if h["event_time"] else 365
        fades, half_life = RECENCY
        h["rank"] = (row[-1] * sum(s in low for s in stems) / len(stems) * max(together, 1) / len(stems)
                     * (1 - fades + fades * 0.5 ** (max(age, 0) / half_life))
                     * WEIGHTS.get(h["agent"], 1) * WEIGHTS.get(h["role"], 1))
        hits.append(h)
    hits.sort(key=lambda h: -h["rank"])
    chosen, words, per_session = [], [], defaultdict(int)
    for h in hits:
        if len(chosen) == limit:
            break
        w = set(re.findall(r"\w+", h["text"].lower()))
        if per_session[h["session_id"]] == PER_SESSION or any(_same(w, x) for x in words):
            continue
        per_session[h["session_id"]] += 1
        chosen.append(h)
        words.append(w)
    return chosen
