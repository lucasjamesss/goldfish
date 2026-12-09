from __future__ import annotations

import json
import subprocess
import sys

from goldfish import desktop_config

ENTRY = {"command": "/opt/uv", "args": ["run", "--directory", "/opt/goldfish", "goldfish", "serve"]}


def test_register_creates_the_config(tmp_path):
    cfg = tmp_path / "claude_desktop_config.json"
    desktop_config.register(cfg, "/opt/uv", "/opt/goldfish")
    assert json.loads(cfg.read_text()) == {"mcpServers": {"goldfish": ENTRY}}
    assert not cfg.with_suffix(".json.bak").exists()


def test_register_keeps_other_settings_and_backs_up(tmp_path):
    cfg = tmp_path / "claude_desktop_config.json"
    original = {"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}
    cfg.write_text(json.dumps(original))
    desktop_config.register(cfg, "/opt/uv", "/opt/goldfish")
    assert json.loads(cfg.read_text()) == {"mcpServers": {"other": {"command": "x"}, "goldfish": ENTRY},
                                           "theme": "dark"}
    assert json.loads(cfg.with_suffix(".json.bak").read_text()) == original


def test_unregister_removes_only_goldfish(tmp_path):
    cfg = tmp_path / "claude_desktop_config.json"
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}, "goldfish": ENTRY}, "theme": "dark"}))
    desktop_config.unregister(cfg)
    assert json.loads(cfg.read_text()) == {"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}


def test_unregister_when_not_registered(tmp_path, capsys):
    cfg = tmp_path / "claude_desktop_config.json"
    cfg.write_text(json.dumps({"mcpServers": {}}))
    desktop_config.unregister(cfg)
    assert "was not registered" in capsys.readouterr().out
    desktop_config.unregister(tmp_path / "missing.json")
    assert "nothing to remove" in capsys.readouterr().out


def test_command_line_usage(tmp_path):
    cfg = tmp_path / "claude_desktop_config.json"
    run = [sys.executable, "-m", "goldfish.desktop_config"]
    bad = subprocess.run(run, capture_output=True, text=True)
    assert bad.returncode == 1 and "Usage:" in bad.stderr
    assert subprocess.run([*run, str(cfg), "/opt/uv", "/opt/goldfish"], capture_output=True).returncode == 0
    assert json.loads(cfg.read_text()) == {"mcpServers": {"goldfish": ENTRY}}
    assert subprocess.run([*run, "--remove", str(cfg)], capture_output=True).returncode == 0
    assert json.loads(cfg.read_text()) == {"mcpServers": {}}
