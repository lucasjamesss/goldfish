"""The watch-lane scanner — a poll-scan, deliberately not an event listener.

A dead FSEvents/inotify listener is the canonical present-but-inactive failure:
it looks identical to a quiet day. A scheduler-run poll (60s) has no daemon
state to lose — its entire state is (glob result, floor.ingest_state), and the
scheduler restarts it every tick by construction. (Spec §2; P4 made Codex
scanner-only; P5 made deltas primary for hookless lanes.)
"""

from __future__ import annotations

import glob
import json
import re
from pathlib import Path

from .floor_db import read_conn
from .visit import visit_origin

# session-id extraction per lane, from the filename (all three dialects put it there)
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_SESSION_PATTERNS = {
    "cc_transcript": re.compile(rf"({_UUID})\.jsonl$"),
    "codex_rollout": re.compile(rf"rollout-.*?({_UUID})\.jsonl$"),
    "pi_session": re.compile(rf"({_UUID})\.jsonl$"),
}


# Claude Code subagents write <session-uuid>/subagents/agent-<id>.jsonl. The file
# name carries no uuid, so they were all skipped (370 files on 2026-12-01). Each
# gets its own floor identity "<parent-uuid>_agent-<id>": one ingest state per file.
# Workflow subagents sit one level deeper: subagents/workflows/wf_<id>/agent-<id>.jsonl.
_CC_SUBAGENT = re.compile(
    rf"({_UUID})/subagents/(?:workflows/(wf_[0-9A-Za-z_\-]+)/)?(agent-[0-9A-Za-z]+)\.jsonl$")


def session_from_filename(lane: str, path: Path) -> str | None:
    if lane == "cc_transcript":
        m = _CC_SUBAGENT.search(path.as_posix())
        if m:
            wf = f"{m.group(2)}_" if m.group(2) else ""
            return f"{m.group(1)}_{wf}{m.group(3)}"
    pat = _SESSION_PATTERNS.get(lane)
    if pat:
        m = pat.search(path.name)
        if m:
            return m.group(1)
    return None


def _lanes() -> list[dict]:
    with read_conn() as c:
        rows = c.execute(
            "SELECT lane, agent, mode, root_glob FROM floor.lanes WHERE enabled"
        ).fetchall()
    return [dict(zip(["lane", "agent", "mode", "root_glob"], r)) for r in rows]


def _known_sizes(lane: str) -> dict[str, int]:
    """session -> size at the last visit, for one lane, read in one query.

    visit_origin() opens the database for every file it is given. A tick visits
    every transcript on disk and nearly all are unchanged, so those opens were
    most of the tick: 1,702 opens and 37 of 47 s on 2026-12-23."""
    with read_conn() as c:
        return dict(c.execute(
            "SELECT f.session_hint, s.last_size FROM floor.ingest_state s "
            "JOIN floor.files f USING (file_id) WHERE f.lane = ?", [lane]).fetchall())


def scan_tick(only_lane: str | None = None) -> dict:
    """One scanner pass over every enabled lane. Returns a per-lane verdict census.

    Hook-mode lanes are scanned too — the scanner is the hook's backstop (shared
    ingest_state means they never double-ingest; the scanner only picks up what
    the hook missed: disabled hooks, subagent transcripts, missed Stops).
    """
    census: dict[str, dict] = {}
    for lane_row in _lanes():
        lane = lane_row["lane"]
        if only_lane and lane != only_lane:
            continue
        agent = lane_row["agent"]
        counts: dict[str, int] = {}
        skipped_no_session = 0
        # Ingest state is keyed by (lane, session). Two origin files that share a
        # session id (e.g. a worktree "bridge-session" stub next to the real
        # transcript) would otherwise alternate as "rewrites" and open a new
        # full-copy generation on every pass. Visit only the largest per session.
        by_session: dict[str, Path] = {}
        skipped_duplicate = 0
        for f in glob.glob(str(Path(lane_row["root_glob"]).expanduser()), recursive=True):
            p = Path(f)
            if not p.is_file() or p.name.startswith("."):
                continue
            session = session_from_filename(lane, p)
            if session is None:
                skipped_no_session += 1
                continue
            prev = by_session.get(session)
            if prev is None:
                by_session[session] = p
                continue
            skipped_duplicate += 1
            try:
                if p.stat().st_size > prev.stat().st_size:
                    by_session[session] = p
            except OSError:
                pass
        if skipped_duplicate:
            counts["skipped_duplicate_session"] = skipped_duplicate
        known = _known_sizes(lane)
        for session, p in by_session.items():
            try:
                # same test, same verdict as visit_origin(), without opening the database
                if session in known and p.stat().st_size == known[session]:
                    verdict = "unchanged"
                else:
                    verdict = visit_origin(lane, agent, p, session)
            except Exception as e:  # one bad file must not block the lane
                verdict = "error"
                counts.setdefault("_last_error", 0)
                census.setdefault("_errors", {}).setdefault(lane, []).append(
                    f"{p.name}: {type(e).__name__}: {e}"
                )
            counts[verdict] = counts.get(verdict, 0) + 1
        if skipped_no_session:
            counts["skipped_no_session_id"] = skipped_no_session
        census[lane] = counts
    return census


def main() -> None:  # pragma: no cover — CLI shim
    from .floor_db import init_db
    from .paths import ensure_layout

    ensure_layout([l["lane"] for l in [] ] or ["cc_transcript", "codex_rollout", "pi_session"])
    init_db()
    print(json.dumps(scan_tick(), indent=2, default=str))


if __name__ == "__main__":  # pragma: no cover
    main()
