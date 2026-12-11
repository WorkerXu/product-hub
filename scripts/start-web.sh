#!/usr/bin/env bash
# @desc: 启动 Product Hub 本地后端与 Web 服务 (默认 127.0.0.1:8765)
# @risk: write
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PRODUCT_HUB_PYTHON:-$ROOT_DIR/.venv/bin/python}"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "Error: Python venv not found at $PYTHON_BIN. Run 'uv sync' inside $ROOT_DIR first." >&2
  exit 1
fi

HOST="${PRODUCT_HUB_HOST:-127.0.0.1}"
PORT="${PRODUCT_HUB_PORT:-8765}"
DATA_DIR="${PRODUCT_HUB_DATA_DIR:-$ROOT_DIR/data}"
DIST_DIR="${PRODUCT_HUB_DIST_DIR:-$ROOT_DIR/dist-web}"

export PYTHONPATH="${ROOT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"
cd "$ROOT_DIR"

exec "$PYTHON_BIN" -m backend.server \
  --host "$HOST" \
  --port "$PORT" \
  --data-dir "$DATA_DIR" \
  --dist-dir "$DIST_DIR" \
  "$@"
