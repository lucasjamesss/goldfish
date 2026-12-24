"""One copy on disk instead of two.

While an agent keeps a transcript, the lake holds the same bytes again. On an APFS disk the lake
file can be a clone of the original: its own file, which nothing done to the original can change,
but sharing the disk blocks. When the agent deletes its file, the lake keeps the only copy.

A lake file is replaced only by a clone that has just been read back and hashes to what the lake
is known to hold. Elsewhere (Linux, another disk) cloning fails and nothing changes.
"""

from __future__ import annotations

import ctypes
import os
import sys
import time

from . import store
from .paths import lake_file
from .visit import _hash_file

SETTLED = 24 * 3600   # seconds without a change before a transcript counts as finished
PER_TICK = 40


def _clone(src: str, dst: str) -> bool:
    if sys.platform != "darwin":
        return False
    return ctypes.CDLL(None).clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0


def share_tick() -> dict:
    """Turn up to PER_TICK finished lake files into clones of their originals."""
    with store.read_conn() as c:
        rows = c.execute("SELECT lane, session, gen, offset, prefix_sha256, abs_path FROM files "
                         "WHERE NOT shared AND abs_path NOT LIKE 'spool://%'").fetchall()
    done, freed = [], 0
    for lane, session, gen, size, sha, origin in rows:
        if len(done) == PER_TICK:
            break
        lake = lake_file(lane, session, gen)
        try:
            st, held = os.stat(origin), os.stat(lake)
        except OSError:
            continue  # the agent has deleted it (then the lake holds the only copy), or the lake file is gone
        if st.st_size != size or time.time() - st.st_mtime < SETTLED or held.st_size != size:
            continue
        new = lake.with_name("." + lake.name + ".clone")
        new.unlink(missing_ok=True)
        if not _clone(origin, str(new)):
            break
        if _hash_file(new, size).hexdigest() == sha:
            os.chmod(new, 0o600)
            os.replace(new, lake)
            freed += size
        else:
            new.unlink()
        done.append((lane, session))
    if done:
        with store.write_conn() as c:
            c.executemany("UPDATE files SET shared = 1 WHERE lane = ? AND session = ?", done)
    return {"files": len(done), "bytes_now_shared": freed} if done else {}
