"""The compiled wiki: page round trip, generated index and log, search, lint and the session brief."""

from __future__ import annotations

import pytest

from goldfish.wiki import WikiStore, check_page
from memory_notes import Note


@pytest.fixture
def wiki(tmp_path):
    return WikiStore(tmp_path / "wiki")


def _write(wiki, name, body="## Now\n- 2026-01-02 shipped.\n", **kw):
    args = dict(title=name.title(), category="project", summary=f"About {name}.", body=body, sources=["note:n1"])
    args.update(kw)
    return wiki.write(name, **args)


def test_page_round_trip_keeps_fields_and_regenerates_h1(wiki):
    _write(wiki, "alpha", body="## Details\nSee [[beta]] and [[gamma|the third]].", sources=["note:a", "session:abc123"])
    p = wiki.read("alpha")
    assert (p.title, p.category, p.summary) == ("Alpha", "project", "About alpha.")
    assert p.sources == ["note:a", "session:abc123"]
    assert p.links() == ["beta", "gamma"]
    text = (wiki.root / "alpha.md").read_text()
    assert text.count("# Alpha") == 1 and "## Details" in p.body and not p.body.startswith("# ")


def test_rewrite_merges_sources_and_keeps_created(wiki):
    _write(wiki, "alpha", sources=["note:a"])
    first = wiki.read("alpha")
    out = _write(wiki, "alpha", sources=["note:b", "note:a"])
    p = wiki.read("alpha")
    assert out["created"] is False and p.sources == ["note:a", "note:b"] and p.created == first.created


def test_write_reports_missing_links_and_missing_sources(wiki):
    out = wiki.write("alpha", "Alpha", "project", "About alpha.", "See [[nowhere]].", sources=[])
    assert out["missing_pages"] == ["nowhere"] and "warning" in out


@pytest.mark.parametrize("bad", ["", "../x", "Has Caps", "index", "log", "schema", "a/b", ".hidden", "x" * 101])
def test_unsafe_page_names_are_refused(bad, wiki):
    with pytest.raises(ValueError):
        check_page(bad)
    with pytest.raises(ValueError):
        wiki.write(bad, "t", "project", "s", "b")


def test_bad_category_op_and_empty_summary_are_refused(wiki):
    with pytest.raises(ValueError):
        wiki.write("a", "A", "nonsense", "s", "b")
    with pytest.raises(ValueError):
        wiki.write("a", "A", "project", "s", "b", op="nonsense")
    with pytest.raises(ValueError):
        wiki.write("a", "A", "project", "  ", "b")


def test_index_groups_by_category_and_log_is_append_only(wiki):
    _write(wiki, "alpha")
    _write(wiki, "bob", category="person")
    _write(wiki, "alpha", op="edit")
    index = wiki.index_path.read_text()
    assert index.index("## person") < index.index("## project")
    assert "[[alpha]] — About alpha. (1 sources" in index and "2 pages" in index
    log = wiki.log_tail()
    assert len(log) == 3 and "ingest | Alpha" in log[0] and "edit | Alpha" in log[2]
    assert wiki.schema_path.exists()


def test_reserved_files_are_not_pages(wiki):
    _write(wiki, "alpha")
    assert [p.name for p in wiki.pages()] == ["alpha"]


def test_search_ranks_head_matches_first(wiki):
    _write(wiki, "deploys", summary="How deploys work.", body="Vercel.")
    _write(wiki, "other", summary="Unrelated.", body="A word about deploys in passing.")
    assert [h["page"] for h in wiki.search("deploys")] == ["deploys", "other"]
    assert wiki.search("zzz") == [] and wiki.search("a") == []


def test_backlinks(wiki):
    _write(wiki, "alpha", body="[[beta]]")
    _write(wiki, "beta", body="none")
    assert wiki.backlinks("beta") == ["alpha"] and wiki.backlinks("alpha") == []


def test_lint_findings_and_ingest_queue(wiki):
    _write(wiki, "alpha", body="## Now\nx\n\n## Contradictions\n- note:a says 1, note:b says 2.\n\n## Related\n[[ghost]]",
           sources=["note:cited", "session:sess-1"])
    wiki.write("lonely", "Lonely", "topic", "No one links here.", "text", sources=[])
    notes = [
        Note(name="cited", description="d", type="project", body="b", updated="2999-01-01"),
        Note(name="fresh", description="new fact", type="project", body="b"),
        Note(name="old", description="d", type="project", body="b", superseded_by="fresh"),
        Note(name="chatty", description="d", type="chat", body="b"),
    ]
    sessions = [{"session_id": "sess-1", "opening_ask": "x"}, {"session_id": "sess-2", "opening_ask": "y"}]
    out = wiki.lint(notes=notes, sessions=sessions)
    f = out["findings"]
    assert f["broken_links"] == ["alpha -> [[ghost]]"]
    assert f["no_sources"] == ["lonely"]
    assert "lonely" in f["orphans"]
    assert f["contradictions"] == ["alpha"]
    assert f["older_than_sources"][0].startswith("alpha")
    assert [n["name"] for n in out["ingest_queue"]["notes"]] == ["fresh"]
    assert [s["session_id"] for s in out["ingest_queue"]["sessions"]] == ["sess-2"]
    assert out["next_steps"] and "lint | health check" in wiki.log_tail()[-1]


def test_lint_ignores_empty_contradiction_section(wiki):
    _write(wiki, "alpha", body="## Contradictions\nNone.\n\n## Open questions\n- none\n")
    assert "contradictions" not in wiki.lint()["findings"]


def test_lint_on_empty_wiki_says_bootstrap(wiki):
    out = wiki.lint(notes=[Note(name="n", description="d", type="user", body="b")])
    assert out["pages"] == 0 and "empty" in out["next_steps"][0]


def test_brief_matches_working_directory(wiki, tmp_path):
    assert wiki.brief(tmp_path) == ""
    _write(wiki, "my-app", body="## Now\n- 2026-01-02 v2 is live.\n\n## Details\nlong")
    _write(wiki, "unrelated")
    text = wiki.brief(tmp_path / "Developer" / "My App" / "src")
    assert "2 compiled pages" in text and "[[my-app]]" in text and "v2 is live" in text and "unrelated" not in text
    _write(wiki, "big", body="## Now\n" + "- a long line of current state\n" * 200)
    full = wiki.brief(tmp_path / "big")
    assert full.endswith("…") and len(full) <= 1400


def test_server_tools(server):
    assert server.goldfish_wiki()["pages"] == 0
    out = server.goldfish_wiki_write("alpha", "Alpha", "project", "About alpha.", "## Now\n- live\n", sources=["note:n1"])
    assert out["created"] is True
    got = server.goldfish_wiki(page="alpha")
    assert got["body"].startswith("## Now") and got["sources"] == ["note:n1"] and got["backlinks"] == []
    assert "[[alpha]]" in server.goldfish_wiki()["index"]
    assert server.goldfish_wiki(query="alpha")["pages"][0]["page"] == "alpha"
    assert "Wiki schema" in server.goldfish_wiki(page="schema")["schema"]
    assert "error" in server.goldfish_wiki(page="missing")
    server.goldfish_remember("n2", "an uncited fact", "project", "body")
    lint = server.goldfish_wiki_lint()
    assert [n["name"] for n in lint["ingest_queue"]["notes"]] == ["n2"]
    assert server.goldfish_status()["wiki"]["pages"] == 1


def test_search_puts_wiki_pages_first(server):
    server.goldfish_wiki_write("deploys", "Deploys", "howto", "How deploys work.", "body", sources=["note:x"])
    out = server.goldfish_search("deploys")
    assert out["wiki"][0]["page"] == "deploys" and "wiki_first" in out


def test_cli_write_read_brief(server, tmp_path, capsys, monkeypatch):
    from goldfish import cli, config

    monkeypatch.setattr(config, "wiki_home", lambda: server._wiki.root)
    body = tmp_path / "body.md"
    body.write_text("## Now\n- cli works\n")
    cli.main(["wiki", "write", "alpha", "--title", "Alpha", "--category", "project", "--summary", "About alpha.",
              "--file", str(body), "--source", "note:n1"])
    cli.main(["wiki", "read", "alpha"])
    cli.main(["wiki", "brief", "--cwd", str(tmp_path / "alpha")])
    out = capsys.readouterr().out
    assert '"created": true' in out and "# Alpha" in out and "cli works" in out and "1 compiled pages" in out
