#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PY_BIN="${SCRIPT_DIR}/venv/bin/python"
if [[ ! -x "$PY_BIN" ]]; then
  PY_BIN="$(command -v python3)"
fi

exec "$PY_BIN" "${SCRIPT_DIR}/scripts/eod_collect.py" --repo-root "$SCRIPT_DIR" "$@"
