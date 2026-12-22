from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

MEMORY_TYPES = ("user", "feedback", "project", "reference", "insight", "chat")

# Types left out of MEMORY.md: it is loaded into every session, so only durable
# facts belong there. Chat summaries stay searchable (goldfish_search /
# goldfish_recall) and insights are aggregated in PERSONA.md instead.
INDEX_EXCLUDED_TYPES = ("chat", "insight")
PERSONA_MAX_INSIGHTS = 5

# Optional file in the notes folder that moves the lines of one topic out of MEMORY.md into index-<key>.md, so a session
# loads one pointer per topic: {"key": {"label": "what the topic is", "match": "regex on the note name"}}.
# The first matching group takes the note. Without the file, MEMORY.md is one flat list.
GROUPS_FILE = "index-groups.json"

def _unquote(value: str) -> str:
    """Strip YAML double/single quotes so descriptions read cleanly in MEMORY.md."""
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            return json.loads(value)
        except ValueError:
            return value[1:-1]
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value


_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
_LINK_RE = re.compile(r"\[\[([a-zA-Z0-9_-]+)\]\]")


@dataclass
class Note:
    name: str
    description: str
    type: str
    body: str
    path: Path | None = None
    updated: str = field(default_factory=lambda: datetime.now(timezone.utc).date().isoformat())
    # Name of the note that replaced this one. A superseded note stays on disk and
    # searchable, but drops out of MEMORY.md so stale plans stop loading every session.
    superseded_by: str | None = None

    def links(self) -> list[str]:
        return _LINK_RE.findall(self.body)

    def to_markdown(self) -> str:
        frontmatter = (
            f"---\n"
            f"name: {self.name}\n"
            f"description: {json.dumps(self.description, ensure_ascii=False)}\n"
            f"metadata:\n"
            f"  type: {self.type}\n"
            f"  updated: {self.updated}\n"
            + (f"  superseded_by: {self.superseded_by}\n" if self.superseded_by else "")
            + "---\n\n"
        )
        return frontmatter + self.body.strip() + "\n"

    @classmethod
    def from_markdown(cls, text: str, path: Path | None = None) -> "Note":
        m = _FRONTMATTER_RE.match(text)
        if not m:
            raise ValueError(f"no frontmatter block found in {path or '<string>'}")
        header, body = m.groups()
        fields: dict[str, str] = {}
        note_type = "reference"
        updated = None
        superseded_by = None
        for line in header.splitlines():
            line = line.strip()
            if line.startswith("type:"):
                note_type = line.split(":", 1)[1].strip()
            elif line.startswith("updated:"):
                updated = line.split(":", 1)[1].strip()
            elif line.startswith("superseded_by:"):
                superseded_by = line.split(":", 1)[1].strip() or None
            elif ":" in line and not line.startswith(" "):
                key, _, value = line.partition(":")
                fields[key.strip()] = _unquote(value.strip())
        kwargs = dict(
            name=fields.get("name", path.stem if path else "unknown"),
            description=fields.get("description", ""),
            type=note_type,
            body=body.strip(),
            path=path,
        )
        if updated:
            kwargs["updated"] = updated
        if superseded_by:
            kwargs["superseded_by"] = superseded_by
        return cls(**kwargs)


PERSONA_HEADER = """# Persona

Patterns noticed over time, meant to be read by you as much as by any agent
using goldfish — open this file directly any time (`goldfish persona`, or
just open it in an editor). The goal is that, given enough real sessions,
it eventually surfaces something about your own patterns you hadn't
consciously noticed yourself.

Nothing here is a diagnosis. Each entry below traces back to real cited
moments (session + line, verifiable via goldfish_search or brain_get) and is
one tentative reading of them, not a verdict — entries are meant to be
revisited and pruned as they age, not treated as permanent truth. An agent
may also draw on this at its own discretion to shape how it responds to you,
but rarely — it's a reference, not a script for narrating you back to
yourself.
"""

# Files the store generates itself. Compared case-insensitively because the default
# macOS filesystem is case-insensitive: a note named "memory" would overwrite MEMORY.md.
_RESERVED_NAMES = frozenset({"memory", "persona"})


def check_name(name: str) -> str:
    """Return `name` if it is safe to use as a note's file name, else raise ValueError.

    Names usually come from a model's tool call, so they are untrusted input: a name
    like "../../.claude/CLAUDE" must not read or write a file outside the store.
    """
    if (
        not name
        or name != name.strip()
        or name.startswith(".")
        or "/" in name
        or "\\" in name
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
        or name.lower() in _RESERVED_NAMES
        or len(name.encode()) > 200
    ):
        raise ValueError(
            f"invalid note name {name!r}: use a plain file name such as 'project-setup' "
            "(no slashes, no leading dot, not MEMORY or PERSONA)"
        )
    return name


class MemoryStore:
    """A directory of Note files plus two generated aggregate views.

    Layout matches the convention already used by hand: one markdown file per
    note (frontmatter + body), a flat MEMORY.md index of one-line pointers
    across durable types (not chat/insight), and PERSONA.md — the same idea specialized to
    type="insight" notes, but holding each one's full body rather than a
    one-liner, since that's the file meant to accumulate a real picture of
    the user over time rather than just point at where to look.
    """

    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        self.index_path = self.root / "MEMORY.md"
        self.persona_path = self.root / "PERSONA.md"

    def _slug_path(self, name: str) -> Path:
        return self.root / f"{check_name(name)}.md"

    @staticmethod
    def _holds_a_note(path: Path) -> bool:
        """A note starts with frontmatter; a generated index does not. A group never overwrites a note of the same name."""
        return path.exists() and path.read_text().startswith("---")

    def groups(self) -> dict:
        try:
            groups = json.loads((self.root / GROUPS_FILE).read_text())
            return {key: g for key, g in groups.items() if g["label"] and re.compile(g["match"])
                    and not self._holds_a_note(self._slug_path(f"index-{key}"))}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, re.error):
            return {}  # a missing or broken groups file gives the flat index

    def write(self, note: Note) -> Path:
        if note.type not in MEMORY_TYPES:
            raise ValueError(f"type must be one of {MEMORY_TYPES}, got {note.type!r}")
        path = self._slug_path(note.name)
        if path.name in {f"index-{key}.md" for key in self.groups()}:
            raise ValueError(f"{path.name} is written by goldfish; pick another note name")
        # The description is one line in the frontmatter and in MEMORY.md; a newline
        # would add lines to both.
        note.description = " ".join(note.description.split())
        path.write_text(note.to_markdown())
        self._rebuild_index()
        self._rebuild_persona()
        return path

    def read(self, name: str) -> Note:
        path = self._slug_path(name)
        if not path.exists():
            raise FileNotFoundError(f"no memory named {name!r} in {self.root}")
        return Note.from_markdown(path.read_text(), path=path)

    def delete(self, name: str) -> bool:
        path = self._slug_path(name)
        if not path.exists():
            return False
        path.unlink()
        self._rebuild_index()
        self._rebuild_persona()
        return True

    def supersede(self, old: str, new: str) -> bool:
        """Mark note `old` as replaced by `new`. Edits one frontmatter line in place
        (the rest of the file is untouched) and drops `old` from MEMORY.md."""
        path = self._slug_path(old)
        check_name(new)
        if old == new or not path.exists():
            return False
        m = _FRONTMATTER_RE.match(path.read_text())
        if not m:
            return False
        header, body = m.groups()
        lines = [ln for ln in header.splitlines() if not ln.strip().startswith("superseded_by:")]
        if not any(ln.strip() == "metadata:" for ln in lines):
            lines.append("metadata:")
        lines.append(f"  superseded_by: {new}")
        path.write_text("---\n" + "\n".join(lines) + "\n---\n\n" + body.strip() + "\n")
        self._rebuild_index()
        return True

    def unsupersede(self, name: str) -> bool:
        """Undo supersede: the note returns to MEMORY.md."""
        path = self._slug_path(name)
        if not path.exists():
            return False
        m = _FRONTMATTER_RE.match(path.read_text())
        if not m:
            return False
        header, body = m.groups()
        lines = [ln for ln in header.splitlines() if not ln.strip().startswith("superseded_by:")]
        path.write_text("---\n" + "\n".join(lines) + "\n---\n\n" + body.strip() + "\n")
        self._rebuild_index()
        return True

    def list(self, type: str | None = None) -> list[Note]:
        notes = []
        generated = {"MEMORY.md", "PERSONA.md", *(f"index-{key}.md" for key in self.groups())}
        for path in sorted(self.root.glob("*.md")):
            if path.name in generated:
                continue
            try:
                note = Note.from_markdown(path.read_text(), path=path)
            except ValueError:
                continue
            if type is None or note.type == type:
                notes.append(note)
        return notes

    def search(self, query: str) -> list[Note]:
        q = query.lower()
        return [
            n for n in self.list()
            if q in n.name.lower() or q in n.description.lower() or q in n.body.lower()
        ]

    def _rebuild_index(self) -> None:
        groups = self.groups()
        flat, grouped = [], {key: [] for key in groups}
        for note in self.list():
            if note.type in INDEX_EXCLUDED_TYPES or note.superseded_by:
                continue
            key = next((k for k, g in groups.items() if re.search(g["match"], note.name)), None)
            line = f"- [{note.name}]({note.path.name}) — {note.description}"
            (flat if key is None else grouped[key]).append((note, line))
        lines = ["# Memory index", ""]
        if groups:
            lines += ["Notes on the topics below sit in one index per topic. Open that index before any work on the topic: it",
                      "holds rules the user has already given.", ""]
        for key, notes in grouped.items():
            rules = sum(note.type == "feedback" for note, _ in notes)
            label = groups[key]["label"]
            (self.root / f"index-{key}.md").write_text(f"# Memory index: {label}\n\n" + "".join(f"{line}\n" for _, line in notes))
            lines.append(f"- [index-{key}](index-{key}.md) — {label}: {len(notes)} notes, {rules} of them rules")
        if groups:
            lines.append("")
        lines += [line for _, line in flat]
        self.index_path.write_text("\n".join(lines) + "\n")

    def _rebuild_persona(self) -> None:
        insights = sorted(self.list(type="insight"), key=lambda n: n.updated, reverse=True)
        insights = insights[:PERSONA_MAX_INSIGHTS]
        lines = [PERSONA_HEADER]
        if not insights:
            lines.append("_Nothing recorded yet — see goldfish_reflect._")
        for note in insights:
            lines.append(f"## {note.name}")
            lines.append(f"*{note.description}* — updated {note.updated}")
            lines.append("")
            lines.append(note.body)
            lines.append("")
        self.persona_path.write_text("\n".join(lines).rstrip() + "\n")
