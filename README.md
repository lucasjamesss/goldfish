# goldfish

[![CI](https://github.com/lucasjamesss/goldfish/actions/workflows/ci.yml/badge.svg)](https://github.com/lucasjamesss/goldfish/actions/workflows/ci.yml)

goldfish is a local MCP server that gives AI coding agents one place to look things up: cited
search over your past Claude Code and Codex sessions, a digest of your newest sessions, a
small set of notes the agent keeps about you and your projects, and a wiki the agent compiles
from all of it and keeps current. It works with
Claude Code, Codex and the Claude desktop app.

Everything stays on your machine. At runtime goldfish makes no network calls.

## Why

Agents forget everything between sessions. The usual fixes each cover one part of the problem:
a transcript recorder, a session-summary plugin, a folder of notes. goldfish puts the three
behind one server, so the agent has one place to ask and you have one thing to install.

## How it works

```
  Claude Code      Codex      Claude desktop app
          \          |          /
           \         |         /     MCP over stdio
            v        v        v
              goldfish serve
            /        |        \
           v         v         v
     brain-mcp   claude-mem    notes ──────────┐
     ~/.brain    archive       ~/.goldfish/    │ compiled by the agent
        │        (optional,    memory          v
        │         read-only)                  wiki
        └───────────────────────────────────> ~/.goldfish/wiki
```

| Tier | Where the data lives | Tools |
|---|---|---|
| Transcript history | [brain-mcp](https://github.com/mordechaipotash/brain-mcp), vendored in `packages/brain`. It copies session files byte for byte into an append-only store under `~/.brain` and indexes what people and agents wrote in one SQLite file for full-text (BM25) search. | `goldfish_search`, `goldfish_read`, `goldfish_reflect` |
| Recent sessions | brain-mcp's message table: the newest sessions, each with its opening ask and latest reply, so it is never staler than the last recorder run. An old [claude-mem](https://github.com/thedotmack/claude-mem) SQLite database, if present, is opened read-only and appended as a labelled archive. | `goldfish_context` |
| Notes | Markdown files with frontmatter in `~/.goldfish/memory`, written by goldfish. | `goldfish_remember`, `goldfish_recall`, `goldfish_save_chat`, `goldfish_persona` |
| Wiki | Interlinked markdown pages in `~/.goldfish/wiki`, written by the agent from the tiers above; goldfish keeps the index, the log, sources and backlinks. See [The wiki](#the-wiki). | `goldfish_wiki`, `goldfish_wiki_write`, `goldfish_wiki_lint` |

**Capture.** brain-mcp adds Stop and SessionEnd hooks to `~/.claude/settings.json` that copy each
Claude Code turn into a spool. On macOS a LaunchAgent runs `brain-mcp record` every 60 seconds:
it indexes the spooled turns and scans `~/.codex/sessions` for Codex sessions. New turns become
searchable after the next run. The index is a cache: if it is missing, or an upgrade changes its format,
the next run builds it again from the store, which takes a few minutes for several gigabytes. Until then
`goldfish_search` says that there is no index yet and still returns notes and wiki pages.

**Notes.** Each note is one file, `<name>.md`. After every write goldfish regenerates two files:
`MEMORY.md`, a one-line index of the durable notes (types `user`, `feedback`, `project`,
`reference`), and `PERSONA.md`, the five newest `insight` notes in full. Chat summaries (type
`chat`) stay out of the index but are searchable.

## Tools

| Tool | What it does |
|---|---|
| `goldfish_search(query, agent?, limit?)` | Full-text search over recorded transcripts. Every hit is the passage that matches, with a citation (file, line, sha256 of the line) that can be checked against the source; no match returns an explicit abstention. The best 100 matches are ranked again by how many of the words they hold, how close together, how recent they are and who wrote them, and near copies of a better hit are left out. Up to three matching notes come back under `notes`, best match first, superseded notes last. |
| `goldfish_read(file, line, around?, max_chars?)` | The whole message behind a hit and the messages around it. |
| `goldfish_context(limit?)` | Newest Claude Code and Codex sessions from the recorder, each with its opening ask and latest reply. Old claude-mem summaries, if that database exists, are appended as an archive. |
| `goldfish_remember(name, description, type, content, supersedes?)` | Write or replace a note. `type` is one of `user`, `feedback`, `project`, `reference`, `insight`, `chat`. The name must be a plain file name: no slashes, no leading dot. `supersedes` lists older notes this one replaces: they stay on disk and searchable but leave `MEMORY.md`, and reading one points to its replacement. |
| `goldfish_recall(name?, query?, type?)` | Read one note, search notes by text, or list them, optionally by type. |
| `goldfish_save_chat(title, summary)` | Save a conversation summary as a `chat` note. Meant for chat apps that keep no transcripts on disk. |
| `goldfish_reflect(focus?, limit_per_query?)` | Cited excerpts of the user's own messages for 16 fixed phrases such as "I keep" or "tired of", or for one `focus` phrase. It returns evidence and draws no conclusions. |
| `goldfish_persona()` | The contents of `PERSONA.md`. |
| `goldfish_wiki(page?, query?)` | The compiled wiki. No arguments: the index and the latest log entries. `page`: one page with its sources and backlinks (`"schema"` returns the conventions). `query`: matching pages. |
| `goldfish_wiki_write(page, title, category, summary, content, sources?, op?)` | Create or replace a page. Sources are merged with the page's existing ones; `index.md` and `log.md` are updated; links to pages that do not exist are reported. |
| `goldfish_wiki_lint(stale_days?, recent_sessions?)` | Health check with no model call: broken links, orphans, pages without sources, pages older than a note they cite, stale pages, open contradictions. Also the ingest queue: notes and recent sessions no page cites yet. |
| `goldfish_status()` | Health of each tier: brain-mcp's freshness per capture lane, whether a claude-mem archive exists, and note counts (including superseded notes). |

The server's MCP instructions tell the agent how to use these. For example, it should save
corrections from the user as `feedback` notes, and in chat apps call `goldfish_recall` at the
start of a conversation and `goldfish_save_chat` before it ends.

## The wiki

The other tiers store raw material. Asked a question, an agent has to find the right fragments
and piece them together again, every time. The wiki is the compiled layer on top: the agent
writes a page per project, person, tool, decision or concept, links the pages, and updates them
as new sessions and notes arrive. The synthesis is done once and kept current. This is Andrej
Karpathy's [LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) pattern;
goldfish supplies the raw sources and the bookkeeping, the agent supplies the writing.

```
~/.goldfish/wiki/
  <page>.md    one page each: frontmatter (title, category, summary, dates, sources) and a body
               with sections such as Now, Details, Decisions, Contradictions, Open questions, Related
  index.md     generated catalog, one line per page, grouped by category
  log.md       append-only: "## [2026-01-02] ingest | Page title"
  SCHEMA.md    the conventions; written once, yours to edit
```

Three operations, all driven by the server's MCP instructions:

- **Query.** The agent reads `index.md`, opens the pages that fit, and falls back to notes and
  transcripts for what the pages lack. `goldfish_search` lists matching wiki pages before raw
  hits. A synthesis worth keeping is filed back as an `answer` page.
- **Ingest.** When a session decides or changes something that outlives it, the agent updates
  every page it touches and cites the source (`session:<id>`, `note:<name>`, `url:`, `file:`).
  A source that disagrees with a page is recorded under "Contradictions" with both sides cited.
- **Lint.** `goldfish_wiki_lint` reports what is broken, stale or unsourced and what has not
  been compiled yet, with the next steps in order. The check runs no model; fixing is the
  agent's work.

Pages are plain markdown with `[[links]]`, so the folder opens as an Obsidian vault, and
`git init` in it gives you history.

To start a wiki, ask the agent: "Run goldfish_wiki_lint and compile the ingest queue into wiki
pages." To give every Claude Code session a short brief (the page count, plus the "Now" section
of the page named after the folder you are working in), add a SessionStart hook to
`~/.claude/settings.json`:

```json
{"hooks": {"SessionStart": [{"hooks": [{"type": "command",
  "command": "~/.local/share/goldfish/.venv/bin/goldfish wiki brief --cwd \"$PWD\""}]}]}}
```

It prints nothing until the wiki has pages.

`integrations/skills/wiki-ingest` is a Claude Code skill that runs the whole upkeep pass (this
session, then the notes queue, the sessions queue and the lint findings). Link it once, then type
`/wiki-ingest`:

```bash
ln -s ~/.local/share/goldfish/integrations/skills/wiki-ingest ~/.claude/skills/wiki-ingest
```

## Requirements

- macOS. Linux works with one extra step (see [Limits](#limits)). Windows is not supported.
- git and [uv](https://docs.astral.sh/uv/). The installer installs uv if it is missing, and uv
  fetches Python 3.11 or newer if your system does not have it.

## Install

### One command (macOS)

```bash
curl -fsSL https://raw.githubusercontent.com/lucasjamesss/goldfish/cc85c18884a728832497f2479c64de62f241db51/install.sh | GOLDFISH_REF=cc85c18884a728832497f2479c64de62f241db51 bash
```

The command is pinned to one commit, so later pushes to this repository cannot change what it
installs. The installer:

1. fetches goldfish into `~/.local/share/goldfish` (set `GOLDFISH_HOME` to change this) and runs
   `uv sync`;
2. if the `claude` CLI is on your PATH, runs `brain-mcp install cc` (the Claude Code hooks and the
   60-second recorder job) and registers goldfish with `claude mcp add -s user`;
3. if the Claude desktop app is installed, adds goldfish to its `claude_desktop_config.json` and
   keeps the previous file as `claude_desktop_config.json.bak`.

Then quit Claude completely (Cmd+Q), open it again and ask it to run `goldfish_status`. Running
the installer again is safe.

You can also ask Claude Code to do it: "Install goldfish with the install command from
https://github.com/lucasjamesss/goldfish#install, then run goldfish_status."

### Claude Code, by hand

```bash
git clone https://github.com/lucasjamesss/goldfish.git
cd goldfish
uv sync
uv run --directory packages/brain brain-mcp install cc    # optional: transcript capture
claude mcp add goldfish -s user -- "$(command -v uv)" run --directory "$(pwd)" goldfish serve
```

### Codex

The installer does not register goldfish with Codex yet. Add it yourself:

```bash
codex mcp add goldfish -- "$(command -v uv)" run --directory ~/.local/share/goldfish goldfish serve
```

or in `~/.codex/config.toml`:

```toml
[mcp_servers.goldfish]
command = "/absolute/path/to/uv"
args = ["run", "--directory", "/absolute/path/to/goldfish", "goldfish", "serve"]
```

The recorder job also scans Codex sessions, so `goldfish_search` covers them once the job is
installed. `uv run --directory packages/brain brain-mcp install codex` installs the job without
the Claude Code hooks.

### One server for many sessions

Every session starts its own goldfish (about 60 MB each, uv included). If you keep many sessions open, run one shared
server and point the clients at it:

```bash
uv run goldfish serve --socket ~/.goldfish/goldfish.sock    # keep this running, for example as a LaunchAgent
```

and use `<install folder>/goldfish/connect.sh` as the server command. It joins the shared server (about 2 MB per
session) and starts a goldfish of its own when none is running. The socket is a file that only your user can
open; goldfish does not listen on a network.

### Other MCP clients

Any client that can start a stdio server can run goldfish. Use the absolute path to uv, because
desktop apps do not see your shell's PATH:

```json
{
  "mcpServers": {
    "goldfish": {
      "command": "/absolute/path/to/uv",
      "args": ["run", "--directory", "/absolute/path/to/goldfish", "goldfish", "serve"]
    }
  }
}
```

## Command line

Run these from the goldfish folder (`~/.local/share/goldfish` for the default install):

```bash
uv run goldfish status
uv run goldfish remember project-setup "How the dev env is set up" --type project --content "Use uv. Run tests with uv run pytest."
uv run goldfish recall project-setup
uv run goldfish recall --query "dev env"
uv run goldfish reflect --focus "decisions I keep reversing"
uv run goldfish persona
uv run goldfish wiki index
uv run goldfish wiki read my-project
uv run goldfish wiki write my-project --title "My project" --category project --summary "What it is." --file body.md --source note:project-setup
uv run goldfish wiki lint
uv run goldfish wiki log
uv run goldfish wiki brief --cwd ~/code/my-project
```

## Configuration

| Variable | Default | Used for |
|---|---|---|
| `GOLDFISH_MEMORY_HOME` | `~/.goldfish/memory` | Notes folder |
| `GOLDFISH_WIKI_HOME` | `~/.goldfish/wiki` | Wiki folder |
| `GOLDFISH_READ_ONLY` | unset | Set to `1` to serve only the read tools |
| `CLAUDE_MEM_DB` | `~/.claude-mem/claude-mem.db` | old claude-mem database, appended by `goldfish_context` as an archive if present |
| `BRAIN_HOME` | `~/.brain` | brain-mcp's transcript store and index |
| `GOLDFISH_HOME` | `~/.local/share/goldfish` | Install folder (installer and uninstaller) |
| `GOLDFISH_REF` | `master` | Branch, tag or commit the installer fetches |

## Noticing patterns (optional)

goldfish can help an agent notice your own recurring patterns: frustrations, habits, things you
keep saying you should do. This is how it works:

- `goldfish_reflect` returns cited excerpts of your own messages. It does not interpret them.
- If a pattern holds up across several citations, the agent may save it with
  `goldfish_remember(type="insight", ...)`, worded as a tentative observation tied to the
  evidence. Insights are kept apart from `user` facts because they are interpretations and should
  be revisited.
- `PERSONA.md` holds the five newest insights. Read it yourself (`uv run goldfish persona`) or let
  an agent read it with `goldfish_persona`.
- The server instructions tell agents to use this rarely and never as running commentary on you.
  Nothing runs in the background: `goldfish_reflect` only runs when an agent calls it.

If you don't want this, don't use `goldfish_reflect`, `goldfish_persona` or `type="insight"`.
Nothing else depends on them.

## Privacy

- All data stays on your machine: transcripts in `~/.brain`, notes in `~/.goldfish/memory`, wiki
  pages in `~/.goldfish/wiki`.
- brain-mcp keeps an exact copy of every recorded session, including anything sensitive that was
  pasted into one. `uv run --directory packages/brain brain-mcp scan-secrets` lists the
  credentials it finds without printing them, and `brain-mcp redact` replaces a line range with
  a tombstone.
- Notes are plain text files. Don't ask an agent to save passwords or card numbers.

## Limits

- Linux: brain-mcp does not install its recorder job. Until something runs `brain-mcp record`
  regularly (a systemd user timer or a cron job), captured turns are not indexed and
  `goldfish_search` finds nothing. The installer's desktop app step is macOS only.
- Windows is not supported.
- Transcript search is keyword search (BM25). There is no semantic or embedding search.
- `goldfish_context` reads the recorder, so a session shows up there only after the next
  `brain-mcp record` run (every 60 seconds on macOS).
- Chat apps such as the Claude desktop app write no transcripts to disk. There, goldfish only
  knows what the model saves with `goldfish_remember` and `goldfish_save_chat`.
- Note search reads every note file on each query. That is fine for hundreds of notes, not for
  very large stores.
- While the recorder rebuilds its index, reads wait for it, for up to 90 seconds.
- The installer does not set up Codex (see [Codex](#codex)).

## Uninstall

```bash
bash ~/.local/share/goldfish/uninstall.sh              # unregister and delete the install folder
bash ~/.local/share/goldfish/uninstall.sh --keep-code  # unregister only
```

This removes the Claude Code registration, the desktop app entry, and brain-mcp's hooks and
recorder job. Your notes (`~/.goldfish/memory`) and transcript store (`~/.brain`) are kept;
delete them yourself if you want them gone.

## Development

```bash
git clone https://github.com/lucasjamesss/goldfish.git
cd goldfish
uv sync
uv run ruff check .
uv run pytest                       # goldfish
uv run pytest packages/brain/tests  # vendored brain-mcp
```

The tests use temporary folders and never touch your real notes or transcripts. CI runs the same
commands on macOS and Linux.

## Repository layout

```
goldfish/              MCP server, CLI, claude-mem bridge, desktop config helper
memory_notes/          notes store: markdown files plus generated MEMORY.md and PERSONA.md
tests/                 goldfish's tests
packages/brain/        brain-mcp, vendored (MIT)
packages/claude-mem/   claude-mem, vendored (Apache-2.0); goldfish only reads its database
install.sh             installer
uninstall.sh           uninstaller
```

## Roadmap

Not started unless ticked:

- [x] One-command install and uninstall
- [x] `goldfish_reflect` and `insight` notes
- [ ] Register goldfish with Codex from `install.sh`
- [ ] `goldfish uninstall` as a CLI subcommand
- [ ] Ship goldfish as a Claude Code plugin (`.mcp.json` and `hooks.json`) instead of editing MCP config
- [ ] Keep `~/.goldfish/memory` in a local git repository so notes get version history
- [ ] Semantic search over notes and recent context
- [ ] Show brain-mcp's other capture lanes (Cursor, ChatGPT, Pi) in `goldfish_status`
- [ ] A small local dashboard to browse all three tiers
- [ ] Run `goldfish_reflect` on an opt-in schedule
- [ ] Flag or expire stale `insight` notes

Ideas and bug reports are welcome as issues.

## Credits and license

goldfish's own code is MIT licensed, see [LICENSE](LICENSE). brain-mcp (MIT, by Mordechai Potash)
and claude-mem (Apache-2.0, by Alex Newman) are vendored under `packages/` with their own
licenses. [ATTRIBUTION.md](ATTRIBUTION.md) lists the upstream versions and local changes.
