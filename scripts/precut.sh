#!/usr/bin/env sh
set -eu
ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
if [ -n "${PYTHONPATH:-}" ]; then export PYTHONPATH="$ROOT:$PYTHONPATH"; else export PYTHONPATH="$ROOT"; fi
PY="${PRECUT_PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then PY=python; fi
exec "$PY" -m precut "$@"

