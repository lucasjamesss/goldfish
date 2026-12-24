"""The visit algorithm + the shared chunk-ingest.

One code path feeds the floor from both directions:
  - scanner: origin file grew → consume new COMPLETE lines from origin
  - drain:   hook-spooled delta artifact → apply if it exactly extends the session

Invariants (preflight-proven):
  - lake/<lane>/<session>.jsonl is byte-identical prefix growth of the origin (P1)
  - only complete lines are consumed; a torn trailing line waits (newline-atomicity)
  - rewrite/truncation detected by prefix-sha → new GENERATION file, old kept
  - captured_at NOT NULL, ever (the 89/89 lesson)
  - the index takes one short transaction per chunk, so searches never wait for it
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import manifest, store
from .machine import machine_id
from .messages import Parser
from .paths import lake_file


def _sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _event_time(raw: bytes) -> str | None:
    """The line's OWN clock. CC / Codex / Pi all carry a top-level "timestamp" (measured)."""
    try:
        e = json.loads(raw)
        ts = e.get("timestamp")
        if isinstance(ts, str) and len(ts) >= 19:
            return ts
    except Exception:
        pass
    return None


def split_complete_lines(chunk: bytes) -> tuple[list[bytes], bytes]:
    """Complete lines (keepends) + the torn trailing remainder (not consumed)."""
    if not chunk:
        return [], b""
    lines = chunk.splitlines(keepends=True)
    if lines and not lines[-1].endswith(b"\n"):
        return lines[:-1], lines[-1]
    return lines, b""


def ingest_chunk(
    *,
    lane: str,
    agent: str,
    session: str,
    origin_path: str,
    chunk: bytes,
    gen: int,
    base_offset: int,
    base_line_no: int,
    captured_at: str,
    source: str,  # 'scan' | 'hook-delta' | 'hook-final'
    prefix=None,  # hashlib object over bytes [0, base_offset), when the caller has just read them
) -> int:
    """Append complete lines from `chunk` to the lake + manifest + index. Returns lines applied.

    Order of durability (store-and-forward): lake append FIRST, manifest SECOND,
    index LAST (cache). A crash between steps re-applies idempotently: the lake
    append is guarded by the length check; index inserts ignore rows they have.
    """
    lines, torn = split_complete_lines(chunk)
    if not lines:
        return 0
    body = b"".join(lines)

    lf = lake_file(lane, session, gen)
    lf.parent.mkdir(parents=True, exist_ok=True)
    cur = lf.stat().st_size if lf.exists() else 0
    if cur != base_offset:
        if cur >= base_offset + len(body):
            pass  # lake already holds these bytes (crash replay) — fall through to DB idempotent insert
        else:
            raise RuntimeError(
                f"lake integrity: {lf} is {cur} bytes, chunk expects base {base_offset} — refusing"
            )
    else:
        fd = os.open(lf, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, body)
        finally:
            os.close(fd)

    ev_first = _event_time(lines[0])
    manifest.append(
        {
            "lane": lane,
            "agent": agent,
            "session": session,
            "gen": gen,
            "byte_from": base_offset,
            "byte_to": base_offset + len(body),
            "line_from": base_line_no + 1,
            "line_to": base_line_no + len(lines),
            "chunk_sha256": _sha256(body),
            "captured_at": captured_at,
            "event_ts_first": ev_first,
            "machine_id": machine_id(),
            "origin_path": origin_path,
            "source": source,
        }
    )

    new_size = base_offset + len(body)
    if prefix is None:
        prefix = _hash_file(lf, base_offset)
    prefix.update(body)
    with store.write_conn() as c:
        model = c.execute("SELECT model FROM messages WHERE session_id = ? AND model IS NOT NULL "
                          "ORDER BY id DESC LIMIT 1", (session,)).fetchone() if agent == "pi" else None
        store.add_messages(c, lane, session, gen, Parser(agent, *(model or ())),
                           ((base_line_no + 1 + i, captured_at, raw) for i, raw in enumerate(lines)))
        store.save_state(c, lane, session, agent, origin_path, gen, new_size, base_line_no + len(lines),
                         prefix.hexdigest(), captured_at)
    return len(lines)


def _hash_file(path: Path, upto: int):
    """hashlib object over the first `upto` bytes."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while upto > 0 and (b := f.read(min(1 << 20, upto))):
            h.update(b)
            upto -= len(b)
    return h


def visit_origin(lane: str, agent: str, origin: Path, session: str) -> str:
    """One scanner visit to one origin file. Returns the growth verdict."""
    st = origin.stat()
    state = store.get_state(lane, session)
    captured_at = datetime.now(timezone.utc).isoformat()

    if state is None:
        with open(origin, "rb") as f:
            chunk = f.read()
        ingest_chunk(
            lane=lane, agent=agent, session=session, origin_path=str(origin),
            chunk=chunk, gen=1, base_offset=0, base_line_no=0,
            captured_at=captured_at, source="scan",
        )
        return "first"

    gen, last_off, last_ln = state["gen"], state["offset"], state["line_no"]

    if st.st_size == last_off:
        return "unchanged"

    # prefix check: did the bytes we already hold still hash the same in the ORIGIN?
    prefix = _hash_file(origin, last_off) if st.st_size >= last_off else None

    if prefix is None or prefix.hexdigest() != state["prefix_sha256"]:
        # rewrite/truncation (the proven silent-stop defect, fixed): new generation, keep the old
        new_gen = gen + 1
        with open(origin, "rb") as f:
            chunk = f.read()
        ingest_chunk(
            lane=lane, agent=agent, session=session, origin_path=str(origin),
            chunk=chunk, gen=new_gen, base_offset=0, base_line_no=0,
            captured_at=captured_at, source="scan",
        )
        return "rewrite"

    with open(origin, "rb") as f:
        f.seek(last_off)
        chunk = f.read()
    n = ingest_chunk(
        lane=lane, agent=agent, session=session, origin_path=str(origin),
        chunk=chunk, gen=gen, base_offset=last_off, base_line_no=last_ln,
        captured_at=captured_at, source="scan", prefix=prefix,
    )
    return "append" if n else "torn-wait"
