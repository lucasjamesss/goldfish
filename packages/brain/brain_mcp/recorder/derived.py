"""Derived layer — dialect views over the schema-free floor, one messages table, FTS.

The floor stays schema-free; each VIEW alone knows one agent's vocabulary
(bob's v_jsonl_cc pattern — and raw payload stays reachable through the floor).
derived.messages is rebuilt idempotently (anti-join append); the FTS index is
NOT incremental (docs-measured) → rebuilt only when messages grew, at most once
per BRAIN_FTS_MIN_INTERVAL (default 600s); search_fts covers the unindexed tail.
"""

from __future__ import annotations

import os

import duckdb

from .floor_db import write_conn, read_conn


def _fts_min_interval() -> int:
    """Seconds between automatic FTS rebuilds (BRAIN_FTS_MIN_INTERVAL, default 600).
    A rebuild holds the write lock; at the 60s tick it ran on 1 in 3 ticks and
    made searches wait. Messages newer than the last build are still found by
    search_fts's unindexed-tail scan."""
    try:
        return max(0, int(os.environ.get("BRAIN_FTS_MIN_INTERVAL", "600")))
    except ValueError:
        return 600

DIALECT_SQL = """
CREATE SCHEMA IF NOT EXISTS dialects;
CREATE SCHEMA IF NOT EXISTS derived;

-- latest-generation floor rows only
CREATE OR REPLACE VIEW dialects.v_live AS
SELECT r.* FROM floor.raw_lines r
JOIN floor.ingest_state s ON s.file_id = r.file_id AND s.witness_gen = r.witness_gen;

-- Each raw line is parsed ONCE: json_extract with a list of paths returns every
-- field from one parse. One json_extract call per field re-parsed the whole line
-- per field, and DuckDB keeps a batch's parsed documents until the batch is done,
-- so ~8 copies of 2048 lines (tool results run to megabytes) blew the memory cap.
CREATE OR REPLACE VIEW dialects.v_cc AS
SELECT
  r.file_id, r.witness_gen, r.line_no, f.abs_path, f.session_hint AS session_id,
  r.event_time, r.captured_at,
  r.j[1] ->> '$' AS ev_type,
  r.j[2] ->> '$' AS role,
  r.j[3] ->> '$' AS model,
  r.j[4]         AS content,
  TRY_CAST(r.j[5] ->> '$' AS BOOLEAN) AS is_sidechain,
  r.j[6] ->> '$' AS cwd
FROM (SELECT l.*, json_extract(l.raw_line, ['$.type', '$.message.role', '$.message.model',
                                            '$.message.content', '$.isSidechain', '$.cwd']) AS j
      FROM dialects.v_live l WHERE l.agent = 'cc' AND json_valid(l.raw_line)) r
JOIN floor.files f USING (file_id);

CREATE OR REPLACE VIEW dialects.v_codex AS
SELECT
  r.file_id, r.witness_gen, r.line_no, f.abs_path, f.session_hint AS session_id,
  coalesce(r.event_time, TRY_CAST(r.j[1] ->> '$' AS TIMESTAMPTZ)) AS event_time,
  r.captured_at,
  r.j[2] ->> '$' AS envelope_type,
  r.j[3] ->> '$' AS body_type,
  r.j[4] ->> '$' AS role,
  r.j[5]         AS content
FROM (SELECT l.*, json_extract(l.raw_line, ['$.timestamp', '$.type', '$.payload.type',
                                            '$.payload.role', '$.payload.content']) AS j
      FROM dialects.v_live l WHERE l.agent = 'codex' AND json_valid(l.raw_line)) r
JOIN floor.files f USING (file_id);

CREATE OR REPLACE VIEW dialects.v_pi AS
SELECT
  q.file_id, q.witness_gen, q.line_no, q.abs_path, q.session_hint AS session_id,
  q.event_time, q.captured_at, q.ev_type,
  last_value(CASE WHEN q.ev_type='model_change' THEN q.model_id END IGNORE NULLS)
    OVER (PARTITION BY q.file_id, q.witness_gen ORDER BY q.line_no
          ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS model,
  q.role,
  q.content
FROM (SELECT p.*, p.j[1] ->> '$' AS ev_type, p.j[2] ->> '$' AS model_id,
             p.j[3] ->> '$' AS role, p.j[4] AS content
      FROM (SELECT r.*, f.abs_path, f.session_hint,
                   json_extract(r.raw_line, ['$.type', '$.modelId', '$.message.role',
                                             '$.message.content']) AS j
            FROM dialects.v_live r JOIN floor.files f USING (file_id)
            WHERE r.agent = 'pi' AND json_valid(r.raw_line)) p) q;

-- shared text extraction over the common block-array shape
CREATE OR REPLACE MACRO derived.text_of(content) AS
  CASE WHEN content IS NULL THEN NULL
       WHEN json_type(content) = 'VARCHAR' THEN json_extract_string(content, '$')
       WHEN json_type(content) = 'ARRAY' THEN
         array_to_string(list_transform(
           list_filter(json_extract(content,'$[*]'),
             x -> json_extract_string(x,'$.type') IN ('text','input_text','output_text')),
           x -> json_extract_string(x,'$.text')), chr(10))
       ELSE NULL END;

CREATE OR REPLACE VIEW derived.v_messages_all AS
SELECT 'cc:'||session_id||':'||witness_gen||':'||line_no AS msg_id,
       CASE WHEN coalesce(is_sidechain, false) THEN 'claude-code-subagent'
            ELSE 'claude-code' END AS agent, session_id, role, model,
       derived.text_of(content) AS text, event_time, captured_at,
       file_id, witness_gen, line_no
FROM dialects.v_cc
WHERE ev_type IN ('user','assistant') AND role IN ('user','assistant')
-- BY NAME matches columns by name, so every branch must alias msg_id, agent and
-- text. Unaliased, they became extra columns and Codex and pi rows had a NULL
-- msg_id and text, so the text filter in refresh() dropped every one of them.
UNION ALL BY NAME
SELECT 'codex:'||session_id||':'||witness_gen||':'||line_no AS msg_id,
       'codex' AS agent, session_id, role, NULL AS model,
       derived.text_of(content) AS text, event_time, captured_at, file_id, witness_gen, line_no
FROM dialects.v_codex
WHERE envelope_type='response_item' AND body_type='message' AND role IN ('user','assistant')
UNION ALL BY NAME
SELECT 'pi:'||session_id||':'||witness_gen||':'||line_no AS msg_id,
       'pi' AS agent, session_id, role, model,
       derived.text_of(content) AS text, event_time, captured_at, file_id, witness_gen, line_no
FROM dialects.v_pi
WHERE ev_type='message' AND role IN ('user','assistant');

CREATE TABLE IF NOT EXISTS derived.messages AS
  SELECT * FROM derived.v_messages_all WITH NO DATA;

-- when the FTS index was last built and how many rows it covered
CREATE TABLE IF NOT EXISTS derived.fts_meta (built_at TIMESTAMPTZ NOT NULL, n_rows BIGINT NOT NULL);

-- how far each file's current generation has been turned into messages. The rows still
-- to do are exactly ingest_state minus this, so a tick parses its own new lines only.
CREATE TABLE IF NOT EXISTS derived.progress (
  file_id TEXT PRIMARY KEY, witness_gen SMALLINT NOT NULL, line_no INTEGER NOT NULL);

-- which version of the derivation built derived.messages (see DERIVED_VERSION)
CREATE TABLE IF NOT EXISTS derived.version (version INTEGER NOT NULL);
"""

# Bump when a fix changes which floor rows become messages: the next refresh then
# does one full pass, so rows the old derivation missed are added. 2 = Codex and pi
# rows (unaliased union columns, see v_messages_all).
DERIVED_VERSION = 2

MESSAGE_COLUMNS = ("msg_id", "agent", "session_id", "role", "model", "text", "event_time",
                   "captured_at", "file_id", "witness_gen", "line_no")


def _migrate(c) -> bool:
    """Bring derived.messages up to DERIVED_VERSION. Returns True when the caller
    must do a full pass (and then call _mark_current). Drops the stray columns the
    unaliased union added: they only ever held NULLs, because the rows that would
    have filled them were filtered out."""
    row = c.execute("SELECT max(version) FROM derived.version").fetchone()
    if row[0] is not None and row[0] >= DERIVED_VERSION:
        return False
    cols = [r[0] for r in c.execute(
        "SELECT column_name FROM duckdb_columns() "
        "WHERE schema_name = 'derived' AND table_name = 'messages'").fetchall()]
    for col in cols:
        if col not in MESSAGE_COLUMNS:
            c.execute(f'ALTER TABLE derived.messages DROP COLUMN "{col.replace(chr(34), chr(34) * 2)}"')
    return True


def _mark_current(c) -> None:
    c.execute("DELETE FROM derived.version")
    c.execute("INSERT INTO derived.version VALUES (?)", [DERIVED_VERSION])


def _slice_bytes() -> int:
    """Raw floor bytes parsed per INSERT (BRAIN_REFRESH_SLICE_MB, default 64).

    DuckDB keeps a batch's parsed JSON until the batch is done, and tool results
    run to megabytes per line, so one statement over the whole floor needs far more
    than the memory cap. Slicing bounds the refresh's memory by this budget."""
    try:
        return max(1, int(os.environ.get("BRAIN_REFRESH_SLICE_MB", "64"))) * 1024 * 1024
    except ValueError:
        return 64 * 1024 * 1024


_MAX_PARTS = 200  # line ranges per slice, so one condition never grows huge


# floor rows of each file's current generation that are not in derived.messages yet
_PENDING = ("FROM dialects.v_live v LEFT JOIN derived.progress p "
            "ON p.file_id = v.file_id AND p.witness_gen = v.witness_gen "
            "WHERE v.line_no > coalesce(p.line_no, 0)")


def _slices(c, since: str | None, pending: bool) -> list[list[tuple]]:
    """Split the live cc/codex floor rows to parse into slices of about
    _slice_bytes() raw bytes. Each slice is a list of (file_id, witness_gen,
    first line, last line) ranges. Pi rows are left out: their model column is a
    window over the whole file, so they are refreshed in one piece."""
    source = _PENDING if pending else "FROM dialects.v_live v WHERE true"
    source, params = source + " AND v.agent IN ('cc', 'codex')", []
    if since is not None:
        source += " AND v.captured_at >= CAST(? AS TIMESTAMPTZ)"
        params.append(since)
    rows = c.execute(
        "SELECT slice, file_id, witness_gen, min(line_no), max(line_no) FROM ("
        "  SELECT v.file_id, v.witness_gen, v.line_no, sum(v.n_bytes) OVER ("
        "    ORDER BY v.file_id, v.witness_gen, v.line_no ROWS UNBOUNDED PRECEDING) // ? AS slice"
        f"  {source}) "
        "GROUP BY slice, file_id, witness_gen ORDER BY slice, file_id, witness_gen",
        [_slice_bytes(), *params]).fetchall()
    slices: list[list[tuple]] = []
    current = None
    for slice_no, file_id, gen, lo, hi in rows:
        if not slices or slice_no != current or len(slices[-1]) >= _MAX_PARTS:
            slices.append([])
        current = slice_no
        slices[-1].append((file_id, gen, lo, hi))
    return slices


def _insert_slice(c, sql: str, since_args: list, parts: list[tuple], skipped: list) -> None:
    """Insert one slice. If DuckDB still runs out of memory (a run of very large
    lines), split the slice in half and retry, down to single lines. A single line
    too large to parse within the cap is skipped and reported."""
    cond = " OR ".join(["(v.file_id = ? AND v.witness_gen = ? AND v.line_no BETWEEN ? AND ?)"]
                       * len(parts))
    args = [x for part in parts for x in part]
    try:
        c.execute(sql.format(cond=f"({cond})"), [*since_args, *args, *since_args])
        return
    except duckdb.OutOfMemoryException:
        pass
    if len(parts) > 1:
        halves = (parts[: len(parts) // 2], parts[len(parts) // 2:])
    else:
        file_id, gen, lo, hi = parts[0]
        if lo == hi:
            skipped.append({"file_id": file_id, "witness_gen": gen, "line_no": lo})
            return
        mid = (lo + hi) // 2
        halves = ([(file_id, gen, lo, mid)], [(file_id, gen, mid + 1, hi)])
    for half in halves:
        _insert_slice(c, sql, since_args, half, skipped)


def refresh(rebuild_fts: bool | None = None) -> dict:
    """Idempotent: (re)create views, append new messages, rebuild FTS if grew.

    Returns {"new_messages": n, "total": m, "fts_rebuilt": bool}.
    """
    with write_conn() as c:
        c.execute(DIALECT_SQL)
        full_pass = _migrate(c) or bool(rebuild_fts)
        before = c.execute("SELECT count(*) FROM derived.messages").fetchone()[0]
        # Incremental: only the floor rows past derived.progress. The first refresh
        # after an upgrade has no progress yet, so it takes a one-day window instead.
        # rebuild_fts=True (explicit `--fts`) does a full pass, and so does the first
        # refresh of an empty table. The anti-join keeps every case idempotent.
        # The cutoff is computed first and passed as a constant: as a scalar
        # subquery it was not pushed down through the UNION ALL views. The anti-join
        # side is cut to the same window, so the dedupe table stays small.
        cutoff = None
        pending = not full_pass and c.execute("SELECT count(*) FROM derived.progress").fetchone()[0] > 0
        # Kept as text: turning a TIMESTAMPTZ into a Python value needs pytz.
        if pending:
            cutoff = c.execute(f"SELECT CAST(min(v.captured_at) AS VARCHAR) {_PENDING}").fetchone()[0]
        elif not full_pass:
            cutoff = c.execute(
                "SELECT CAST(max(captured_at) - INTERVAL 1 DAY AS VARCHAR) "
                "FROM derived.messages").fetchone()[0]
        insert = (
            "INSERT INTO derived.messages BY NAME "
            "SELECT * FROM derived.v_messages_all v "
            "ANTI JOIN (SELECT msg_id FROM derived.messages {m_where}) m USING (msg_id) "
            "WHERE v.text IS NOT NULL AND length(v.text) > 0 AND {cond}{v_since}")
        since_args: list = []
        m_where = v_since = ""
        if cutoff is not None:
            m_where = "WHERE captured_at >= CAST(? AS TIMESTAMPTZ)"
            v_since = " AND v.captured_at >= CAST(? AS TIMESTAMPTZ)"
            since_args = [cutoff]
        sql = insert.format(m_where=m_where, v_since=v_since, cond="{cond}")
        skipped: list = []
        if not pending or cutoff is not None:  # pending with no cutoff: nothing is new
            for parts in _slices(c, cutoff, pending):
                _insert_slice(c, sql, since_args, parts, skipped)
            c.execute(sql.format(cond="v.agent = 'pi'"), [*since_args, *since_args])
            c.execute("INSERT OR REPLACE INTO derived.progress "
                      "SELECT file_id, witness_gen, last_line_no FROM floor.ingest_state s "
                      "WHERE NOT EXISTS (SELECT 1 FROM derived.progress p WHERE p.file_id = s.file_id "
                      "AND p.witness_gen = s.witness_gen AND p.line_no = s.last_line_no)")
        if full_pass:
            _mark_current(c)
    # The FTS build gets a fresh connection: after a large pass the first one's
    # buffers are full, and the index build then ran out of memory.
    with write_conn() as c:
        total = c.execute("SELECT count(*) FROM derived.messages").fetchone()[0]
        if rebuild_fts is None:
            meta = c.execute(
                "SELECT n_rows, epoch(now()) - epoch(built_at) FROM derived.fts_meta "
                "ORDER BY built_at DESC LIMIT 1").fetchone()
            has_index = c.execute(
                "SELECT count(*) FROM duckdb_schemas() WHERE schema_name = 'fts_derived_messages'"
            ).fetchone()[0] > 0
            if meta is None or not has_index:
                do_fts = total > 0  # first build, or index missing: build now
            else:
                do_fts = total != meta[0] and meta[1] >= _fts_min_interval()
        else:
            do_fts = rebuild_fts
        if do_fts:
            c.execute("INSTALL fts; LOAD fts;")
            c.execute("PRAGMA create_fts_index('derived.messages', 'msg_id', 'text', overwrite=1)")
            c.execute("DELETE FROM derived.fts_meta")
            c.execute("INSERT INTO derived.fts_meta VALUES (now(), ?)", [total])
    out = {"new_messages": total - before, "total": total, "fts_rebuilt": bool(do_fts)}
    if full_pass:
        out["full_pass"] = True
    if skipped:
        out["skipped_lines"] = skipped
    return out


def search_fts(query: str, limit: int = 10, min_rank: float = 0.0,
               agent: str | None = None, role: str | None = None) -> list[dict]:
    """BM25 hits, best-first. Empty list = caller renders the abstention (M1)."""
    where, params = [], [query]
    if agent:
        where.append("agent = ?")
        params.append(agent)
    if role:
        where.append("role = ?")
        params.append(role)
    extra = (" AND " + " AND ".join(where)) if where else ""
    with read_conn() as c:
        c.execute("LOAD fts;")
        rows = c.execute(
            f"""
            SELECT msg_id, agent, session_id, role, model, text, CAST(event_time AS VARCHAR) AS event_time, CAST(captured_at AS VARCHAR) AS captured_at,
                   file_id, witness_gen, line_no,
                   fts_derived_messages.match_bm25(msg_id, ?) AS rank
            FROM derived.messages
            WHERE rank IS NOT NULL AND rank >= {float(min_rank)}{extra}
            ORDER BY rank DESC LIMIT {int(limit)}
            """,
            params,
        ).fetchall()
        cols = ["msg_id","agent","session_id","role","model","text","event_time",
                "captured_at","file_id","witness_gen","line_no","rank"]
        hits = [dict(zip(cols, r)) for r in rows]
        if len(hits) < limit:
            hits += _unindexed_tail(c, query, limit - len(hits), min_rank, hits, where, params[1:])
    return hits


def _unindexed_tail(c, query: str, n: int, min_rank: float, hits: list[dict],
                    where: list[str], extra_params: list) -> list[dict]:
    """Messages captured after the last FTS build are invisible to match_bm25.
    Match them by plain term containment (every term, case-insensitive). The set
    is small: at most one rebuild interval of new messages."""
    terms = [t for t in query.lower().split() if t]
    try:  # epoch, not TIMESTAMPTZ: fetching a TIMESTAMPTZ into Python needs pytz
        built = c.execute("SELECT epoch(max(built_at)) FROM derived.fts_meta").fetchone()[0]
    except Exception:  # pre-upgrade DB without fts_meta: index covers everything
        return []
    if not terms or built is None:
        return []
    seen = {h["msg_id"] for h in hits}
    rank = max(min_rank, min((h["rank"] for h in hits), default=1.0))
    conds = ["epoch(captured_at) > ?"] + ["contains(lower(text), ?)"] * len(terms) + where
    rows = c.execute(
        "SELECT msg_id, agent, session_id, role, model, text, CAST(event_time AS VARCHAR), "
        "CAST(captured_at AS VARCHAR), file_id, witness_gen, line_no FROM derived.messages "
        f"WHERE {' AND '.join(conds)} ORDER BY captured_at DESC LIMIT {int(n) + len(seen)}",
        [built, *terms, *extra_params],
    ).fetchall()
    cols = ["msg_id","agent","session_id","role","model","text","event_time",
            "captured_at","file_id","witness_gen","line_no"]
    out = [{**dict(zip(cols, r)), "rank": rank} for r in rows if r[0] not in seen]
    return out[:n]
