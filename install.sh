#!/usr/bin/env bash
# One-shot install: venv, deps, Chromium, register the "sps" MCP server with Claude Code.
# Works on macOS, Linux/WSL and Windows Git Bash. Re-runnable.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

# --- python >= 3.11
PY=""
for c in python3.13 python3.12 python3.11 python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' 2>/dev/null; then PY="$c"; break; fi
done
[[ -n "$PY" ]] || { echo "ERROR: Python 3.11+ not found. Install it from python.org and re-run."; exit 1; }

# --- claude cli
command -v claude >/dev/null 2>&1 || { echo "ERROR: 'claude' CLI not on PATH. Install Claude Code first."; exit 1; }

# --- venv (Windows venvs use Scripts/, others bin/)
[[ -d .venv ]] || "$PY" -m venv .venv
if [[ -d .venv/Scripts ]]; then BIN="$DIR/.venv/Scripts"; EXE="$BIN/sps-mcp.exe"; else BIN="$DIR/.venv/bin"; EXE="$BIN/sps-mcp"; fi
"$BIN/python" -m pip install -q --upgrade pip
"$BIN/python" -m pip install -q -e .
"$BIN/python" -m playwright install chromium

if [[ "$(uname -s)" == "Linux" ]]; then
  if ! "$BIN/python" - <<'PY' 2>/dev/null
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(headless=True); b.close()
PY
  then
    echo "NOTE: Chromium needs system libraries. Run:  sudo apt-get install -y libnspr4 libnss3 libasound2t64"
  fi
fi

# --- register with Claude Code (user scope = available in every project)
claude mcp remove sps -s user >/dev/null 2>&1 || true
claude mcp add --scope user sps -- "$EXE"
echo
echo "Installed. Restart Claude Code (or run /mcp) and say: \"log me in to SPS\"."
