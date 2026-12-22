from __future__ import annotations

import pytest

from memory_notes.store import PERSONA_MAX_INSIGHTS, MemoryStore, Note


def test_note_round_trip():
    note = Note(name="setup", description="How the dev env is set up", type="project",
                body="Use uv.\n\nSee [[tooling]].")
    parsed = Note.from_markdown(note.to_markdown())
    assert (parsed.name, parsed.description, parsed.type) == ("setup", "How the dev env is set up", "project")
    assert parsed.body == "Use uv.\n\nSee [[tooling]]."
    assert parsed.updated == note.updated
    assert parsed.links() == ["tooling"]


def test_from_markdown_requires_frontmatter():
    with pytest.raises(ValueError, match="no frontmatter"):
        Note.from_markdown("just text")


def test_write_read_and_index(store):
    path = store.write(Note(name="setup", description="Dev env", type="project", body="Use uv."))
    assert path == store.root / "setup.md"
    assert store.read("setup").body == "Use uv."
    assert "- [setup](setup.md) — Dev env" in store.index_path.read_text()


def test_write_rejects_unknown_type(store):
    with pytest.raises(ValueError, match="type must be one of"):
        store.write(Note(name="x", description="d", type="fact", body="b"))


def test_read_missing_note(store):
    with pytest.raises(FileNotFoundError):
        store.read("missing")


def test_index_leaves_out_chat_and_insight_notes(store):
    store.write(Note(name="pref", description="Prefers short answers", type="user", body="b"))
    store.write(Note(name="chat-1", description="A chat", type="chat", body="b"))
    store.write(Note(name="pattern", description="A pattern", type="insight", body="b"))
    index = store.index_path.read_text()
    assert "[pref]" in index
    assert "chat-1" not in index
    assert "pattern" not in index


def test_persona_keeps_the_newest_insights(store):
    days = range(1, PERSONA_MAX_INSIGHTS + 3)
    for day in days:
        store.write(Note(name=f"insight-{day:02d}", description=f"pattern {day}", type="insight",
                         body=f"evidence {day}", updated=f"2026-01-{day:02d}"))
    persona = store.persona_path.read_text()
    newest, oldest = days[-1], days[0]
    kept = [f"## insight-{d:02d}" for d in days[-PERSONA_MAX_INSIGHTS:]]
    assert all(heading in persona for heading in kept)
    assert f"## insight-{oldest:02d}" not in persona
    assert persona.index(f"## insight-{newest:02d}") < persona.index(kept[0])


def test_list_skips_generated_and_malformed_files(store):
    store.write(Note(name="a", description="d", type="project", body="b"))
    (store.root / "scratch.md").write_text("no frontmatter here")
    assert [n.name for n in store.list()] == ["a"]


def test_list_filters_by_type(store):
    store.write(Note(name="a", description="d", type="project", body="b"))
    store.write(Note(name="b", description="d", type="user", body="b"))
    assert [n.name for n in store.list(type="user")] == ["b"]


def test_search_matches_name_description_and_body(store):
    store.write(Note(name="deploys", description="How releases go out", type="project", body="Tag, then push."))
    assert [n.name for n in store.search("DEPLOY")] == ["deploys"]
    assert [n.name for n in store.search("releases")] == ["deploys"]
    assert [n.name for n in store.search("push")] == ["deploys"]
    assert store.search("nothing like this") == []


def test_delete(store):
    store.write(Note(name="a", description="d", type="project", body="b"))
    assert store.delete("a") is True
    assert not (store.root / "a.md").exists()
    assert "a.md" not in store.index_path.read_text()
    assert store.delete("a") is False


@pytest.mark.parametrize("name", [
    "../escaped", "../../.claude/CLAUDE", "sub/dir", "back\\slash", "/etc/passwd", ".hidden", "..",
    "", " padded", "line\nbreak", "MEMORY", "persona", "x" * 201,
])
def test_unsafe_names_are_rejected(store, name):
    with pytest.raises(ValueError, match="invalid note name"):
        store.write(Note(name=name, description="d", type="project", body="b"))
    with pytest.raises(ValueError, match="invalid note name"):
        store.read(name)
    with pytest.raises(ValueError, match="invalid note name"):
        store.delete(name)
    assert sorted(p.name for p in store.root.parent.rglob("*") if p.is_file()) == []


@pytest.mark.parametrize("name", ["project-setup", "user_prefs", "v2.notes", "Mixed Case 3", "café"])
def test_ordinary_names_work(store, name):
    store.write(Note(name=name, description="d", type="project", body="b"))
    assert store.read(name).name == name


def test_description_is_kept_on_one_line(store):
    store.write(Note(name="a", description="first line\nname: hijacked\n\n- [x](x.md)", type="project", body="b"))
    note = store.read("a")
    assert note.name == "a"
    assert note.description == "first line name: hijacked - [x](x.md)"
    assert store.index_path.read_text().splitlines()[2:] == ["- [a](a.md) — first line name: hijacked - [x](x.md)"]


def _grouped_store(tmp_path, groups):
    (tmp_path / "index-groups.json").write_text(groups)
    store = MemoryStore(tmp_path)
    store.write(Note(name="shop-rules", description="No filler copy", type="feedback", body="b"))
    store.write(Note(name="shop-state", description="Live since May", type="project", body="b"))
    store.write(Note(name="user-style", description="Terse replies", type="user", body="b"))
    return store


def test_grouped_topics_leave_one_pointer_in_the_main_index(tmp_path):
    store = _grouped_store(tmp_path, '{"shop": {"label": "the shop", "match": "^shop"}}')
    main = (tmp_path / "MEMORY.md").read_text()
    topic = (tmp_path / "index-shop.md").read_text()
    assert "[index-shop](index-shop.md) — the shop: 2 notes, 1 of them rules" in main
    assert "No filler copy" not in main and "Terse replies" in main
    assert "No filler copy" in topic and "Live since May" in topic
    assert [n.name for n in store.list()] == ["shop-rules", "shop-state", "user-style"]
    with pytest.raises(ValueError):
        store.write(Note(name="index-shop", description="d", type="project", body="b"))


@pytest.mark.parametrize("groups", ["not json", "[]", '{"shop": {"label": "x"}}', '{"shop": {"label": "x", "match": "("}}'])
def test_a_broken_groups_file_gives_the_flat_index(tmp_path, groups):
    _grouped_store(tmp_path, groups)
    assert "No filler copy" in (tmp_path / "MEMORY.md").read_text()


def test_a_group_never_overwrites_a_note_of_the_same_name(tmp_path):
    MemoryStore(tmp_path).write(Note(name="index-shop", description="Kept", type="project", body="mine"))
    store = _grouped_store(tmp_path, '{"shop": {"label": "the shop", "match": "^shop"}}')
    assert store.read("index-shop").body.strip() == "mine"
    assert "No filler copy" in (tmp_path / "MEMORY.md").read_text()
