"""The README's one-line install is pinned to a commit, so it stays behind when tools are added.

These tests compare the tools the README names with the server and with that pinned commit.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text()
SERVER = "goldfish/server.py"


def tools_in(source: str) -> set[str]:
    return set(re.findall(r"^def (goldfish_\w+)\(", source, re.M))


def tools_in_readme() -> set[str]:
    return set(re.findall(r"^\| `(goldfish_\w+)\(", README, re.M))


def pinned_commit() -> str:
    command = next(line for line in README.splitlines() if line.startswith("curl ") and "GOLDFISH_REF=" in line)
    script = re.search(r"/goldfish/([0-9a-f]{40})/install\.sh", command)
    ref = re.search(r"GOLDFISH_REF=([0-9a-f]{40})\b", command)
    assert script and ref, "the install command must name a full commit twice"
    assert script[1] == ref[1], "the installer and the version it installs are different commits"
    return ref[1]


def test_readme_names_every_tool():
    assert tools_in_readme() == tools_in((ROOT / SERVER).read_text())


def test_install_command_has_every_tool_in_the_readme():
    pin = pinned_commit()
    shown = subprocess.run(["git", "-C", str(ROOT), "show", f"{pin}:{SERVER}"], capture_output=True, text=True)
    if shown.returncode and not os.environ.get("CI"):
        pytest.skip(f"commit {pin[:7]} is not in this clone")
    assert shown.returncode == 0, shown.stderr
    missing = tools_in_readme() - tools_in(shown.stdout)
    assert not missing, f"the install command gives a version without {sorted(missing)}: pin it to a newer commit"
