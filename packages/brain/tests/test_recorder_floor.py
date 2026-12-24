# brain v2 — floor round-trip tests: scanner visits, hook drain, citation contract.
"""Every test runs in an isolated BRAIN_HOME. The contract under test is P1's:
lake file byte-identical to origin prefix; citations verify with sed+shasum
semantics (span bytes re-hash); rewrite opens a new generation, old kept."""

import hashlib
import json
import os
import shutil
import subprocess
import uuid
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

    from brain_mcp.recorder import paths, store

    paths.ensure_layout(["cc_transcript"])
    store.init_db()
    with store.write_conn() as c:
        c.execute(
            "UPDATE lanes SET root_glob = ? WHERE lane = 'cc_transcript'",
            [str(origin_root / "**/*.jsonl")],
        )
    return {"origin": origin, "home": Path(os.environ["BRAIN_HOME"])}


def _lake(home) -> Path:
    return home["home"] / "lake" / "cc_transcript" / f"{SESSION}.jsonl"


def _rows(sql: str, *args) -> list:
    from brain_mcp.recorder.store import read_conn

    with read_conn() as c:
        return c.execute(sql, args).fetchall()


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

    def test_state_and_manifest_written(self, home):
        _scan()
        data = FIXTURE.read_bytes()
        assert _rows("SELECT gen, offset, line_no, prefix_sha256 FROM files") == [
            (1, len(data), len(data.splitlines()), hashlib.sha256(data).hexdigest())]
        assert _rows("SELECT count(*) FROM messages WHERE captured_at IS NULL") == [(0,)]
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

        drain_tick()
        assert _rows("SELECT abs_path FROM files")[0][0].startswith("spool://")
        _scan()  # scanner sees the full origin; must CONTINUE, not restart
        assert _rows("SELECT gen, line_no, abs_path FROM files") == [(1, len(lines), str(home["origin"]))], \
            "one identity per session across hook+scanner, and the real path replaces the spool's"
        assert _rows("SELECT count(*), count(DISTINCT line_no) FROM messages") == [(3, 3)], "no double-ingest"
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


def _line(role, content, minute=0, **extra) -> bytes:
    return (json.dumps({"type": role, "message": {"role": role, "content": content},
                        "timestamp": f"2026-12-01T10:{minute:02d}:00Z", **extra}) + "\n").encode()


def _append(home, *lines: bytes):
    with open(home["origin"], "ab") as f:
        f.writelines(lines)
    _scan()


class TestIndexing:
    def test_an_appended_message_is_searchable_after_the_same_tick(self, home):
        from brain_mcp.recorder import store

        _scan()
        _append(home, _line("user", "zebracorn tailprobe"))
        assert [h["text"] for h in store.search("zebracorn")] == ["zebracorn tailprobe"]
        assert store.search("nosuchterm") == []

    def test_message_fields(self, home):
        _append(home,
                # tool-result-only user turn: no text, so it is not a message
                _line("user", [{"type": "tool_result", "content": "x" * 5000}]),
                _line("assistant", [{"type": "text", "text": "sidechain probe"}], isSidechain=True))
        rows = _rows("SELECT agent, role, model, text, event_time FROM messages ORDER BY line_no")
        assert len(rows) == 4, "three fixture turns plus the sidechain reply; tool result dropped"
        assert rows[1][1:3] == ("assistant", "claude-sonnet-4-20250514")
        assert rows[0][3].startswith("Can you explain how async/await works")
        assert rows[3] == ("claude-code-subagent", "assistant", None, "sidechain probe", "2026-12-01T10:00:00.000+00:00")

    def test_a_searcher_does_not_wait_for_a_writer(self, home):
        import time
        from brain_mcp.recorder import store

        _append(home, _line("user", "zebracorn"))
        with store.write_conn() as c:
            c.execute("UPDATE files SET line_no = line_no")  # the write lock is held from here
            t = time.monotonic()
            assert len(store.search("zebracorn")) == 1
            assert time.monotonic() - t < 1

    @pytest.mark.parametrize("text,kept", [
        ("[external_agent_tool_result] zebracorn", None),
        ("<observed_from_primary_session>\n<what_happened>zebracorn</what_happened>", None),
        ("Base directory for this skill: /x\n\nzebracorn", None),
        ("<system-reminder>zebracorn</system-reminder>", None),
        ("[Request interrupted by user]", None),
        ("<system-reminder>be brief</system-reminder>\nBase directory for this skill: /x\n\nzebracorn", None),
        ("<system-reminder>be brief</system-reminder>\nwhere is the zebracorn?", "where is the zebracorn?"),
        ("<command-name>/x</command-name>\n<command-args>find the zebracorn</command-args>", "find the zebracorn"),
        ("# Context from my IDE setup:\n## Open tabs: a.py\n\n## My request for Codex:\nfix zebracorn", "fix zebracorn"),
    ])
    def test_only_what_the_person_wrote_is_indexed(self, home, text, kept):
        _append(home, _line("user", text))
        assert [r[0] for r in _rows("SELECT text FROM messages ORDER BY line_no")][3:] == ([kept] if kept else [])
        assert _lake(home).read_bytes() == home["origin"].read_bytes(), "the lake keeps every byte"

    @pytest.mark.parametrize("text,kept", [
        ("<observation>\n<type>discovery</type>\n<title>zebracorn</title>\n</observation>", False),
        ("```xml\n<summary>\n<request>zebracorn</request>\n</summary>\n```", False),
        ('{"risk_level":"low","outcome":"allow","rationale":"zebracorn"}', False),
        ("Use <summary>zebracorn</summary> inside <details>.", True),
        ("<summary>zebracorn</summary> goes first in the block.", True),
    ])
    def test_replies_written_for_a_machine_are_not_indexed(self, home, text, kept):
        _append(home, _line("assistant", text))
        assert len(_rows("SELECT text FROM messages")) == 3 + kept

    def test_a_repeated_text_is_found_once_where_it_was_first_said(self, home):
        from brain_mcp.recorder import store

        _append(home, _line("assistant", "The zebracorn lives in Perth.", 1),
                _line("assistant", "the zebracorn  lives in Perth.", 2),
                _line("assistant", "The zebracorn lives in Perth. Yes.", 3))
        hits = store.search("zebracorn")
        assert [h["event_time"][14:16] for h in hits] == ["01"], "same words, then nearly the same words"
        assert _rows("SELECT count(*) FROM messages WHERE text LIKE '%zebracorn%'") == [(3,)], "all rows are kept"

    def test_ranking(self, home):
        """All of the words close together beat some of them, or all of them far apart."""
        from brain_mcp.recorder import store

        _append(home, _line("assistant", "zebracorn " * 5, 1),
                _line("assistant", "The zebracorn is here." + " filler" * 300 + " It has a deadline.", 2),
                _line("assistant", "The zebracorn deadline is Friday." + " other" * 300, 3))
        assert [h["event_time"][14:16] for h in store.search("what is the zebracorn deadline?")][0] == "03"

    def test_rebuild_from_the_lake_gives_the_same_index(self, home):
        """The index is a cache: what the ticks built and what the lake rebuilds are equal."""
        from brain_mcp.recorder import store

        _append(home, _line("user", "zebracorn one"))
        _append(home, _line("user", "zebracorn two \ud800"))
        home["origin"].write_bytes(_line("user", "rewritten"))  # a second generation
        _scan()
        tables = ("SELECT * FROM lanes", "SELECT * FROM files", "SELECT session_id, gen, line_no, agent, role, model, event_time, captured_at, "
                  "text, hash FROM messages ORDER BY gen, line_no", "SELECT count(*) FROM fts_docsize")
        before = [_rows(t) for t in tables]
        assert store.rebuild() == {"rebuilt_from_files": 2, "messages": 6}
        assert [_rows(t) for t in tables] == before
        assert _scan()["cc_transcript"] == {"unchanged": 1}


class TestSubagentTranscripts:
    def test_subagent_file_is_ingested_and_searchable(self, home):
        from brain_mcp.recorder import api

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
        assert _rows("SELECT count(*) FROM messages WHERE text LIKE '%quokkafern%'") == [(2,)]
        hits = api.search("quokkafern")["hits"]
        assert len(hits) == 1, "two agents were given the same brief: it is shown once"
        c = hits[0]["citation"]
        assert c["agent"] == "claude-code-subagent" and c["sha256"], "citation resolves to the lake"


class TestOtherAgents:
    def _record(self, home, lane, name, lines):
        from brain_mcp.recorder import paths, store
        from brain_mcp.recorder.scanner import scan_tick

        root = home["home"].parent / lane
        root.mkdir()
        (root / name).write_text("".join(json.dumps(x) + "\n" for x in lines))
        paths.ensure_layout([lane])
        with store.write_conn() as c:
            c.execute("UPDATE lanes SET root_glob = ? WHERE lane = ?", [str(root / "*.jsonl"), lane])
        scan_tick(only_lane=lane)
        return root / name

    def test_codex(self, home):
        def message(role, kind, text):
            return {"timestamp": "2026-12-01T10:00:01Z", "type": "response_item",
                    "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}}

        self._record(home, "codex_rollout", f"rollout-2026-12-01T10-00-00-{SESSION}.jsonl", [
            {"timestamp": "2026-12-01T10:00:00Z", "type": "session_meta", "payload": {"id": SESSION}},
            {"type": "response_item", "payload": {"type": "function_call", "role": "assistant", "content": "x"}},
            message("developer", "input_text", "rules"), message("user", "input_text", "wombatprobe question"),
            message("assistant", "output_text", "wombatprobe answer")])
        assert _rows("SELECT agent, role, text FROM messages ORDER BY line_no") == [
            ("codex", "user", "wombatprobe question"), ("codex", "assistant", "wombatprobe answer")]

    def test_pi_messages_inherit_the_model_across_ticks(self, home):
        def message(role, text):
            return {"type": "message", "message": {"role": role, "content": [{"type": "text", "text": text}]}}

        f = self._record(home, "pi_session", f"{SESSION}.jsonl", [
            {"type": "model_change", "modelId": "m-1"}, message("user", "hi"), message("assistant", "hello")])
        with open(f, "a") as fh:
            fh.write(json.dumps(message("assistant", "again")) + "\n")
        from brain_mcp.recorder.scanner import scan_tick
        scan_tick(only_lane="pi_session")
        assert _rows("SELECT model, text FROM messages ORDER BY line_no") == [
            ("m-1", "hi"), ("m-1", "hello"), ("m-1", "again")]


class TestTick:
    def test_unchanged_files_do_not_open_the_index_one_by_one(self, home, monkeypatch):
        from brain_mcp.recorder import store

        _scan()
        opened = []
        real = store.sqlite3.connect
        monkeypatch.setattr(store.sqlite3, "connect", lambda *a, **k: opened.append(1) or real(*a, **k))
        for _ in range(5):  # five more transcripts, then a tick in which nothing changed
            shutil.copy(home["origin"], home["origin"].with_name(f"{uuid.uuid4()}.jsonl"))
        assert _scan()["cc_transcript"] == {"unchanged": 1, "first": 5}
        opened.clear()
        assert _scan()["cc_transcript"] == {"unchanged": 6}
        assert len(opened) == 2, "the lanes, then every known size"

    def test_record_builds_a_missing_index_from_the_lake(self, home, monkeypatch, capsys):
        from brain_mcp.recorder import cli, scanner, store
        from brain_mcp.recorder.paths import db_path

        _append(home, _line("user", "zebracorn"))
        db_path().unlink()
        monkeypatch.setattr(scanner, "_lanes", lambda: [])
        assert cli.main(["record"]) == 0
        assert json.loads(capsys.readouterr().out)["index"] == {"rebuilt_from_files": 1, "messages": 4}
        assert len(store.search("zebracorn")) == 1


class TestRead:
    def test_a_cited_message_and_its_neighbours(self, home):
        from brain_mcp.recorder import api

        _append(home, _line("user", "first zebracorn"), _line("assistant", "y" * 50), _line("user", "last"))
        c = api.search("zebracorn")["hits"][0]["citation"]
        got = api.read_messages(c["file"], c["lines"][0], around=1, chars=20)["messages"]
        assert [m["text"] for m in got[1:]] == ["first zebracorn", "y" * 20 + " …"]
        assert len(got) == 3 and "error" in api.read_messages(c["file"], 999)


class TestShare:
    def _old(self, home):
        os.utime(home["origin"], (1, 1))

    def test_a_finished_lake_file_becomes_a_clone_and_survives_its_original(self, home, monkeypatch):
        from brain_mcp.recorder import share

        _scan()
        before, inode = _lake(home).read_bytes(), _lake(home).stat().st_ino
        assert share.share_tick() == {}, "changed less than a day ago"
        self._old(home)
        if not share._clone(str(home["origin"]), str(home["home"] / "probe")):
            pytest.skip("this disk cannot clone files")
        assert share.share_tick() == {"files": 1, "bytes_now_shared": len(before)}
        assert _lake(home).stat().st_ino != inode and _lake(home).stat().st_mode & 0o777 == 0o600
        assert share.share_tick() == {}, "only once"
        with open(home["origin"], "r+b") as f:
            f.write(b"XXXX")  # the original is changed in place, then deleted
        assert _lake(home).read_bytes() == before
        home["origin"].unlink()
        assert _lake(home).read_bytes() == before

    def test_a_missing_lake_file_does_not_stop_the_tick(self, home):
        from brain_mcp.recorder import share

        _scan()
        self._old(home)
        _lake(home).unlink()
        assert share.share_tick() == {}

    def test_a_transcript_that_grows_again_is_recorded_as_before(self, home):
        from brain_mcp.recorder import share

        _scan()
        self._old(home)
        share.share_tick()
        _append(home, _line("user", "zebracorn"))
        assert _lake(home).read_bytes() == home["origin"].read_bytes()
        assert _rows("SELECT shared FROM files") == [(0,)]

    def test_a_different_original_is_never_taken(self, home, monkeypatch):
        """Same size, other bytes: the scanner sees no change, and the lake must keep what it holds."""
        from brain_mcp.recorder import share

        _scan()
        before = _lake(home).read_bytes()
        home["origin"].write_bytes(before.replace(b"async", b"ASYNC"))
        self._old(home)
        share.share_tick()
        assert _lake(home).read_bytes() == before
        assert not list(_lake(home).parent.glob(".*")), "no leftover"
