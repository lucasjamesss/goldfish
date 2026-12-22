# Attribution

goldfish bundles one open-source project under `packages/` and adds its own code that puts it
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
- Local changes (`git log -- packages/brain` lists every one):
  - only the recorder is kept: the v1 importers, their settings, and the upstream launch material and docs are left out;
  - the DuckDB store is replaced by one SQLite file with an FTS5 index (`store.py`), which the
    recorder updates message by message and searches read without waiting;
  - `messages.py` decides what search sees: harness text and copies of other sessions' tool calls
    stay in the lake and out of the index;
  - hits are ranked again by the words they hold, how close together, and age, and near copies are dropped;
  - duplicate session files no longer pile up generations, a tick opens the index only for
    transcripts that changed, and Claude Code subagents are captured;
  - value-level secret redaction, and session digests for `goldfish_context`.

If you maintain brain-mcp and would like the attribution or the vendoring changed, please
open an issue.
