# brain v2 — floor round-trip tests: scanner visits, hook drain, citation contract.
"""Every test runs in an isolated BRAIN_HOME. The contract under test is P1's:
lake file byte-identical to origin prefix; citations verify with sed+shasum
semantics (span bytes re-hash); rewrite opens a new generation, old kept."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "sample_claude_code.jsonl"
SESSION = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_HOME", str(tmp_path / "brainhome"))
    origin_root = tmp_path / "projects" / "-Users-test"
    origin_root.mkdir(parents=True)
    origin = origin_root / f"{SESSION}.jsonl"
    shutil.copy(FIXTURE, origin)

    from brain_mcp.recorder import floor_db, paths

    paths.ensure_layout(["cc_transcript"])
    floor_db.init_db()
    with floor_db.write_conn() as c:
        c.execute(
            "UPDATE floor.lanes SET root_glob = ? WHERE lane = 'cc_transcript'",
            [str(origin_root / "**/*.jsonl")],
        )
    return {"origin": origin, "home": Path(os.environ["BRAIN_HOME"])}


def _lake(home) -> Path:
    return home["home"] / "lake" / "cc_transcript" / f"{SESSION}.jsonl"


def _scan():
    from brain_mcp.recorder.scanner import scan_tick

    return scan_tick(only_lane="cc_transcript")


class TestScannerVisits:
    def test_first_visit_byte_identity(self, home):
        census = _scan()
        assert census["cc_transcript"].get("first") == 1
        assert _lake(home).read_bytes() == home["origin"].read_bytes()

    def test_unchanged_then_append(self, home):
        _scan()
        assert _scan()["cc_transcript"].get("unchanged") == 1
        with open(home["origin"], "ab") as f:
            f.write(b'{"type":"user","message":{"role":"user","content":"appended line"},"timestamp":"2026-08-20T10:00:00Z"}\n')
        assert _scan()["cc_transcript"].get("append") == 1
        assert _lake(home).read_bytes() == home["origin"].read_bytes()

    def test_torn_trailing_line_waits(self, home):
        _scan()
        with open(home["origin"], "ab") as f:
            f.write(b'{"type":"user","torn": tr')  # no newline
        census = _scan()
        assert census["cc_transcript"].get("torn-wait") == 1
        # lake must NOT contain the torn bytes
        assert not _lake(home).read_bytes().endswith(b"tr")

    def test_rewrite_opens_new_generation(self, home):
        _scan()
        content = home["origin"].read_bytes()
        home["origin"].write_bytes(b'{"rewritten":"yes"}\n' + content[50:])
        census = _scan()
        assert census["cc_transcript"].get("rewrite") == 1
        g2 = home["home"] / "lake" / "cc_transcript" / f"{SESSION}.g2.jsonl"
        assert g2.exists(), "generation-2 lake file"
        assert _lake(home).exists(), "generation-1 KEPT (supersede, never delete)"

    def test_raw_lines_and_manifest_written(self, home):
        _scan()
        from brain_mcp.recorder.floor_db import read_conn

        with read_conn() as c:
            n = c.execute("SELECT count(*) FROM floor.raw_lines").fetchone()[0]
            nn = c.execute(
                "SELECT count(*) FROM floor.raw_lines WHERE captured_at IS NULL"
            ).fetchone()[0]
        assert n == len(FIXTURE.read_bytes().splitlines())
        assert nn == 0, "captured_at NOT NULL, ever"
        manifest = home["home"] / "manifest" / "manifest.jsonl"
        entries = [json.loads(l) for l in manifest.read_text().splitlines()]
        assert entries and all(e["v"] == 1 for e in entries)
        assert entries[0]["chunk_sha256"]


class TestCitationContract:
    def test_sed_shasum_verifies_and_survives_append(self, home):
        _scan()
        lf = _lake(home)
        lines = lf.read_bytes().splitlines(keepends=True)
        a, b = 1, min(2, len(lines))
        span = b"".join(lines[a - 1:b])
        cite_sha = hashlib.sha256(span).hexdigest()
        out = subprocess.run(
            f"sed -n '{a},{b}p' '{lf}' | shasum -a 256",
            shell=True, capture_output=True, text=True,
        ).stdout.split()[0]
        assert out == cite_sha, "citation verifies with sed+shasum, no database"
        with open(home["origin"], "ab") as f:
            f.write(b'{"more":"data"}\n')
        _scan()
        out2 = subprocess.run(
            f"sed -n '{a},{b}p' '{lf}' | shasum -a 256",
            shell=True, capture_output=True, text=True,
        ).stdout.split()[0]
        assert out2 == cite_sha, "span-sha stable under append"


class TestHookDrain:
    def _spool(self, home) -> Path:
        return home["home"] / "spool" / "cc_transcript"

    def test_delta_applies_then_snapshot_dedups(self, home):
        lines = FIXTURE.read_bytes().splitlines(keepends=True)
        cut = len(lines) // 2
        sp = self._spool(home)
        # hook ships lines 1..cut as the first delta
        (sp / f"{SESSION}.turn-0-{cut}.jsonl").write_bytes(b"".join(lines[:cut]))
        from brain_mcp.recorder.drain import drain_tick

        census = drain_tick()
        assert census.get("applied_delta") == 1
        assert not list(sp.glob("*.jsonl")), "confirm-then-delete drained the spool"
        # second delta extends to the end
        (sp / f"{SESSION}.turn-{cut}-{len(lines)}.jsonl").write_bytes(b"".join(lines[cut:]))
        assert drain_tick().get("applied_delta") == 1
        assert _lake(home).read_bytes() == b"".join(lines)
        # final snapshot arrives — entirely known content
        (sp / f"{SESSION}.jsonl").write_bytes(b"".join(lines))
        assert drain_tick().get("discarded_snapshot_known") == 1

    def test_gap_defers_until_scanner_catches_up(self, home):
        lines = FIXTURE.read_bytes().splitlines(keepends=True)
        sp = self._spool(home)
        # a delta starting at line 5 arrives before anything else (gap)
        (sp / f"{SESSION}.turn-5-{len(lines)}.jsonl").write_bytes(b"".join(lines[5:]))
        from brain_mcp.recorder.drain import drain_tick

        assert drain_tick().get("deferred_gap") == 1
        assert list(sp.glob("*.jsonl")), "gap artifact stays in spool"
        _scan()  # scanner ingests the full origin
        assert drain_tick().get("discarded_dup") == 1
        assert not list(sp.glob("*.jsonl"))

    def test_hook_and_scanner_share_one_identity(self, home):
        """The bug this test exists for: drain and scanner must converge on ONE
        file_id per session or the floor double-ingests."""
        lines = FIXTURE.read_bytes().splitlines(keepends=True)
        cut = len(lines) // 2
        (self._spool(home) / f"{SESSION}.turn-0-{cut}.jsonl").write_bytes(b"".join(lines[:cut]))
        from brain_mcp.recorder.drain import drain_tick
        from brain_mcp.recorder.floor_db import read_conn

        drain_tick()
        _scan()  # scanner sees the full origin; must CONTINUE, not restart
        with read_conn() as c:
            fids = c.execute("SELECT count(DISTINCT file_id) FROM floor.raw_lines").fetchone()[0]
            n = c.execute("SELECT count(*) FROM floor.raw_lines WHERE witness_gen=1").fetchone()[0]
        assert fids == 1, "one identity per session across hook+scanner"
        assert n == len(lines), "no double-ingest"
        assert _lake(home).read_bytes() == b"".join(lines)


class TestDuplicateSessionFiles:
    def test_stub_with_same_session_does_not_spawn_generations(self, home):
        """Regression (Nov 2026): a worktree stub sharing the session id made the
        scanner alternate between the two origins, opening a full-copy generation
        every 60s tick (9,015 generations, 89 GB lake, 95 GB DuckDB)."""
        stub_dir = home["origin"].parent / "worktree-stub"
        stub_dir.mkdir()
        (stub_dir / f"{SESSION}.jsonl").write_bytes(b'{"type":"bridge-session"}\n')
        for _ in range(4):
            census = _scan()
            assert "rewrite" not in census["cc_transcript"]
        lake_dir = home["home"] / "lake" / "cc_transcript"
        assert sorted(p.name for p in lake_dir.iterdir()) == [f"{SESSION}.jsonl"]
        assert _lake(home).read_bytes() == home["origin"].read_bytes(), "largest origin wins"


class TestDerivedRefresh:
    def test_incremental_refresh_picks_up_appends(self, home):
        from brain_mcp.recorder import derived

        _scan()
        first = derived.refresh(rebuild_fts=False)
        assert derived.refresh(rebuild_fts=False)["new_messages"] == 0, "idempotent"
        with open(home["origin"], "ab") as f:
            f.write(b'{"type":"user","message":{"role":"user","content":"incremental probe"},'
                    b'"timestamp":"2026-12-01T10:00:00Z"}\n')
        _scan()
        r = derived.refresh(rebuild_fts=False)
        assert r["new_messages"] == 1
        assert r["total"] == first["total"] + 1


class TestFtsDebounce:
    def test_rebuild_is_debounced_and_tail_stays_searchable(self, home, monkeypatch):
        from brain_mcp.recorder import derived

        monkeypatch.setenv("BRAIN_FTS_MIN_INTERVAL", "600")
        _scan()
        assert derived.refresh()["fts_rebuilt"] is True, "first build happens at once"
        with open(home["origin"], "ab") as f:
            f.write(b'{"type":"user","message":{"role":"user","content":"zebracorn tailprobe"},'
                    b'"timestamp":"2026-12-01T10:00:00Z"}\n')
        _scan()
        r = derived.refresh()
        assert r["new_messages"] == 1 and r["fts_rebuilt"] is False, "inside the interval: no rebuild"
        hits = derived.search_fts("zebracorn tailprobe")
        assert len(hits) == 1 and "zebracorn" in hits[0]["text"], "unindexed tail still found"
        assert derived.search_fts("zebracorn nosuchterm") == [], "every term must match"

        monkeypatch.setenv("BRAIN_FTS_MIN_INTERVAL", "0")
        assert derived.refresh()["fts_rebuilt"] is True, "interval elapsed + pending rows: rebuild"
        assert derived.refresh()["fts_rebuilt"] is False, "nothing pending: no rebuild"
        hits = derived.search_fts("zebracorn")
        assert len(hits) == 1, "indexed now, and not duplicated by the tail scan"


class TestSubagentTranscripts:
    def test_subagent_file_is_ingested_and_searchable(self, home):
        from brain_mcp.recorder import derived, api

        parent = home["origin"].parent / SESSION / "subagents"
        parent.mkdir(parents=True)
        sub = parent / "agent-a1b2c3d4e5f6.jsonl"
        sub.write_bytes(
            b'{"isSidechain":true,"agentId":"a1b2c3d4e5f6","type":"user","message":{"role":"user",'
            b'"content":"research the quokkafern supply chain"},"timestamp":"2026-12-01T10:00:00Z"}\n')
        wf = parent / "workflows" / "wf_9f8e7d6c-1a2"
        wf.mkdir(parents=True)
        (wf / "agent-0011aabb.jsonl").write_bytes(sub.read_bytes())
        census = _scan()["cc_transcript"]
        assert census.get("first") == 3 and "skipped_no_session_id" not in census
        assert (home["home"] / "lake" / "cc_transcript" /
                f"{SESSION}_wf_9f8e7d6c-1a2_agent-0011aabb.jsonl").exists()
        lake = home["home"] / "lake" / "cc_transcript" / f"{SESSION}_agent-a1b2c3d4e5f6.jsonl"
        assert lake.read_bytes() == sub.read_bytes()
        derived.refresh()
        hits = api.search("quokkafern")["hits"]
        assert len(hits) == 2
        c = hits[0]["citation"]
        assert c["agent"] == "claude-code-subagent" and c["sha256"], "citation resolves to the lake"
