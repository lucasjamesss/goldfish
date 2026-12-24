"""One transcript line in, one searchable message out.

The lake keeps every byte. This module decides what of it search should see: the text a
person or a model wrote, without the blocks the harness wrapped around it.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

# Blocks the harness puts into a user turn. The words around them are the user's.
_WRAPPERS = ("system-reminder|ide_opened_file|ide_selection|in-app-browser-context|environment_context|"
             "user_instructions|INSTRUCTIONS|local-command-caveat|local-command-stdout|command-name|"
             "command-message|recommended_plugins|hook_prompt|launch-selected-element|skill-format|"
             "external_codex_apps_open_page|image")
_WRAPPED = re.compile(rf"<({_WRAPPERS})\b[^>]*>.*?</\1>", re.S)
_TAGS = re.compile(r"</?(command-args|bash-input|bash-stdout|bash-stderr)>")
_PLACEHOLDERS = re.compile(r"\[(Image:|Image #|external unsupported block:)[^\]]*\]|"
                           r"\[Request interrupted by user[^\]]*\]|\[Your previous response had no visible output[^\]]*\]")

# Whole turns that repeat text held elsewhere: tool calls and results of sessions imported into
# Codex, claude-mem's observer sessions (the same, for Claude Code), transcripts pasted into a
# summariser, skill files. Together they were 60% of all messages.
_IMPORTED_TOOL = "[external_agent_tool_"
_COPIES = re.compile(r"\s*(\[MESSAGE FROM NON-USER SOURCE[^\n]*\n\s*)?"
                     r"(<observed_from_primary_session>|Hello memory agent|You are a Claude-Mem|"
                     r"--- MODE SWITCH: PROGRESS SUMMARY|You are summarising a Claude Code session|"
                     r"Base directory for this skill:|# AGENTS\.md instructions|Stop hook feedback:)")
# Replies written for a machine: claude-mem's observer, and Codex's judge of each command.
_MACHINE_REPLY = re.compile(r'\s*((```(xml)?\s*)?<(observation|summary)>\s*(<|Critical|learning)|\{"(risk_level|outcome)":)', re.I)
_IDE_REQUEST = "## My request for Codex:"  # everything above it lists open files and tabs
_EMPTY_REPLIES = re.compile(r"\s*(Not logged in · |No response requested\.|API Error|Prompt is too long|"
                            r"You've hit your session limit|Failed to authenticate)")


def clean(text: str, role: str) -> str:
    """The part of a turn worth searching. Empty when there is none."""
    if text.startswith(_IMPORTED_TOOL):
        return ""
    if role == "assistant":
        empty = _MACHINE_REPLY.match(text) or len(text) < 300 and _EMPTY_REPLIES.match(text)
        return "" if empty else text.strip()
    text = text.rpartition(_IDE_REQUEST)[2]
    text = _PLACEHOLDERS.sub("", _TAGS.sub("", _WRAPPED.sub("", text))).strip()
    return "" if _COPIES.match(text) else text  # after the wrappers: some copies arrive inside one


def _text_of(content) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str)
                         and b.get("type") in ("text", "input_text", "output_text"))
    return None


def _utc(ts) -> str | None:
    """ISO time in UTC with a fixed width, so that text order is time order."""
    if not isinstance(ts, str) or len(ts) < 19:
        return None
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat(
        timespec="milliseconds")


class Parser:
    """Turns one file's lines into messages. Holds the only state a dialect needs: Pi
    names its model once, in a line of its own, and later messages inherit it."""

    def __init__(self, agent: str, model: str | None = None):
        self.agent, self._model = agent, model

    def parse(self, raw: bytes) -> dict | None:
        """{agent, role, model, text, event_time} for a user or assistant turn with text, else None."""
        try:
            e = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(e, dict):
            return None
        kind, agent, model = e.get("type"), self.agent, None
        if agent == "cc":
            msg = e.get("message") if kind in ("user", "assistant") else None
            agent = "claude-code-subagent" if e.get("isSidechain") is True else "claude-code"
        elif agent == "codex":
            msg = e.get("payload") if kind == "response_item" else None
            if isinstance(msg, dict) and msg.get("type") != "message":
                return None
        else:  # pi
            if kind == "model_change":
                self._model = e.get("modelId") or self._model
            msg, model = (e.get("message") if kind == "message" else None), self._model
        if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
            return None
        text = _text_of(msg.get("content"))
        if not text:
            return None
        return {"agent": agent, "role": msg["role"], "model": msg.get("model") or model,
                "text": text, "event_time": _utc(e.get("timestamp"))}
