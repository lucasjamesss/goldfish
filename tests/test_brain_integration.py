"""goldfish over a real, temporary brain-mcp floor.

Records one Claude Code transcript (brain-mcp's own test fixture) into a throwaway
BRAIN_HOME, then reads it back through goldfish's tools.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest

FIXTURE = Path(__file__).resolve().parents[1] / "packages/brain/tests/fixtures/sample_claude_code.jsonl"
SESSION = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@pytest.fixture
def recorded(server, tmp_path):
    from brain_mcp.recorder import paths, store
    from brain_mcp.recorder.scanner import scan_tick

    origin = tmp_path / "projects" / "-Users-test"
    origin.mkdir(parents=True)
    shutil.copy(FIXTURE, origin / f"{SESSION}.jsonl")
    paths.ensure_layout(["cc_transcript"])
    store.init_db()
    with store.write_conn() as c:
        c.execute("UPDATE lanes SET root_glob = ? WHERE lane = 'cc_transcript'", [str(origin / "**/*.jsonl")])
        # The other lanes point at real home folders (~/.codex, ~/.pi); keep the test hermetic.
        c.execute("UPDATE lanes SET enabled = 0 WHERE lane <> 'cc_transcript'")
    scan_tick(only_lane="cc_transcript")
    return server


def test_search_returns_cited_hits(recorded):
    result = recorded.goldfish_search("asyncio gather")
    assert result["abstained"] is False
    hit = result["hits"][0]
    assert "gather" in hit["excerpt"]
    assert hit["file"] == f"lake/cc_transcript/{SESSION}.jsonl" and hit["by"].startswith("claude-code ")
    line = FIXTURE.read_bytes().splitlines(keepends=True)[hit["line"] - 1]
    assert hit["sha256"] == hashlib.sha256(line).hexdigest()


def test_read_returns_the_cited_message_in_full(recorded):
    hit = recorded.goldfish_search("asyncio gather")["hits"][0]
    messages = recorded.goldfish_read(hit["file"], hit["line"], around=1)["messages"]
    assert next(m for m in messages if m["line"] == hit["line"])["ts"] == hit["ts"]
    assert len(messages) > 1


def test_search_abstains_when_nothing_matches(recorded):
    result = recorded.goldfish_search("xylophonequartz")
    assert result["abstained"] is True
    assert result["hits"] == []


def test_reflect_only_quotes_the_user(recorded):
    result = recorded.goldfish_reflect(focus="asyncio")
    assert result["queries_with_hits"] == 1
    roles = {hit["citation"]["role"] for hit in result["results"][0]["hits"]}
    assert roles == {"user"}


def test_status_reports_the_recorded_lane(recorded):
    brain = recorded.goldfish_status()["brain"]
    assert "error" not in brain
    lane = next(entry for entry in brain["lanes"] if entry["lane"] == "cc_transcript")
    assert lane["verdict"] == "fresh"
