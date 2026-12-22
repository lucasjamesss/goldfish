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


    def test_message_fields_come_through_the_single_parse_views(self, home):
        """The dialect views read every field from one json_extract call per line."""
        from brain_mcp.recorder import derived, floor_db

        with open(home["origin"], "ab") as f:
            # tool-result-only user turn: no text, so it is not a message
            f.write(b'{"type":"user","message":{"role":"user","content":[{"type":"tool_result",'
                    b'"content":"' + b"x" * 5000 + b'"}]},"timestamp":"2026-12-01T10:00:00Z"}\n')
            f.write(b'{"type":"assistant","isSidechain":true,"message":{"role":"assistant",'
                    b'"model":"probe-model","content":[{"type":"text","text":"sidechain probe"}]},'
                    b'"timestamp":"2026-12-01T10:00:01Z"}\n')
        _scan()
        derived.refresh(rebuild_fts=False)
        with floor_db.read_conn() as c:
            rows = c.execute("SELECT agent, role, model, text FROM derived.messages "
                             "ORDER BY line_no").fetchall()
        assert len(rows) == 4, "three fixture turns plus the sidechain reply; tool result dropped"
        assert rows[1][1:3] == ("assistant", "claude-sonnet-4-20250514")
        assert rows[0][3].startswith("Can you explain how async/await works")
        assert rows[3] == ("claude-code-subagent", "assistant", "probe-model", "sidechain probe")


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


class TestCodexAndMigration:
    CODEX_SESSION = "019a48d3-4aaf-7ae0-a39d-bbe3e32f3c2e"

    def _codex_home(self, home):
        from brain_mcp.recorder import floor_db, paths

        root = home["origin"].parent.parent / "codex" / "2026" / "12" / "01"
        root.mkdir(parents=True)
        rollout = root / f"rollout-2026-12-01T10-00-00-{self.CODEX_SESSION}.jsonl"
        lines = [
            {"timestamp": "2026-12-01T10:00:00Z", "type": "session_meta", "payload": {"id": self.CODEX_SESSION}},
            {"timestamp": "2026-12-01T10:00:01Z", "type": "response_item",
             "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "codex wombatprobe question"}]}},
            {"timestamp": "2026-12-01T10:00:02Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant",
                         "content": [{"type": "output_text", "text": "codex wombatprobe answer"}]}},
        ]
        rollout.write_text("".join(json.dumps(x) + "\n" for x in lines))
        paths.ensure_layout(["codex_rollout"])
        with floor_db.write_conn() as c:
            c.execute("UPDATE floor.lanes SET root_glob = ? WHERE lane = 'codex_rollout'",
                      [str(root.parent.parent.parent / "**/*.jsonl")])
        from brain_mcp.recorder.scanner import scan_tick
        scan_tick(only_lane="codex_rollout")

    def test_codex_messages_get_ids_and_text(self, home):
        from brain_mcp.recorder import derived, floor_db

        self._codex_home(home)
        derived.refresh(rebuild_fts=False)
        with floor_db.read_conn() as c:
            rows = c.execute("SELECT msg_id, agent, role, text FROM derived.messages "
                             "WHERE agent = 'codex' ORDER BY line_no").fetchall()
            cols = [r[0] for r in c.execute(
                "SELECT column_name FROM duckdb_columns() WHERE schema_name = 'derived' "
                "AND table_name = 'messages'").fetchall()]
        assert [r[2:] for r in rows] == [("user", "codex wombatprobe question"),
                                         ("assistant", "codex wombatprobe answer")]
        assert all(r[0].startswith(f"codex:{self.CODEX_SESSION}:") and r[1] == "codex" for r in rows)
        assert tuple(cols) == derived.MESSAGE_COLUMNS, "no stray union columns"

    def test_old_table_is_migrated_and_backfilled(self, home):
        """A table built by the old derivation (stray columns, no Codex rows, no
        version) loses the stray columns and gets a full pass that adds the rows."""
        from brain_mcp.recorder import derived, floor_db

        _scan()
        self._codex_home(home)
        derived.refresh(rebuild_fts=False)
        with floor_db.write_conn() as c:
            c.execute("DELETE FROM derived.messages WHERE agent = 'codex'")
            c.execute('ALTER TABLE derived.messages ADD COLUMN "\'codex\'" VARCHAR')
            c.execute("DELETE FROM derived.version")
        r = derived.refresh(rebuild_fts=False)
        assert r["full_pass"] is True and r["new_messages"] == 2
        assert "full_pass" not in derived.refresh(rebuild_fts=False), "only once"
        with floor_db.read_conn() as c:
            cols = [x[0] for x in c.execute(
                "SELECT column_name FROM duckdb_columns() WHERE schema_name = 'derived' "
                "AND table_name = 'messages'").fetchall()]
        assert tuple(cols) == derived.MESSAGE_COLUMNS

    def test_tiny_slices_give_the_same_messages(self, home, monkeypatch):
        from brain_mcp.recorder import derived, floor_db

        _scan()
        self._codex_home(home)
        monkeypatch.setattr(derived, "_slice_bytes", lambda: 1)  # one line per slice
        r = derived.refresh(rebuild_fts=True)
        with floor_db.read_conn() as c:
            n = c.execute("SELECT count(*), count(DISTINCT msg_id) FROM derived.messages").fetchone()
        assert r["new_messages"] == n[0] == n[1] == 5, "3 fixture turns + 2 codex, no duplicates"


class TestSliceSplitting:
    def test_out_of_memory_splits_down_to_single_lines(self):
        import duckdb
        from brain_mcp.recorder import derived

        done = []

        class Conn:
            def execute(self, sql, args):
                ranges = [tuple(args[i:i + 4]) for i in range(0, len(args), 4)]
                lines = sum(hi - lo + 1 for _, _, lo, hi in ranges)
                if lines > 2 or any(lo <= 7 <= hi for _, _, lo, hi in ranges):
                    raise duckdb.OutOfMemoryException("too big")
                done.extend(ranges)

        skipped = []
        derived._insert_slice(Conn(), "{cond}", [], [("f", 1, 1, 10), ("g", 1, 1, 2)], skipped)
        covered = sorted((f, n) for f, _, lo, hi in done for n in range(lo, hi + 1))
        assert covered == [("f", n) for n in range(1, 11) if n != 7] + [("g", 1), ("g", 2)]
        assert skipped == [{"file_id": "f", "witness_gen": 1, "line_no": 7}]


class TestTickOnlyTouchesWhatChanged:
    """A tick over unchanged transcripts must not open the database once per file,
    and a refresh must parse only rows it has not parsed before."""

    def _tick(self, monkeypatch, projects):
        from brain_mcp.recorder import scanner
        monkeypatch.setattr(scanner, "_lanes", lambda: [
            {"lane": "cc_transcript", "agent": "cc", "mode": "hook", "root_glob": f"{projects}/**/*.jsonl"}])
        return scanner.scan_tick()

    def test_unchanged_files_do_not_open_the_database(self, home, monkeypatch, tmp_path):
        import uuid
        from brain_mcp.recorder import visit
        projects = tmp_path / "other-projects"
        projects.mkdir()
        files = [projects / f"{uuid.uuid4()}.jsonl" for _ in range(5)]
        for f in files:
            f.write_text('{"type":"user","message":{"role":"user","content":"hello there"},"timestamp":"2026-01-01T00:00:00Z"}\n')
        assert self._tick(monkeypatch, projects)["cc_transcript"] == {"first": 5}
        opened = []
        real = visit.write_conn
        monkeypatch.setattr(visit, "write_conn", lambda *a: opened.append(1) or real(*a))
        assert self._tick(monkeypatch, projects)["cc_transcript"] == {"unchanged": 5}
        assert opened == []
        with files[0].open("a") as fh:
            fh.write('{"type":"user","message":{"role":"user","content":"one more"},"timestamp":"2026-01-01T00:01:00Z"}\n')
        assert self._tick(monkeypatch, projects)["cc_transcript"] == {"unchanged": 4, "append": 1}

    def test_refresh_takes_late_rows_of_any_age(self, home):
        """Rows captured days before the newest message (a delayed spool file) were outside
        the old one-day window and never became messages."""
        from brain_mcp.recorder import derived
        from brain_mcp.recorder.visit import ingest_chunk

        def add(session, captured, line_no=0, offset=0):
            line = ('{"type":"user","message":{"role":"user","content":"from %s %d"}}\n' % (session, line_no)).encode()
            ingest_chunk(lane="cc_transcript", agent="cc", session=session, origin_path="x", chunk=line, gen=1,
                         base_offset=offset, base_line_no=line_no, captured_at=captured, source="scan")
            return offset + len(line)

        end = add("new", "2026-12-20T00:00:00+00:00")
        assert derived.refresh(rebuild_fts=False)["new_messages"] == 1
        add("old", "2026-12-01T00:00:00+00:00")
        add("new", "2026-12-20T00:01:00+00:00", 1, end)
        assert derived.refresh(rebuild_fts=False)["new_messages"] == 2
        assert derived.refresh(rebuild_fts=False)["new_messages"] == 0
