"""The seven tool bodies — pure functions, no MCP dependency (server.py wraps them).

The response contract (spec §4 MUSTs):
  M1 cite-or-abstain: content rows carry {file, lines, sha256, ...}; zero hits ->
     {"abstained": true, "reason", "coverage", "hint"} — never a bare [].
  M2 every response carries measured_at + instrument.
  M3 unknown is never rendered as healthy; a reason is mandatory.
  M4 abstention states its coverage (lanes + dates + rows) and unmeasured lanes.
  M9 a zero names its scope.
  M10 read-only floor; backup writes only OUTSIDE the floor.
  M11 the search response reserves `attested` (absent until v2.1).
"""

from __future__ import annotations

import glob as _glob
import hashlib
import shutil
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path

from . import store
from .paths import brain_home, lake_file, manifest_path, spool_dir
from .store import read_conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _envelope(instrument: str, unmeasured: list[str] | None = None) -> dict:
    return {"measured_at": _now(), "instrument": instrument, "unmeasured": unmeasured or []}


def _lanes() -> list[dict]:
    with read_conn() as c:
        rows = c.execute("SELECT lane, agent, mode, root_glob, enabled FROM lanes").fetchall()
    return [dict(zip(["lane", "agent", "mode", "root_glob", "enabled"], r)) for r in rows]


def _local(ts: str | None) -> str | None:
    """Stored times are UTC; people read dates in their own zone."""
    return datetime.fromisoformat(ts).astimezone().isoformat(" ", "seconds") if ts else None


def _lake_rel(m: dict) -> str:
    return str(lake_file(m["lane"], m["session_id"], m["gen"]).relative_to(brain_home()))


def _citation(m: dict) -> dict:
    """Where a message is in the lake, and the sha256 of that line: `sed -n Np file | shasum -a 256`."""
    rel, n, sha = _lake_rel(m), m["line_no"], None
    if (brain_home() / rel).exists():
        with open(brain_home() / rel, "rb") as f:
            line = next(islice(f, n - 1, n), None)
        sha = hashlib.sha256(line).hexdigest() if line else None
    return {"file": rel, "lines": [n, n], "sha256": sha, "agent": m["agent"], "session_id": m["session_id"],
            "ts": _local(m["event_time"]), "role": m["role"]}


def _coverage() -> dict:
    with read_conn() as c:
        rows = c.execute("SELECT agent, count(*), min(event_time), max(event_time) FROM messages GROUP BY agent").fetchall()
    return {"lanes_searched": [r[0] for r in rows],
            "time_range": [_local(min((r[2] for r in rows if r[2]), default=None)),
                           _local(max((r[3] for r in rows if r[3]), default=None))] if rows else None,
            "rows": sum(r[1] for r in rows)}


def _messages(c, where: str, args: list, order: str, limit: int) -> list[dict]:
    rows = c.execute(f"SELECT {', '.join(store.COLUMNS)} FROM messages {where} ORDER BY {order} LIMIT ?", [*args, limit])
    return [dict(zip(store.COLUMNS, r)) for r in rows]


def excerpt(text: str, at: int = 0, chars: int = 600) -> str:
    """`chars` of the text from about `at`, started at a word and marked where it was cut."""
    if len(text) <= chars:
        return text
    start = max(0, min(at - chars // 6, len(text) - chars))
    if start:
        start = text.find(" ", start, start + 40) + 1 or start
    return ("… " if start else "") + text[start:start + chars].strip() + (" …" if start + chars < len(text) else "")


def _unwatched() -> list[str]:
    known = {l["lane"] for l in _lanes() if l["enabled"]}
    out = []
    probes = {"cc_transcript": "~/.claude/projects", "codex_rollout": "~/.codex/sessions",
              "pi_session": "~/.pi/agent/sessions", "cursor": "~/.cursor"}
    for lane, root in probes.items():
        if lane not in known and Path(root).expanduser().exists():
            out.append(f"lane '{lane}': present on disk but not watched — this response says nothing about it")
    return out


# ── 1. search ─────────────────────────────────────────────────────────────────

def search(query: str, agent: str | None = None, role: str | None = None,
           limit: int = 10, min_rank: float = 0.0, order: str = "rank", chars: int = 600) -> dict:
    hits = [h for h in store.search(query, limit=limit, agent=agent, role=role) if h["rank"] >= min_rank]
    if order in ("time_asc", "time_desc"):
        hits.sort(key=lambda h: h["event_time"] or "", reverse=order == "time_desc")
    cov = _coverage()
    env = _envelope(f"sqlite fts5 bm25 over {cov['rows']} messages, ranked again", _unwatched())
    if not hits:
        return {**env, "abstained": True,
                "reason": f"no message matches {query!r}" + (f" with rank >= {min_rank}" if min_rank else ""),
                "coverage": cov,
                "hint": "absence here is evidence only about the lanes and dates in coverage; "
                        "try other keywords or widen the date range", "hits": []}
    return {**env, "abstained": False, "ranker": "fts5 bm25 + words matched, nearness, recency", "coverage": cov,
            "hits": [{"excerpt": excerpt(h["text"], h["at"], chars), "rank": round(h["rank"], 3),
                      "citation": _citation(h)} for h in hits]}


# ── 2. get ────────────────────────────────────────────────────────────────────

def get(file: str, lines: list[int], expect_sha256: str | None = None, context: int = 0) -> dict:
    p = brain_home() / file
    env = _envelope(f"read {file} lines {lines[0]}-{lines[1]} + sha256")
    if not p.exists() or ".." in file or not file.startswith("lake/"):
        return {**env, "error": f"no such floor file: {file}", "verified": False}
    all_lines = p.read_bytes().splitlines(keepends=True)
    a, b = max(1, lines[0]), min(len(all_lines), lines[1])
    span = b"".join(all_lines[a - 1:b])
    sha = hashlib.sha256(span).hexdigest()
    verified = (sha == expect_sha256) if expect_sha256 else "no expectation supplied"
    resp = {**env,
            "lines": [{"n": i, "raw": all_lines[i - 1].decode("utf-8", "replace").rstrip("\n")}
                       for i in range(a, b + 1)],
            "sha256_of_span": sha, "verified": verified}
    if expect_sha256 and sha != expect_sha256:
        resp["warning"] = ("cited bytes differ from floor — file changed since indexing; "
                          "reindex or investigate. Reported, never repaired.")
    if context:
        resp["context_before"] = [{"n": i, "raw": all_lines[i - 1].decode("utf-8", "replace").rstrip("\n")}
                                   for i in range(max(1, a - context), a)]
        resp["context_after"] = [{"n": i, "raw": all_lines[i - 1].decode("utf-8", "replace").rstrip("\n")}
                                  for i in range(b + 1, min(len(all_lines), b + context) + 1)]
    return resp


def read_messages(file: str, line: int, around: int = 1, chars: int = 6000) -> dict:
    """The message at a citation and its neighbours, as text rather than raw JSON lines."""
    m = store.LAKE_NAME.match(Path(file).name)
    key = [m["session"], int(m["gen"] or 1)] if m else ["", 0]
    with read_conn() as c:
        before = _messages(c, "WHERE session_id = ? AND gen = ? AND line_no <= ?", [*key, line], "line_no DESC", around + 1)
        after = _messages(c, "WHERE session_id = ? AND gen = ? AND line_no > ?", [*key, line], "line_no", around)
    if not before or before[0]["line_no"] != line:
        return {"error": f"no message at {file} line {line}"}
    return {"file": file, "messages": [
        {"line": x["line_no"], "role": x["role"], "ts": _local(x["event_time"]), "text": excerpt(x["text"], chars=chars)}
        for x in [*reversed(before), *after]]}


# ── 3. recent ─────────────────────────────────────────────────────────────────

def recent(hours: int = 24, agent: str | None = None, role: str | None = None,
           limit: int = 20) -> dict:
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="milliseconds")
    where, args = "WHERE event_time >= ?", [since]
    for column, value in (("agent", agent), ("role", role)):
        if value:
            where += f" AND {column} = ?"
            args.append(value)
    with read_conn() as c:
        hits = _messages(c, where, args, "event_time DESC", limit)
    cov = _coverage()
    env = _envelope(f"messages where event_time >= now()-{hours}h", _unwatched())
    if not hits:
        return {**env, "hits": [], "ranker": "time_desc",
                "note": f"0 events in the last {hours}h across lanes {cov['lanes_searched']} — "
                        f"coverage, not silence", "coverage": cov}
    return {**env, "ranker": "time_desc", "coverage": cov,
            "hits": [{"excerpt": excerpt(h["text"]), "citation": _citation(h)} for h in hits]}


# ── 4. sessions ───────────────────────────────────────────────────────────────

def _sessions(where: str, args: list, limit: int) -> list[dict]:
    """Newest sessions first, each at its newest generation."""
    keys = ("agent", "session_id", "lane", "gen", "first_ts", "last_ts", "n_messages", "n_user_turns")
    with read_conn() as c:
        rows = c.execute(
            "SELECT agent, session_id, lane, max(gen), min(event_time), max(event_time), count(*), sum(role = 'user') "
            f"FROM messages WHERE event_time IS NOT NULL {where} GROUP BY agent, session_id, lane "
            "ORDER BY max(event_time) DESC LIMIT ?", [*args, limit]).fetchall()
    out = [dict(zip(keys, r)) for r in rows]
    for s in out:
        s["file"] = _lake_rel(s)
        s["first_ts"], s["last_ts"] = _local(s["first_ts"]), _local(s["last_ts"])
        del s["lane"], s["gen"]
    return out


def sessions(date: str | None = None, agent: str | None = None, limit: int = 50) -> dict:
    where, args = "", []
    if date:
        where += " AND date(event_time, 'localtime') = ?"
        args.append(date)
    if agent:
        where += " AND agent = ?"
        args.append(agent)
    found = _sessions(where, args, limit)
    return {**_envelope(f"messages grouped by session{' for ' + date if date else ''}"), "sessions": found,
            "note": None if found else "0 sessions matched — scope: messages, filters as given"}


def session_digests(limit: int = 5, chars: int = 400) -> dict:
    """Newest main sessions (subagents excluded), each with its opening ask and its
    latest reply — a cheap "what have we been doing" built from the messages themselves,
    so it can never go stale the way a separate summariser can."""
    found = _sessions(" AND agent <> 'claude-code-subagent'", [], limit)
    with read_conn() as c:
        for s in found:
            for key, role, order in (("opening_ask", "user", "event_time, id"), ("latest_reply", "assistant", "event_time DESC, id DESC")):
                m = _messages(c, "WHERE session_id = ? AND role = ? AND event_time IS NOT NULL", [s["session_id"], role], order, 1)
                s[key] = excerpt(" ".join(m[0]["text"].split()), chars=chars) if m else None
    return {**_envelope("messages: newest sessions, first user turn + last assistant turn"), "sessions": found}


# ── 5. health ─────────────────────────────────────────────────────────────────

def health() -> dict:
    lanes_out = []
    counts = {"fresh": 0, "stale": 0, "unknown": 0, "disabled": 0}
    grace = 300  # 5 min: 2 drain cadences + slack
    for l in _lanes():
        entry = {"lane": l["lane"], "mode": l["mode"]}
        if not l["enabled"]:
            entry.update(verdict="disabled", reason="lane disabled in the lanes table")
            counts["disabled"] += 1
            lanes_out.append(entry)
            continue
        root = l["root_glob"].split("*")[0].rstrip("/")
        rootp = Path(root).expanduser()
        origin_newest = None
        if rootp.exists():
            mts = [Path(f).stat().st_mtime for f in _glob.glob(
                str(Path(l["root_glob"]).expanduser()), recursive=True)[:5000]]
            if mts:
                origin_newest = datetime.fromtimestamp(max(mts), tz=timezone.utc)
        with read_conn() as c:
            floor_last = c.execute("SELECT max(captured_at) FROM files WHERE lane = ?", [l["lane"]]).fetchone()[0]
        entry["origin_path"] = root
        entry["origin_newest"] = str(origin_newest) if origin_newest else None
        entry["floor_last_captured"] = str(floor_last) if floor_last else None
        entry["instrument"] = f"stat mtimes over {l['root_glob']} vs max(captured_at) lane={l['lane']}"
        if origin_newest is None:
            entry.update(verdict="unknown",
                         reason="origin path empty or unobservable — unmeasured, not healthy")
            counts["unknown"] += 1
        elif floor_last is None:
            entry.update(verdict="stale", staleness_seconds=None,
                         reason="origin has content; floor has never captured this lane")
            counts["stale"] += 1
        else:
            fl = datetime.fromisoformat(floor_last)
            if fl.tzinfo is None:
                fl = fl.replace(tzinfo=timezone.utc)
            gap = (origin_newest - fl).total_seconds()
            entry["staleness_seconds"] = max(0, int(gap))
            if gap <= grace:
                entry["verdict"] = "fresh"; counts["fresh"] += 1
            else:
                entry["verdict"] = "stale"; counts["stale"] += 1
        lanes_out.append(entry)
    env = _envelope("origin-vs-floor per lane; 'unknown' means unmeasured, not healthy, "
                    "and no summary relabels it", _unwatched())
    return {**env, "lanes": lanes_out, "summary": counts}


# ── 6. capture_status ─────────────────────────────────────────────────────────

def capture_status() -> dict:
    home = brain_home()
    spool_stats = {}
    for l in _lanes():
        sd = spool_dir(l["lane"])
        files = [f for f in sd.glob("*.jsonl")] if sd.exists() else []
        oldest = min((f.stat().st_mtime for f in files), default=None)
        spool_stats[l["lane"]] = {
            "depth_files": len(files),
            "oldest_age_seconds": int(datetime.now(timezone.utc).timestamp() - oldest) if oldest else None,
        }
    hb = {}
    hdir = home / "health"
    if hdir.exists():
        for f in hdir.iterdir():
            age = int(datetime.now(timezone.utc).timestamp() - f.stat().st_mtime)
            hb[f.name] = {"last_run_age_seconds": age}
    lake_files = sum(1 for _ in (home / "lake").rglob("*.jsonl")) if (home / "lake").exists() else 0
    env = _envelope("spool globs + health/ heartbeat file mtimes (side effects, never self-report)")
    return {**env, "spool": spool_stats, "heartbeats": hb or {"note": "no heartbeat files — machinery has never run, or hooks not installed"},
            "floor": {"lake_files": lake_files, "manifest_exists": manifest_path().exists()}}


# ── 7. backup ─────────────────────────────────────────────────────────────────

def backup(dest: str, verify_samples: int = 8) -> dict:
    """Sync lake/ + manifest/ to dest (pure-add), then verify by re-hashing a sample.
    Writes only OUTSIDE the floor (M10). The verify can fail — that is the point."""
    import json as _json
    import random
    d = Path(dest).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    home = brain_home()
    copied = 0
    for src in [home / "lake", home / "manifest"]:
        if not src.exists():
            continue
        for f in src.rglob("*"):
            if f.is_file():
                rel = f.relative_to(home)
                target = d / rel
                if not target.exists() or target.stat().st_size != f.stat().st_size:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, target)
                    copied += 1
    # verify: sample manifest entries, re-hash the copied span source files
    lake_copies = list((d / "lake").rglob("*.jsonl")) if (d / "lake").exists() else []
    sample = random.sample(lake_copies, min(verify_samples, len(lake_copies)))
    verified = 0
    mismatches = []
    for f in sample:
        rel = f.relative_to(d)
        orig = home / rel
        if orig.exists() and hashlib.sha256(f.read_bytes()).hexdigest() == hashlib.sha256(orig.read_bytes()).hexdigest():
            verified += 1
        else:
            mismatches.append(str(rel))
    env = _envelope(f"copy lake/+manifest/ -> {d}; sha256 re-hash of {len(sample)} sampled files at dest")
    return {**env, "dest": str(d), "files_copied": copied,
            "verified": f"{verified}/{len(sample)}", "mismatches": mismatches or None}
