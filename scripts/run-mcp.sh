#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

PYTHON_BIN="${ROOT_DIR}/.venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "product-hub MCP error: virtualenv python not found at ${PYTHON_BIN}. Run 'uv sync' in ${ROOT_DIR} first." >&2
  exit 1
fi

export PYTHONPATH="${ROOT_DIR}:${ROOT_DIR}/mcp-server${PYTHONPATH:+:${PYTHONPATH}}"
export PRODUCT_HUB_URL="${PRODUCT_HUB_URL:-http://127.0.0.1:8765}"

exec "${PYTHON_BIN}" -m product_hub_mcp.server
