#!/bin/sh
# Server command for an MCP client: every client on this machine shares one goldfish process, which the
# first client starts. nc fails before it reads anything when nobody listens, so nothing a client sent is lost.
socket="${GOLDFISH_SOCKET:-$HOME/.goldfish/goldfish.sock}"
goldfish="$(cd "$(dirname "$0")/.." && pwd)/.venv/bin/goldfish"
nc -U "$socket" 2>/dev/null && exit 0
nohup "$goldfish" serve --socket "$socket" </dev/null >/dev/null 2>&1 &
for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 0.5
    nc -U "$socket" 2>/dev/null && exit 0
done
exec "$goldfish" serve
