#!/usr/bin/env bash
# Start the chat-driven flight planner at http://127.0.0.1:8000
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
  .venv/bin/python -m playwright install chromium
fi
if [ "${1:-}" = "--setup-only" ]; then
  .venv/bin/pip install -q -r requirements.txt
  echo "Setup done. Run 'claude' in this folder to use the planner through Claude Code."
  exit 0
fi
if [ -z "${ANTHROPIC_API_KEY:-}" ] && [ -z "${ANTHROPIC_AUTH_TOKEN:-}" ] && ! command -v ant >/dev/null; then
  echo "Note: no ANTHROPIC_API_KEY set. Export one (or run 'ant auth login') so the planner can reach Claude."
fi
exec .venv/bin/uvicorn flightplanner.server:app --host 127.0.0.1 --port "${PORT:-8000}"
