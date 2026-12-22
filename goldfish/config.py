from __future__ import annotations

import os
from pathlib import Path


def memory_home() -> Path:
    """Root directory for curated memory_notes .md files."""
    return Path(os.environ.get("GOLDFISH_MEMORY_HOME", "~/.goldfish/memory")).expanduser()


def wiki_home() -> Path:
    """Root directory for the compiled wiki (LLM-written pages, index.md, log.md, SCHEMA.md)."""
    return Path(os.environ.get("GOLDFISH_WIKI_HOME", "~/.goldfish/wiki")).expanduser()
