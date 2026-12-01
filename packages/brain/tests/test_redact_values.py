# brain v2 — value-level redaction must hide the secret everywhere AND leave the
# recorder's append-only invariants intact (no spurious "rewrite" afterwards).
import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "sample_claude_code.jsonl"
SESSION = "abababab-bbbb-cccc-dddd-eeeeeeeeeeee"
KEY = "sk-ant-api03-" + "Q" * 60
LINE = ('{"type":"user","timestamp":"2025-02-01T15:00:00Z","message":{"role":"user",'
        '"content":"export ANTHROPIC_API_KEY=%s then run it"}}\n' % KEY)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_HOME", str(tmp_path / "bh"))
    root = tmp_path / "projects" / "-Users-test"
    root.mkdir(parents=True)
    origin = root / f"{SESSION}.jsonl"
    shutil.copy(FIXTURE, origin)
    with open(origin, "a") as f:
        f.write(LINE)
    from brain_mcp.recorder import floor_db, paths

    paths.ensure_layout(["cc_transcript"])
    floor_db.init_db()
    with floor_db.write_conn() as c:
        c.execute("UPDATE floor.lanes SET root_glob = ? WHERE lane = 'cc_transcript'",
                  [str(root / "**/*.jsonl")])
    from brain_mcp.recorder.scanner import scan_tick
    from brain_mcp.recorder import derived

    scan_tick(only_lane="cc_transcript")
    derived.refresh()
    return {"origin": origin, "lake": Path(os.environ["BRAIN_HOME"]) / "lake" / "cc_transcript" / f"{SESSION}.jsonl"}


def _id():
    from brain_mcp.recorder import secrets

    f = secrets.scan()["findings"]
    assert len(f) == 1
    return f[0]["id"]


def _db_hits():
    from brain_mcp.recorder.floor_db import read_conn

    with read_conn() as c:
        return (c.execute("SELECT count(*) FROM floor.raw_lines WHERE contains(raw_line, ?)", [KEY]).fetchone()[0],
                c.execute("SELECT count(*) FROM derived.messages WHERE contains(text, ?)", [KEY]).fetchone()[0])


def test_dry_run_changes_nothing(home):
    from brain_mcp.recorder.redact import redact_values

    before = home["origin"].read_bytes(), home["lake"].read_bytes()
    rep = redact_values([_id()])
    assert rep["apply"] is False and rep["raw_lines"] == 1 and rep["messages"] == 1
    assert (home["origin"].read_bytes(), home["lake"].read_bytes()) == before
    assert KEY not in json.dumps(rep), "reports must never carry the value"


def test_apply_masks_everywhere_and_keeps_invariants(home):
    from brain_mcp.recorder.redact import redact_values
    from brain_mcp.recorder.scanner import scan_tick
    from brain_mcp.recorder.floor_db import read_conn

    sid = _id()
    sizes = home["origin"].stat().st_size, home["lake"].stat().st_size
    rep = redact_values([sid], apply=True)
    assert rep["prefix_updates"] == 1 and not rep["prefix_mismatch"]
    for p in (home["origin"], home["lake"]):
        b = p.read_bytes()
        assert KEY.encode() not in b and f"[REDACTED:{sid}]".encode() in b
    assert (home["origin"].stat().st_size, home["lake"].stat().st_size) == sizes
    assert _db_hits() == (0, 0)
    # lake still a byte-identical prefix of origin; citations re-hash
    assert home["lake"].read_bytes() == home["origin"].read_bytes()
    with read_conn() as c:
        rows = c.execute("SELECT byte_offset, n_bytes, line_sha256 FROM floor.raw_lines").fetchall()
    data = home["lake"].read_bytes()
    for off, n, sha in rows:
        assert hashlib.sha256(data[off:off + n].rstrip(b"\n")).hexdigest() == sha
    # the session keeps growing as plain appends — no new generation
    with open(home["origin"], "a") as f:
        f.write('{"type":"user","message":{"role":"user","content":"later"},"timestamp":"2025-02-01T16:00:00Z"}\n')
    assert scan_tick(only_lane="cc_transcript")["cc_transcript"].get("append") == 1
    from brain_mcp.recorder import secrets

    assert secrets.scan()["distinct_findings"] == 0


def test_blob_embedded_lookalikes_are_not_findings(tmp_path, monkeypatch):
    """Base64 images / encrypted blobs contain AKIA… and gho_… by chance."""
    monkeypatch.setenv("BRAIN_HOME", str(tmp_path / "bh2"))
    from brain_mcp.recorder import floor_db, paths, secrets

    paths.ensure_layout(["cc_transcript"])
    floor_db.init_db()
    blob = "iVBORw0KGgo" + "AKIA" + "QWERTYUIOPASDFGH" + "zz9" + "gho_" + "a1" * 18 + "Zq"
    (paths.lake_dir("cc_transcript") / "x.jsonl").write_text('{"data":"%s"}\n' % blob)
    assert secrets.scan()["distinct_findings"] == 0
    (paths.lake_dir("cc_transcript") / "y.jsonl").write_text('{"k":"AKIA%s"}\n' % ("QWERTYUIOPASDFGH"))
    assert secrets.scan()["by_shape"].get("aws_access_key") == 1
