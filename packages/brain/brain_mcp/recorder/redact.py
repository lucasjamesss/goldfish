"""Value-level secret redaction across the whole capture path.

`brain-mcp redact` tombstones whole lake lines. That loses the message around
the secret, leaves the copy in the index, and — because the lake must stay a
byte-identical prefix of its origin — makes the next tick on a live session see
a "rewrite" and re-import the secret from the untouched origin file.

This module instead overwrites each secret VALUE with a same-length marker
everywhere it lives: origin transcript, every lake generation and the index. Same length keeps every byte offset, file size and line
number valid, so citations still resolve. Stored prefix hashes are recomputed
so the scanner keeps treating the files as plain append-only growth.

Rules:
  - Dry run unless apply=True. Values never leave this process (ids only).
  - Rotate the secret at its source first: redaction hides it, it does not
    revoke it.
  - The whole apply runs under one index transaction, so a recorder tick
    can never observe origin and floor half-redacted.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import manifest
from .paths import brain_home, lake_file
from .secrets import PATTERNS, digest
from .store import write_conn
from .visit import _hash_file

# Cheap pre-filter before running every regex over a file.
_PREFIXES = ("ghp_", "gho_", "sbp_", "sk-ant-", "sk-proj-", "AKIA", "xox", "PRIVATE KEY", "eyJhbGciOi")
_GEN_RE = re.compile(r"^(?P<session>.+?)(?:\.g(?P<gen>\d+))?\.jsonl$")


def marker(secret_id: str, length: int) -> str:
    """Same-length replacement. Secrets in scope are all >= 40 chars, so the id fits."""
    m = f"[REDACTED:{secret_id}]"
    return (m + "x" * length)[:length]


def _find_values(ids: set[str]) -> dict[str, str]:
    """id -> value, read from the lake. Kept in memory only."""
    found: dict[str, str] = {}
    for f in sorted((brain_home() / "lake").rglob("*.jsonl")):
        text = f.read_text(errors="replace")
        if not any(k in text for k in _PREFIXES):
            continue
        for pat in PATTERNS.values():
            for m in set(pat.findall(text)):
                d = digest(m)
                if d in ids:
                    found[d] = m
        if len(found) == len(ids):
            break
    return found


def _overwrite(path: Path, pairs: list[tuple[bytes, bytes]], apply: bool) -> int:
    """In-place, same-length overwrite at every occurrence. Never rewrites the
    file, so an agent appending to it concurrently loses nothing."""
    data = path.read_bytes()
    hits = []
    for old, new in pairs:
        start = 0
        while (i := data.find(old, start)) != -1:
            hits.append((i, new))
            start = i + len(old)
    if apply and hits:
        with open(path, "r+b") as fh:
            for off, new in hits:
                fh.seek(off)
                fh.write(new)
    return len(hits)


def redact_values(ids: list[str], apply: bool = False, reason: str = "") -> dict:
    want = set(ids)
    values = _find_values(want)
    missing = sorted(want - set(values))
    pairs_str = [(v, marker(i, len(v))) for i, v in values.items()]
    pairs = [(v.encode(), m.encode()) for v, m in pairs_str]
    report: dict = {"apply": apply, "ids": sorted(values), "not_found": missing,
                    "lake_files": {}, "origin_files": {}, "messages": 0,
                    "prefix_updates": 0, "prefix_mismatch": []}
    if not pairs:
        return report

    # The slow full-lake read runs WITHOUT the DB lock (a first version held it
    # for 9 min and starved every recorder tick). Only files known to hold a
    # value are rewritten under the lock, which is seconds.
    lake_root = brain_home() / "lake"
    candidates = [f for f in sorted(lake_root.rglob("*.jsonl"))
                  if any(old in f.read_bytes() for old, _ in pairs)]
    with write_conn() as c:  # held for the apply: recorder ticks wait briefly
        touched: dict[tuple[str, str], set[int]] = {}
        for f in candidates:
            n = _overwrite(f, pairs, apply)
            if n:
                report["lake_files"][str(f.relative_to(brain_home()))] = n
                m = _GEN_RE.match(f.name)
                if m:
                    touched.setdefault((f.parent.name, m["session"]), set()).add(int(m["gen"] or 1))

        for lane, session in touched:
            row = c.execute(
                "SELECT abs_path, gen, offset FROM files WHERE lane = ? AND session = ?", [lane, session]).fetchone()
            if not row:
                continue
            origin, gen, last_off = row
            op = Path(origin)
            if op.is_file():
                n = _overwrite(op, pairs, apply)
                if n:
                    report["origin_files"][origin.replace(str(Path.home()), "~")] = n
            if apply:
                lf = lake_file(lane, session, gen)
                new_sha = _hash_file(lf, last_off).hexdigest() if lf.exists() else None
                if op.is_file() and new_sha and _hash_file(op, last_off).hexdigest() == new_sha:
                    c.execute("UPDATE files SET prefix_sha256 = ? WHERE lane = ? AND session = ?",
                              [new_sha, lane, session])
                    report["prefix_updates"] += 1
                else:
                    report["prefix_mismatch"].append(f"{lane}/{session}")

        for v, m in pairs_str:
            rows = c.execute("SELECT id, text, EXISTS (SELECT 1 FROM fts_docsize d WHERE d.id = messages.id) "
                             "FROM messages WHERE instr(text, ?)", [v]).fetchall()
            report["messages"] += len(rows)
            for mid, text, indexed in rows if apply else ():
                if indexed:  # an external-content index must be told the old text to forget it
                    c.execute("INSERT INTO fts (fts, rowid, text) VALUES ('delete', ?, ?)", [mid, text])
                    c.execute("INSERT INTO fts (rowid, text) VALUES (?, ?)", [mid, text.replace(v, m)])
                c.execute("UPDATE messages SET text = ? WHERE id = ?", [text.replace(v, m), mid])
    if apply:
        manifest.append({"redacted_values": sorted(values), "lake_files": len(report["lake_files"]),
                         "origin_files": len(report["origin_files"]), "reason": reason,
                         "redacted_at": manifest.now_iso()})
    return report
