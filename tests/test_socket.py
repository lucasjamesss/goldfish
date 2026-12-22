"""One shared server process, many clients."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


async def _client(path: Path, note: str) -> dict:
    reader, writer = await asyncio.open_unix_connection(path)
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "goldfish_recall", "arguments": {"name": note}}}
    for message in (INITIALIZE, {"jsonrpc": "2.0", "method": "notifications/initialized"}, call):
        writer.write(json.dumps(message).encode() + b"\n")
    answers = {(a := json.loads(await reader.readline()))["id"]: a["result"] for _ in range(2)}
    writer.close()
    return answers


def test_clients_share_one_server_and_keep_their_own_sessions(server):
    async def run() -> list[dict]:
        with tempfile.TemporaryDirectory(dir="/tmp") as d:  # a socket path must be short
            path = Path(d) / "g.sock"
            with socket.socket(socket.AF_UNIX) as crashed:
                crashed.bind(str(path))  # its file stays behind, with nobody listening
            task = asyncio.create_task(server.serve_socket(path))
            while stat.S_IMODE(path.stat().st_mode) != 0o600:
                await asyncio.sleep(0.01)
            with pytest.raises(SystemExit, match="already serves"):
                await server.serve_socket(path)  # a second server must not take the clients of the first
            gone, away = await asyncio.open_unix_connection(path)
            away.close()  # a client that leaves at once must not disturb the others
            try:
                return await asyncio.wait_for(asyncio.gather(*(_client(path, f"note-{i}") for i in range(5))), 20)
            finally:
                task.cancel()

    for i in range(5):
        server.goldfish_remember(f"note-{i}", "d", "project", f"body {i}")
    for i, answers in enumerate(asyncio.run(run())):
        assert answers[1]["serverInfo"]["name"] == "goldfish"
        assert json.loads(answers[2]["content"][0]["text"])["body"] == f"body {i}"


def test_a_file_that_is_not_a_socket_is_left_alone(server, tmp_path):
    notes = tmp_path / "notes.txt"
    notes.write_text("mine")
    with pytest.raises(SystemExit, match="not a socket"):
        asyncio.run(server.serve_socket(notes))
    assert notes.read_text() == "mine"


def _pids(command: str) -> list[int]:
    return [int(p) for p in subprocess.run(["pgrep", "-f", command], text=True, stdout=subprocess.PIPE).stdout.split()]


@pytest.mark.skipif(sys.platform == "win32" or not Path(sys.prefix, "bin", "goldfish").exists(), reason="needs the installed command")
def test_the_first_client_starts_the_server_and_the_next_ones_join_it(tmp_path):
    script = Path(__file__).parents[1] / "goldfish" / "connect.sh"
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        env = {**os.environ, "HOME": d, "GOLDFISH_SOCKET": f"{d}/g.sock"}
        clients = [subprocess.Popen(["sh", str(script)], env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                   for _ in range(3)]
        try:
            for c in clients:
                c.stdin.write(json.dumps(INITIALIZE) + "\n")
                c.stdin.flush()
            for c in clients:
                assert json.loads(c.stdout.readline())["result"]["serverInfo"]["name"] == "goldfish"
            deadline = time.monotonic() + 10
            while len(_pids(f"serve --socket {d}/g.sock")) != 1:  # the ones that came too late are leaving
                assert time.monotonic() < deadline
                time.sleep(0.1)
        finally:
            for c in clients:
                c.kill()
            for pid in _pids(f"serve --socket {d}/g.sock"):
                os.kill(pid, signal.SIGTERM)
