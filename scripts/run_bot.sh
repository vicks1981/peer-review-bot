#!/bin/sh
# POSIX wrapper for running one pass of peer-review-bot from cron or launchd.
# Deliberately never sources the .env file in the shell; Python parses KEY=VALUE directly.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 not found on PATH" >&2
  exit 127
fi

CONFIG_FILE="${PEER_REVIEW_CONFIG:-$HOME/.peer-review-bot/config.env}"
if [ ! -f "$CONFIG_FILE" ]; then
  echo "error: config file not found at $CONFIG_FILE (set PEER_REVIEW_CONFIG or pass --config)" >&2
  exit 2
fi

PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONPATH

exec python3 -m peer_review_bot --config "$CONFIG_FILE" "$@"
