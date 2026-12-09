#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
CONFIG_POINTER="${XDG_CONFIG_HOME:-${HOME}/.config}/product-hub/root"

resolve_repo_root() {
  if [[ -n "${PRODUCT_HUB_ROOT:-}" && -x "${PRODUCT_HUB_ROOT}/scripts/run-mcp.sh" ]]; then
    echo "${PRODUCT_HUB_ROOT}"
    return 0
  fi
  local candidate
  candidate="$(cd "${PLUGIN_DIR}/../.." 2>/dev/null && pwd || true)"
  if [[ -n "${candidate}" && -x "${candidate}/scripts/run-mcp.sh" ]]; then
    echo "${candidate}"
    return 0
  fi
  if [[ -f "${CONFIG_POINTER}" ]]; then
    candidate="$(tr -d '\r\n' < "${CONFIG_POINTER}")"
    if [[ -n "${candidate}" && -x "${candidate}/scripts/run-mcp.sh" ]]; then
      echo "${candidate}"
      return 0
    fi
  fi
  return 1
}

if ! REPO_ROOT="$(resolve_repo_root)"; then
  echo "product-hub plugin error: unable to locate product-hub repository root." >&2
  echo "Run scripts/install-claude-plugin.sh (or set PRODUCT_HUB_ROOT=/path/to/product-hub)." >&2
  exit 1
fi

exec "${REPO_ROOT}/scripts/run-mcp.sh"
