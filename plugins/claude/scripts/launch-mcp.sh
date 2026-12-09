#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
CONFIG_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/product-hub"
CONFIG_JSON="${CONFIG_DIR}/config.json"
LEGACY_ROOT_POINTER="${CONFIG_DIR}/root"

is_unresolved_placeholder() {
  local val="${1:-}"
  [[ -z "${val}" || "${val}" == *'${'*'}'* ]]
}

is_valid_repo_root() {
  local dir="${1:-}"
  [[ -n "${dir}" && -d "${dir}/mcp-server/product_hub_mcp" && -x "${dir}/scripts/run-mcp.sh" ]]
}

read_config_json_field() {
  local field="$1"
  [[ -f "${CONFIG_JSON}" ]] || return 1
  if command -v python3 >/dev/null 2>&1; then
    python3 - "${CONFIG_JSON}" "${field}" <<'PY' 2>/dev/null || return 1
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        data = json.load(fh)
    val = data.get(sys.argv[2]) if isinstance(data, dict) else None
    if isinstance(val, str) and val.strip():
        print(val.strip())
except Exception:
    sys.exit(1)
PY
    return 0
  fi
  return 1
}

resolve_repo_root() {
  if ! is_unresolved_placeholder "${PRODUCT_HUB_ROOT:-}" && is_valid_repo_root "${PRODUCT_HUB_ROOT}"; then
    echo "${PRODUCT_HUB_ROOT}"
    return 0
  fi

  local candidate
  candidate="$(cd "${PLUGIN_DIR}/../.." 2>/dev/null && pwd || true)"
  if is_valid_repo_root "${candidate}"; then
    echo "${candidate}"
    return 0
  fi

  candidate="$(read_config_json_field "root" || true)"
  if ! is_unresolved_placeholder "${candidate}" && is_valid_repo_root "${candidate}"; then
    echo "${candidate}"
    return 0
  fi

  if [[ -f "${LEGACY_ROOT_POINTER}" ]]; then
    candidate="$(tr -d '\r\n' < "${LEGACY_ROOT_POINTER}")"
    if ! is_unresolved_placeholder "${candidate}" && is_valid_repo_root "${candidate}"; then
      echo "${candidate}"
      return 0
    fi
  fi

  if is_valid_repo_root "/opt/product-hub"; then
    echo "/opt/product-hub"
    return 0
  fi

  return 1
}

resolve_backend_url() {
  if ! is_unresolved_placeholder "${PRODUCT_HUB_URL:-}"; then
    echo "${PRODUCT_HUB_URL}"
    return 0
  fi

  local candidate
  candidate="$(read_config_json_field "url" || true)"
  if ! is_unresolved_placeholder "${candidate}"; then
    echo "${candidate}"
    return 0
  fi

  echo "http://127.0.0.1:8765"
}

if ! REPO_ROOT="$(resolve_repo_root)"; then
  echo "product-hub plugin error: unable to locate product-hub repository root (expected mcp-server/product_hub_mcp and scripts/run-mcp.sh)." >&2
  echo "Set PRODUCT_HUB_ROOT=/path/to/product-hub, configure ${CONFIG_JSON} with {\"root\": \"/path/to/product-hub\"}, or re-run the plugin install script." >&2
  exit 1
fi

export PRODUCT_HUB_URL="$(resolve_backend_url)"

exec "${REPO_ROOT}/scripts/run-mcp.sh"
