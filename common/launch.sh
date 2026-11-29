#!/usr/bin/env bash
# usage: launch.sh <playground-dir>   (shared venv lives at the repo root)
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PG="$(cd "$1" && pwd)"
[ -d "$ROOT/.venv" ] || { python3 -m venv "$ROOT/.venv" && "$ROOT/.venv/bin/pip" install -q -r "$ROOT/requirements.txt"; }
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
cd "$PG"
exec "$ROOT/.venv/bin/uvicorn" app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
