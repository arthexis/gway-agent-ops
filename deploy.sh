#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ "$(id -u)" -eq 0 ]; then
  echo 'Run deploy.sh as the intended non-root Agent Ops owner.' >&2
  exit 1
fi
# Use the owner source, then publish the root-managed MCP manifest under the
# same installer lock as the release pointers. Accept only after live MCP health.
PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m gway_agent_ops.release_deploy --source "$ROOT" --publish-mcp --verify-live-mcp "$@"
