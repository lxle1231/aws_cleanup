#!/usr/bin/env bash
# Set up (first run only) and start AWS Cleanup on http://127.0.0.1:8765
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi
exec .venv/bin/python -m app "$@"
