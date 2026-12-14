"""Shared test setup.

goldfish.server builds its notes store at import time from GOLDFISH_MEMORY_HOME, and
brain-mcp reads BRAIN_HOME. Every data path points at a throwaway folder before anything
imports goldfish, so the tests never read or write a real memory store or transcript lake.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

import pytest

_SANDBOX = tempfile.mkdtemp(prefix="goldfish-tests-")
atexit.register(shutil.rmtree, _SANDBOX, ignore_errors=True)
os.environ["GOLDFISH_MEMORY_HOME"] = os.path.join(_SANDBOX, "memory")
os.environ["GOLDFISH_WIKI_HOME"] = os.path.join(_SANDBOX, "wiki")
os.environ["BRAIN_HOME"] = os.path.join(_SANDBOX, "brain")
os.environ["CLAUDE_MEM_DB"] = os.path.join(_SANDBOX, "claude-mem.db")


@pytest.fixture
def store(tmp_path):
    """An empty notes store in a temporary folder."""
    from memory_notes import MemoryStore

    return MemoryStore(tmp_path / "memory")


@pytest.fixture
def server(tmp_path, monkeypatch):
    """goldfish.server with an empty notes store, no transcript DB and no claude-mem DB."""
    from goldfish import server as srv
    from memory_notes import MemoryStore

    monkeypatch.setenv("BRAIN_HOME", str(tmp_path / "brain"))
    monkeypatch.setenv("CLAUDE_MEM_DB", str(tmp_path / "claude-mem.db"))
    monkeypatch.setattr(srv, "_store", MemoryStore(tmp_path / "memory"))
    from goldfish.wiki import WikiStore

    monkeypatch.setattr(srv, "_wiki", WikiStore(tmp_path / "wiki"))
    return srv
