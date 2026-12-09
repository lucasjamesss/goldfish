"""goldfish over a real, temporary brain-mcp floor.

Records one Claude Code transcript (brain-mcp's own test fixture) into a throwaway
BRAIN_HOME, then reads it back through goldfish's tools.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

FIXTURE = Path(__file__).resolve().parents[1] / "packages/brain/tests/fixtures/sample_claude_code.jsonl"
SESSION = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@pytest.fixture
def recorded(server, tmp_path):
    from brain_mcp.recorder import derived, floor_db, paths
    from brain_mcp.recorder.scanner import scan_tick

    origin = tmp_path / "projects" / "-Users-test"
    origin.mkdir(parents=True)
    shutil.copy(FIXTURE, origin / f"{SESSION}.jsonl")
    paths.ensure_layout(["cc_transcript"])
    floor_db.init_db()
    with floor_db.write_conn() as c:
        c.execute("UPDATE floor.lanes SET root_glob = ? WHERE lane = 'cc_transcript'", [str(origin / "**/*.jsonl")])
        # The other lanes point at real home folders (~/.codex, ~/.pi); keep the test hermetic.
        c.execute("UPDATE floor.lanes SET enabled = false WHERE lane <> 'cc_transcript'")
    scan_tick(only_lane="cc_transcript")
    derived.refresh()
    return server


def test_search_returns_cited_hits(recorded):
    result = recorded.goldfish_search("asyncio gather")
    assert result["abstained"] is False
    hit = result["hits"][0]
    assert "gather" in hit["excerpt"]
    citation = hit["citation"]
    assert citation["file"] == f"lake/cc_transcript/{SESSION}.jsonl"
    assert len(citation["sha256"]) == 64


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
