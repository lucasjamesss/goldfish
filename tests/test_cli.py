from __future__ import annotations

import json

import pytest

from goldfish import cli


def test_remember_and_recall(server, capsys):
    cli.main(["remember", "setup", "Dev env", "--type", "project", "--content", "Use uv."])
    assert json.loads(capsys.readouterr().out)["written"].endswith("setup.md")
    cli.main(["recall", "setup"])
    assert json.loads(capsys.readouterr().out)["body"] == "Use uv."
    cli.main(["recall", "--query", "uv"])
    assert [n["name"] for n in json.loads(capsys.readouterr().out)["notes"]] == ["setup"]


def test_status_prints_json(server, capsys):
    cli.main(["status"])
    assert set(json.loads(capsys.readouterr().out)) == {"brain", "claude_mem", "memory_notes", "persona", "wiki"}


def test_persona_without_insights(server, capsys):
    cli.main(["persona"])
    assert "no persona notes" in capsys.readouterr().out


def test_a_command_is_required():
    with pytest.raises(SystemExit) as exc:
        cli.main([])
    assert exc.value.code == 2


def test_help_describes_the_tool(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "MCP server" in capsys.readouterr().out
