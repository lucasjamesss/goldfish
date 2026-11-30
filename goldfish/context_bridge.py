"""Read-only bridge into claude-mem's SQLite store.

claude-mem owns its own database and worker process; goldfish never writes to it
and never runs claude-mem's own hooks/workers. This module only opens the DB
file in read-only mode (`mode=ro`) to surface recent session context alongside
brain's transcript search and memory_notes' curated facts, so one MCP server
can answer "what have we been doing" without the caller needing to know which
of the three backing stores has the answer.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def is_available(db_path: Path) -> bool:
    return db_path.exists()


STALE_AFTER_DAYS = 7


def freshness(db_path: Path) -> dict[str, Any]:
    """How old the newest session summary is. A database file that exists but has
    stopped receiving summaries is not healthy, so callers must not report it as ok."""
    if not is_available(db_path):
        return {"ok": False, "reason": f"no claude-mem database at {db_path}"}
    con = _connect_ro(db_path)
    try:
        cols = {row[1] for row in con.execute("PRAGMA table_info(session_summaries)")}
        if "created_at_epoch" not in cols:
            return {"ok": False, "reason": "session_summaries has no created_at_epoch; freshness unmeasured"}
        count, newest = con.execute("SELECT count(*), max(created_at_epoch) FROM session_summaries").fetchone()
    except sqlite3.OperationalError as e:
        return {"ok": False, "reason": f"cannot read session_summaries: {e}"}
    finally:
        con.close()
    if not newest:
        return {"ok": False, "summaries": count or 0, "reason": "no session summaries recorded"}
    from datetime import datetime, timezone
    newest_dt = datetime.fromtimestamp(newest / 1000, tz=timezone.utc)
    age_days = (datetime.now(timezone.utc) - newest_dt).days
    out: dict[str, Any] = {"ok": age_days <= STALE_AFTER_DAYS, "summaries": count,
                           "newest_summary": newest_dt.isoformat(timespec="seconds"), "age_days": age_days}
    if not out["ok"]:
        out["reason"] = (f"newest summary is {age_days} days old (limit {STALE_AFTER_DAYS}): claude-mem has stopped "
                         "writing summaries, so this tier is NOT recent context. Use goldfish_search or goldfish_recall.")
    return out


def recent_session_summaries(db_path: Path, limit: int = 10) -> list[dict[str, Any]]:
    if not is_available(db_path):
        return []
    con = _connect_ro(db_path)
    try:
        con.row_factory = sqlite3.Row
        cols = {row[1] for row in con.execute("PRAGMA table_info(session_summaries)")}
        order_col = "created_at" if "created_at" in cols else "id"
        rows = con.execute(
            f"SELECT * FROM session_summaries ORDER BY {order_col} DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def search_observations(db_path: Path, query: str, limit: int = 20) -> list[dict[str, Any]]:
    if not is_available(db_path):
        return []
    con = _connect_ro(db_path)
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT * FROM observations WHERE content LIKE ? ORDER BY id DESC LIMIT ?",
            (f"%{query}%", limit),
        ).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()
