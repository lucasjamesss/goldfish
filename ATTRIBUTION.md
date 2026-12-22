# Attribution

goldfish bundles two open-source projects under `packages/` and adds its own code that puts them
behind one MCP server. The MIT license in [LICENSE](LICENSE) covers goldfish's own code only:
`goldfish/`, `memory_notes/`, `tests/`, the install scripts and the docs. Everything under
`packages/` keeps its upstream license.

## packages/brain: brain-mcp

- Upstream: [mordechaipotash/brain-mcp](https://github.com/mordechaipotash/brain-mcp), tag
  `v2.0.0-beta.3` (package version 2.0.0b3)
- Author: Mordechai Potash
- License: MIT, full text in `packages/brain/LICENSE`
- Used for: recording Claude Code and Codex transcripts, and the cited search behind
  `goldfish_search`, `goldfish_reflect` and the `brain` part of `goldfish_status`. goldfish
  installs it as a Python dependency from this folder.
- Local changes, all in `brain_mcp/recorder/` and its tests (`git log -- packages/brain` lists
  every one):
  - the DuckDB store is replaced by one SQLite file with an FTS5 index (`store.py`), which the
    recorder updates message by message and searches read without waiting;
  - `messages.py` decides what search sees: harness text and copies of other sessions' tool calls
    stay in the lake and out of the index;
  - hits are ranked again by the words they hold, how close together, and age, and near copies are dropped;
  - duplicate session files no longer pile up generations, a tick opens the index only for
    transcripts that changed, and Claude Code subagents are captured;
  - value-level secret redaction, and session digests for `goldfish_context`.

## packages/claude-mem: claude-mem

- Upstream: [thedotmack/claude-mem](https://github.com/thedotmack/claude-mem), commit `fae697a`
  (package version 13.15.2)
- Author: Alex Newman
- License: Apache License 2.0, full text in `packages/claude-mem/LICENSE` and
  `packages/claude-mem/NOTICE`
- Used for: its SQLite database only. `goldfish/context_bridge.py` opens
  `~/.claude-mem/claude-mem.db` read-only for `goldfish_context`. goldfish does not run
  claude-mem's hooks or worker and never writes to its database.
- Local changes: none to the files included. 14 upstream files are left out, among them the
  Docker setup and `plugin/.mcp.json`. One file is extra: `.codex-marketplace-install.json`,
  written by Codex's plugin installer, which records the upstream commit.

## LLM Wiki (idea only)

- Source: Andrej Karpathy, [LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)
- Used for: the design of the wiki tier (`goldfish/wiki.py`): raw sources, a wiki the LLM
  maintains, a schema file, and the ingest, query and lint operations with `index.md` and
  `log.md`. No code or text is copied; the gist describes a pattern and ships no code.

If you maintain either project and would like the attribution or the vendoring changed, please
open an issue.
