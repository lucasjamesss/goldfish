"""The compiled wiki: knowledge built once from notes and sessions, then kept current.

This is Andrej Karpathy's LLM Wiki pattern (gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) applied
to goldfish. goldfish already holds two layers of raw material:

  raw sources  brain transcripts (immutable, cited) and curated notes (~/.goldfish/memory)
  the wiki     this module: interlinked markdown pages (~/.goldfish/wiki), written by the agent

Without the wiki, every question re-derives the answer from fragments. With it, the synthesis, the cross-links and
the contradictions are already there, and each new session or note is folded in once.

The agent does the thinking (summarising, cross-referencing, flagging contradictions). This module does the
bookkeeping that agents and people forget: frontmatter, merged source lists, backlinks, the index, the log, and a
lint pass that says what is stale, orphaned, contradictory or not yet compiled. No network calls, no model calls.

Layout of the wiki folder:

  <page>.md   one page per entity, project, person, tool, concept, decision or filed answer
  index.md    generated catalog, grouped by category, one line per page (read this first)
  log.md      append-only record, one "## [YYYY-MM-DD] op | title" entry per write or lint
  SCHEMA.md   conventions for the agent; written once, then co-evolved by the user and the agent
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

CATEGORIES = ("person", "project", "client", "tool", "concept", "decision", "howto", "answer", "topic")
OPS = ("ingest", "query", "lint", "edit")
_RESERVED = frozenset({"index", "log", "schema"})
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
_LINK_RE = re.compile(r"\[\[([^\]|#\n]+)(?:[|#][^\]\n]*)?\]\]")
_SECTION_RE = r"^##\s+{}\s*$(.*?)(?=^##\s|\Z)"
_EMPTY_SECTION = re.compile(r"^\s*(-\s*)?(none|n/a|nothing( yet)?|_?none( yet)?\.?_?)?\.?\s*$", re.I)

SCHEMA = """# Wiki schema

This wiki is goldfish's compiled memory: knowledge built once from curated notes and session transcripts, then
kept current. The agent writes every page through `goldfish_wiki_write`; goldfish keeps `index.md`, `log.md`,
sources and backlinks. You (the user) read it, steer it, and edit this file as the conventions settle.

## Pages

- One page per thing worth knowing about across sessions: a person, project, client, tool, concept, decision, a
  how-to, or a filed answer to a question worth keeping.
- Page names are lowercase-hyphenated (`my-app`, `goldfish`, `deploy-my-app`). Link pages with `[[page]]`.
- `summary` is one line that lets an agent decide from `index.md` alone whether to open the page.
- Body sections, in this order, leaving out the ones that do not apply:
  - `## Now`: what is true at present, newest first, with dates.
  - `## Details`: the synthesis; facts with their source in brackets, e.g. (note:pond-project), (session:4b49…).
  - `## Decisions`: dated decisions and who made them.
  - `## Contradictions`: places where sources disagree, both sides cited. Never silently pick one.
  - `## Open questions`: what is unknown or still to decide.
  - `## Related`: `[[links]]` to neighbouring pages.
- Every page lists its sources (`note:<name>`, `session:<id>`, `url:<link>`, `file:<path>`). A claim without a
  source does not belong here.

## Operations

- **Ingest**: after a meaningful session, or when `goldfish_wiki_lint` lists notes or sessions not yet compiled,
  read the source and fold it into every page it touches (often several). Update `## Now`, add to
  `## Contradictions` when it disagrees with what a page says, create pages for new entities.
- **Query**: answer from `index.md` and the pages first, raw notes and transcripts second. A good answer
  (comparison, analysis, a connection) is filed back as a new `answer` page so it compounds.
- **Lint**: `goldfish_wiki_lint` lists broken links, orphan pages, pages older than their sources, pages with no
  sources, open contradictions, and raw material not yet compiled. Work the list top down.

## What does not go here

Secrets of any kind, other people's private details, and raw transcript dumps. The wiki is the synthesis; the
transcripts stay in brain and the curated facts stay in notes.
"""


def check_page(name: str) -> str:
    """Return a safe page name or raise ValueError. Names come from model tool calls: untrusted input."""
    if (
        not name
        or name != name.strip()
        or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}", name)
        or name in _RESERVED
    ):
        raise ValueError(
            f"invalid page name {name!r}: use lowercase letters, digits and hyphens, e.g. 'my-app' "
            "(not index, log or schema)"
        )
    return name


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _section(body: str, title: str) -> str:
    m = re.search(_SECTION_RE.format(re.escape(title)), body, re.M | re.S | re.I)
    return m.group(1).strip() if m else ""


def _has_content(section_text: str) -> bool:
    lines = [ln for ln in section_text.splitlines() if ln.strip()]
    return any(not _EMPTY_SECTION.match(ln) for ln in lines)


@dataclass
class Page:
    name: str
    title: str
    category: str
    summary: str
    body: str
    sources: list[str] = field(default_factory=list)
    created: str = field(default_factory=_today)
    updated: str = field(default_factory=_today)
    path: Path | None = None

    def links(self) -> list[str]:
        return sorted({m.strip() for m in _LINK_RE.findall(self.body)})

    def to_markdown(self) -> str:
        head = [
            "---",
            f"title: {json.dumps(self.title, ensure_ascii=False)}",
            f"category: {self.category}",
            f"summary: {json.dumps(self.summary, ensure_ascii=False)}",
            f"created: {self.created}",
            f"updated: {self.updated}",
            "sources:",
            *[f"  - {json.dumps(s, ensure_ascii=False)}" for s in self.sources],
            "---",
            "",
        ]
        return "\n".join(head) + f"# {self.title}\n\n" + self.body.strip() + "\n"

    @classmethod
    def from_markdown(cls, text: str, path: Path) -> "Page":
        m = _FRONTMATTER_RE.match(text)
        if not m:
            raise ValueError(f"no frontmatter in {path}")
        header, body = m.groups()
        fields: dict[str, Any] = {"sources": []}
        in_sources = False
        for line in header.splitlines():
            if in_sources and line.startswith("  - "):
                fields["sources"].append(_unq(line[4:].strip()))
                continue
            in_sources = False
            key, _, value = line.partition(":")
            key, value = key.strip(), value.strip()
            if key == "sources":
                in_sources = True
            elif key:
                fields[key] = _unq(value)
        body = re.sub(r"\A#\s+[^\n]*\n+", "", body.lstrip())  # the H1 is regenerated from the title
        return cls(
            name=path.stem,
            title=fields.get("title", path.stem),
            category=fields.get("category", "topic"),
            summary=fields.get("summary", ""),
            body=body.strip(),
            sources=fields["sources"],
            created=fields.get("created", _today()),
            updated=fields.get("updated", _today()),
            path=path,
        )


def _unq(v: str) -> str:
    if len(v) >= 2 and v[0] == v[-1] == '"':
        try:
            return json.loads(v)
        except ValueError:
            return v[1:-1]
    return v


class WikiStore:
    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser()
        self.index_path = self.root / "index.md"
        self.log_path = self.root / "log.md"
        self.schema_path = self.root / "SCHEMA.md"

    # -- setup ----------------------------------------------------------------------------------------------------
    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.schema_path.exists():
            self.schema_path.write_text(SCHEMA)
        if not self.log_path.exists():
            self.log_path.write_text("# Wiki log\n\nAppend-only. One entry per write or lint: `## [date] op | title`.\n")
        if not self.index_path.exists():
            self._rebuild_index()

    def exists(self) -> bool:
        return self.root.exists() and any(self._page_paths())

    # -- pages ----------------------------------------------------------------------------------------------------
    def _page_paths(self) -> Iterable[Path]:
        if not self.root.exists():
            return []
        return sorted(p for p in self.root.glob("*.md") if p.stem not in _RESERVED and p.name != "SCHEMA.md")

    def pages(self) -> list[Page]:
        out = []
        for p in self._page_paths():
            try:
                out.append(Page.from_markdown(p.read_text(), p))
            except ValueError:
                continue
        return out

    def read(self, name: str) -> Page:
        path = self.root / f"{check_page(name)}.md"
        if not path.exists():
            raise FileNotFoundError(f"no wiki page named {name!r}")
        return Page.from_markdown(path.read_text(), path)

    def backlinks(self, name: str) -> list[str]:
        return sorted(p.name for p in self.pages() if name in p.links() and p.name != name)

    def write(self, name: str, title: str, category: str, summary: str, body: str,
              sources: list[str] | None = None, op: str = "ingest", note: str = "") -> dict[str, Any]:
        check_page(name)
        if category not in CATEGORIES:
            raise ValueError(f"category must be one of {CATEGORIES}, got {category!r}")
        if op not in OPS:
            raise ValueError(f"op must be one of {OPS}, got {op!r}")
        if not summary.strip():
            raise ValueError("summary is required: one line that lets an agent decide from index.md whether to open the page")
        self.ensure()
        path = self.root / f"{name}.md"
        created, old_sources, existed = _today(), [], path.exists()
        if existed:
            old = Page.from_markdown(path.read_text(), path)
            created, old_sources = old.created, old.sources
        merged = list(dict.fromkeys([*old_sources, *[s.strip() for s in (sources or []) if s.strip()]]))
        page = Page(name=name, title=title.strip() or name, category=category, summary=" ".join(summary.split()),
                    body=body, sources=merged, created=created, updated=_today(), path=path)
        path.write_text(page.to_markdown())
        self._rebuild_index()
        self.append_log(op, page.title, (note or ("updated" if existed else "created")) + f" [[{name}]]")
        known = {p.name for p in self.pages()}
        missing = [lnk for lnk in page.links() if lnk not in known]
        out: dict[str, Any] = {"written": str(path), "created": not existed, "sources": len(merged)}
        if missing:
            out["missing_pages"] = missing
            out["hint"] = "these [[links]] have no page yet: create them, or remove the links"
        if not merged:
            out["warning"] = "page has no sources: add note:/session:/url:/file: sources so claims can be checked"
        return out

    # -- index, log, search -----------------------------------------------------------------------------------
    def _rebuild_index(self) -> None:
        pages = self.pages()
        lines = ["# Wiki index", "",
                 f"{len(pages)} pages. Generated by goldfish on every write; do not edit by hand. "
                 "Read this first, then open the pages you need.", ""]
        for cat in CATEGORIES:
            group = sorted((p for p in pages if p.category == cat), key=lambda p: p.name)
            if not group:
                continue
            lines += [f"## {cat}", ""]
            lines += [f"- [[{p.name}]] — {p.summary} ({len(p.sources)} sources, {p.updated})" for p in group]
            lines.append("")
        self.index_path.write_text("\n".join(lines).rstrip() + "\n")

    def append_log(self, op: str, title: str, note: str = "") -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.log_path.exists():
            self.ensure()
        entry = f"\n## [{_today()}] {op} | {title}\n" + (f"{note.strip()}\n" if note.strip() else "")
        with self.log_path.open("a") as f:
            f.write(entry)

    def log_tail(self, n: int = 10) -> list[str]:
        if not self.log_path.exists():
            return []
        return [ln[3:] for ln in self.log_path.read_text().splitlines() if ln.startswith("## [")][-n:]

    def last_op(self, op: str) -> str | None:
        for entry in reversed(self.log_tail(10_000)):
            m = re.match(r"\[(\d{4}-\d\d-\d\d)\]\s+(\w+)", entry)
            if m and m.group(2) == op:
                return m.group(1)
        return None

    def search(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2]
        if not words:
            return []
        scored = []
        for p in self.pages():
            head = f"{p.name} {p.title} {p.summary}".lower()
            body = p.body.lower()
            matched = [w for w in words if w in head or w in body]
            if len(matched) / len(words) < 0.5:
                continue
            score = sum(2 if w in head else 1 for w in matched) / (2 * len(words))
            scored.append((-score, p.updated, p))
        scored.sort(key=lambda t: (t[0], _neg(t[1])))
        return [{"page": p.name, "title": p.title, "category": p.category, "summary": p.summary,
                 "updated": p.updated, "sources": len(p.sources)} for _, _, p in scored[:limit]]

    # -- lint ---------------------------------------------------------------------------------------------------
    def lint(self, notes: list[Any] | None = None, sessions: list[dict[str, Any]] | None = None,
             stale_days: int = 30) -> dict[str, Any]:
        """Deterministic health check. `notes` are memory_notes Note objects; `sessions` are recent session
        digests ({"session_id", "started"/"last", "title"...}). Returns findings plus an ingest queue."""
        pages = self.pages()
        names = {p.name for p in pages}
        inbound: dict[str, int] = {p.name: 0 for p in pages}
        findings: dict[str, list[str]] = {k: [] for k in (
            "broken_links", "orphans", "no_sources", "older_than_sources", "stale", "contradictions",
            "open_questions")}
        cited_notes: set[str] = set()
        cited_sessions: set[str] = set()
        notes_by_name = {n.name: n for n in (notes or [])}
        for p in pages:
            for lnk in p.links():
                if lnk in inbound and lnk != p.name:
                    inbound[lnk] += 1
                elif lnk not in names:
                    findings["broken_links"].append(f"{p.name} -> [[{lnk}]]")
            if not p.sources:
                findings["no_sources"].append(p.name)
            newest_source = None
            for s in p.sources:
                kind, _, ref = s.partition(":")
                if kind == "note":
                    cited_notes.add(ref)
                    n = notes_by_name.get(ref)
                    if n and (newest_source is None or n.updated > newest_source):
                        newest_source = n.updated
                elif kind == "session":
                    cited_sessions.add(ref)
            if newest_source and newest_source > p.updated:
                findings["older_than_sources"].append(f"{p.name} (page {p.updated}, a cited note {newest_source})")
            age = _age(p.updated)
            if age is not None and age > stale_days and p.category not in ("answer", "decision"):
                findings["stale"].append(f"{p.name} (updated {p.updated}, {age} days)")
            if _has_content(_section(p.body, "Contradictions")):
                findings["contradictions"].append(p.name)
            if _has_content(_section(p.body, "Open questions")):
                findings["open_questions"].append(p.name)
        hubs = {p.name for p in pages if len(p.links()) >= 3}
        findings["orphans"] = sorted(n for n, c in inbound.items() if c == 0 and n not in hubs)

        uncompiled_notes = sorted(
            (n for n in (notes or [])
             if n.name not in cited_notes and not getattr(n, "superseded_by", None)
             and n.type not in ("chat", "insight")),
            key=lambda n: n.updated, reverse=True)
        uncompiled_sessions = [
            s for s in (sessions or [])
            if not any(str(s.get("session_id", "")).startswith(c) or c.startswith(str(s.get("session_id", "")))
                       for c in cited_sessions if c)
        ]
        queue = {
            "notes": [{"name": n.name, "type": n.type, "updated": n.updated, "description": n.description}
                      for n in uncompiled_notes[:25]],
            "notes_total": len(uncompiled_notes),
            "sessions": uncompiled_sessions[:10],
        }
        total = sum(len(v) for k, v in findings.items() if k not in ("open_questions",))
        self.append_log("lint", "health check",
                        f"{len(pages)} pages, {total} findings, {queue['notes_total']} notes and "
                        f"{len(uncompiled_sessions)} recent sessions not yet compiled")
        return {
            "pages": len(pages),
            "findings": {k: v for k, v in findings.items() if v},
            "ingest_queue": queue,
            "last_ingest": self.last_op("ingest"),
            "next_steps": _next_steps(findings, queue, len(pages)),
        }

    def brief(self, cwd: str | Path | None = None, max_chars: int = 1400) -> str:
        """A few lines for the start of a session: where the wiki is, and the '## Now' of the pages that match
        the working directory (a page matches when its name is one of the path's folder names). Empty string
        when there are no pages, so a hook prints nothing on a machine that has not built a wiki."""
        pages = self.pages()
        if not pages:
            return ""
        parts = [re.sub(r"[^a-z0-9]+", "-", part.lower()).strip("-") for part in Path(cwd or ".").parts]
        by_name = {p.name: p for p in pages}
        hits = [by_name[part] for part in dict.fromkeys(reversed(parts)) if part in by_name][:2]
        out = [f"goldfish wiki: {len(pages)} compiled pages at {self.root} (goldfish_wiki() for the index; "
               "read pages before raw notes; update the pages this session changes)."]
        budget = max_chars - len(out[0]) - 1  # each added block costs its text plus one newline
        for p in hits:
            if budget < 80:
                break
            now = _section(p.body, "Now")
            text = f"[[{p.name}]] {p.summary} (updated {p.updated})" + (f"\nNow:\n{now}" if now else "")
            if len(text) > budget:
                text = text[:max(budget - 1, 0)].rstrip() + "…"
            out.append(text)
            budget -= len(text) + 1
        return "\n".join(out)

    def status(self) -> dict[str, Any]:
        pages = self.pages()
        return {"root": str(self.root), "pages": len(pages), "last_ingest": self.last_op("ingest"),
                "last_lint": self.last_op("lint"),
                "by_category": {c: n for c in CATEGORIES if (n := sum(1 for p in pages if p.category == c))}}


def _next_steps(f: dict[str, list[str]], queue: dict[str, Any], n_pages: int) -> list[str]:
    steps = []
    if n_pages == 0:
        steps.append("The wiki is empty. Bootstrap it: read goldfish_recall() and create one page per project, "
                     "person and tool the notes describe, citing note:<name> sources.")
    if f["broken_links"]:
        steps.append("Create the missing pages behind broken [[links]], or remove the links.")
    if f["older_than_sources"]:
        steps.append("Re-read the newer notes cited by pages listed in older_than_sources and update those pages.")
    if queue["notes_total"]:
        steps.append(f"Ingest the {queue['notes_total']} notes no page cites yet (newest first): fold each into "
                     "the pages it touches and add it to their sources.")
    if queue["sessions"]:
        steps.append("Ingest the recent sessions no page cites: read each with goldfish_search, then update the "
                     "pages for its projects with what was decided and done (cite session:<id>).")
    if f["contradictions"]:
        steps.append("Resolve contradictions where a newer source settles them; otherwise leave both sides cited.")
    if f["orphans"]:
        steps.append("Link orphan pages from a related page's ## Related section.")
    if f["no_sources"]:
        steps.append("Add sources to pages that have none, or delete claims that cannot be sourced.")
    if f["stale"]:
        steps.append("Check stale pages against recent sessions; update ## Now or mark them as historical.")
    return steps


def _age(d: str) -> int | None:
    try:
        return (date.today() - date.fromisoformat(d)).days
    except ValueError:
        return None


def _neg(d: str) -> int:
    try:
        return -date.fromisoformat(d).toordinal()
    except ValueError:
        return 0
