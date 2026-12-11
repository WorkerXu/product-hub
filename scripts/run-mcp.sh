#!/usr/bin/env bash
# @hidden: true
# @desc: Product Hub MCP stdio 内部入口脚本（供插件调用）
# @risk: read
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

PYTHON_BIN="${ROOT_DIR}/.venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "product-hub MCP error: virtualenv python not found at ${PYTHON_BIN}. Run 'uv sync' in ${ROOT_DIR} first." >&2
  exit 1
fi

export PYTHONPATH="${ROOT_DIR}:${ROOT_DIR}/mcp-server${PYTHONPATH:+:${PYTHONPATH}}"
# Strip unresolved template placeholders (e.g. ${user_config.product_hub_url}) so
# ProductHubClient can fall back cleanly to ~/.config/product-hub/config.json or default.
if [[ "${PRODUCT_HUB_URL:-}" == *'${'*'}'* ]]; then
  unset PRODUCT_HUB_URL
fi
if [[ -n "${PRODUCT_HUB_URL:-}" ]]; then
  export PRODUCT_HUB_URL
fi

exec "${PYTHON_BIN}" -m product_hub_mcp.server
