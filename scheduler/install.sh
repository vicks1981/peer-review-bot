#!/bin/sh
# Install or update the macOS login-session (Aqua) LaunchAgent for peer-review-bot.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 not found on PATH" >&2
  exit 127
fi

PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONPATH

exec python3 "$SCRIPT_DIR/make_agent.py" --repo-root "$REPO_ROOT" --install "$@"
