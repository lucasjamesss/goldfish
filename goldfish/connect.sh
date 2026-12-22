#!/bin/sh
# Server command for an MCP client: use the shared goldfish (`goldfish serve --socket`) when it is
# running, and a goldfish of its own when it is not. nc fails before it reads anything if nobody listens.
nc -U "${GOLDFISH_SOCKET:-$HOME/.goldfish/goldfish.sock}" 2>/dev/null && exit 0
exec "$(dirname "$0")/../.venv/bin/goldfish" serve
