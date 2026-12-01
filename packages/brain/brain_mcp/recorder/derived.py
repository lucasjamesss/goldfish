"""Derived layer — dialect views over the schema-free floor, one messages table, FTS.

The floor stays schema-free; each VIEW alone knows one agent's vocabulary
(bob's v_jsonl_cc pattern — and raw payload stays reachable through the floor).
derived.messages is rebuilt idempotently (anti-join append); the FTS index is
NOT incremental (docs-measured) → rebuilt only when messages grew, at most once
per BRAIN_FTS_MIN_INTERVAL (default 600s); search_fts covers the unindexed tail.
"""

from __future__ import annotations

import os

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

CREATE OR REPLACE VIEW dialects.v_cc AS
SELECT
  r.file_id, r.witness_gen, r.line_no, f.abs_path, f.session_hint AS session_id,
  r.event_time, r.captured_at,
  json_extract_string(r.raw_line, '$.type')       AS ev_type,
  json_extract_string(r.raw_line, '$.message.role')  AS role,
  json_extract_string(r.raw_line, '$.message.model') AS model,
  json_extract(r.raw_line, '$.message.content')   AS content,
  TRY_CAST(json_extract_string(r.raw_line, '$.isSidechain') AS BOOLEAN) AS is_sidechain,
  json_extract_string(r.raw_line, '$.cwd')        AS cwd
FROM dialects.v_live r JOIN floor.files f USING (file_id)
WHERE r.agent = 'cc' AND json_valid(r.raw_line);

CREATE OR REPLACE VIEW dialects.v_codex AS
SELECT
  r.file_id, r.witness_gen, r.line_no, f.abs_path, f.session_hint AS session_id,
  coalesce(r.event_time, TRY_CAST(json_extract_string(r.raw_line,'$.timestamp') AS TIMESTAMPTZ)) AS event_time,
  r.captured_at,
  json_extract_string(r.raw_line, '$.type')            AS envelope_type,
  json_extract_string(r.raw_line, '$.payload.type')    AS body_type,
  json_extract_string(r.raw_line, '$.payload.role')    AS role,
  json_extract(r.raw_line, '$.payload.content')        AS content
FROM dialects.v_live r JOIN floor.files f USING (file_id)
WHERE r.agent = 'codex' AND json_valid(r.raw_line);

CREATE OR REPLACE VIEW dialects.v_pi AS
SELECT
  q.file_id, q.witness_gen, q.line_no, q.abs_path, q.session_hint AS session_id,
  q.event_time, q.captured_at, q.ev_type,
  last_value(CASE WHEN q.ev_type='model_change'
             THEN json_extract_string(q.raw_line,'$.modelId') END IGNORE NULLS)
    OVER (PARTITION BY q.file_id, q.witness_gen ORDER BY q.line_no
          ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS model,
  json_extract_string(q.raw_line, '$.message.role')    AS role,
  json_extract(q.raw_line, '$.message.content')        AS content
FROM (SELECT r.*, f.abs_path, f.session_hint,
             json_extract_string(r.raw_line,'$.type') AS ev_type
      FROM dialects.v_live r JOIN floor.files f USING (file_id)
      WHERE r.agent = 'pi' AND json_valid(r.raw_line)) q;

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
UNION ALL BY NAME
SELECT 'codex:'||session_id||':'||witness_gen||':'||line_no,
       'codex', session_id, role, NULL AS model,
       derived.text_of(content), event_time, captured_at, file_id, witness_gen, line_no
FROM dialects.v_codex
WHERE envelope_type='response_item' AND body_type='message' AND role IN ('user','assistant')
UNION ALL BY NAME
SELECT 'pi:'||session_id||':'||witness_gen||':'||line_no,
       'pi', session_id, role, model,
       derived.text_of(content), event_time, captured_at, file_id, witness_gen, line_no
FROM dialects.v_pi
WHERE ev_type='message' AND role IN ('user','assistant');

CREATE TABLE IF NOT EXISTS derived.messages AS
  SELECT * FROM derived.v_messages_all WITH NO DATA;

-- when the FTS index was last built and how many rows it covered
CREATE TABLE IF NOT EXISTS derived.fts_meta (built_at TIMESTAMPTZ NOT NULL, n_rows BIGINT NOT NULL);
"""


def refresh(rebuild_fts: bool | None = None) -> dict:
    """Idempotent: (re)create views, append new messages, rebuild FTS if grew.

    Returns {"new_messages": n, "total": m, "fts_rebuilt": bool}.
    """
    with write_conn() as c:
        c.execute(DIALECT_SQL)
        before = c.execute("SELECT count(*) FROM derived.messages").fetchone()[0]
        # Incremental: only floor rows captured since the newest message (minus a
        # 1-day safety margin; the anti-join keeps it idempotent). Without this
        # every 60s tick re-parsed the whole floor — JSON over every raw line —
        # which is what made the recorder's RAM and IO scale with total history.
        # rebuild_fts=True (explicit `--fts`) still does a full pass.
        watermark = (
            "" if rebuild_fts else
            "AND v.captured_at >= (SELECT coalesce(max(captured_at), TIMESTAMPTZ '1970-01-01') "
            "FROM derived.messages) - INTERVAL 1 DAY "
        )
        c.execute(
            "INSERT INTO derived.messages "
            "SELECT * FROM derived.v_messages_all v "
            "ANTI JOIN derived.messages m USING (msg_id) "
            "WHERE v.text IS NOT NULL AND length(v.text) > 0 " + watermark
        )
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
    return {"new_messages": total - before, "total": total, "fts_rebuilt": bool(do_fts)}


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
