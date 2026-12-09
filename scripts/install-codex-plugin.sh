#!/usr/bin/env bash
# @desc: 注册并安装/更新 Product Hub 的 Codex 本地插件
# @risk: write
# @args: [--url <PRODUCT_HUB_URL>]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
CONFIG_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/product-hub"
CONFIG_JSON="${CONFIG_DIR}/config.json"

CUSTOM_URL=""

usage() {
  cat <<'EOF'
Usage: scripts/install-codex-plugin.sh [--url <PRODUCT_HUB_URL>]

Options:
  --url <URL>     Persist Product Hub backend URL into ~/.config/product-hub/config.json
  -h, --help      Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --url)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "Error: --url requires a non-empty URL argument." >&2
        exit 2
      fi
      CUSTOM_URL="$2"
      shift 2
      ;;
    --url=*)
      CUSTOM_URL="${1#--url=}"
      if [[ -z "${CUSTOM_URL}" ]]; then
        echo "Error: --url requires a non-empty URL argument." >&2
        exit 2
      fi
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown argument '$1'." >&2
      usage >&2
      exit 2
      ;;
  esac
done

PYTHON_BIN="${ROOT_DIR}/.venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "Error: virtualenv python not found at ${PYTHON_BIN}." >&2
  echo "Run 'uv sync' (or 'uv sync --extra dev') in ${ROOT_DIR} first." >&2
  exit 1
fi

if [[ "${ROOT_DIR}" == *"/.t3/worktrees/"* ]]; then
  echo "Warning: installing from an ephemeral worktree path (${ROOT_DIR})." >&2
  echo "For durable installs, consider running from /opt/product-hub or your main repository checkout." >&2
fi

if ! command -v codex >/dev/null 2>&1; then
  echo "Error: 'codex' CLI not found on PATH." >&2
  exit 1
fi

# Always persist repo root into config.json (and legacy root pointer) because Codex
# copies plugin files into ~/.codex/plugins/cache/... where ../.. cannot find the repo.
mkdir -p "${CONFIG_DIR}"
"${PYTHON_BIN}" - "${CONFIG_JSON}" "${ROOT_DIR}" "${CUSTOM_URL}" <<'PY'
import json, sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
root_dir = sys.argv[2]
custom_url = sys.argv[3].strip()

data = {}
if cfg_path.is_file():
    try:
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}

data["root"] = root_dir
if custom_url:
    data["url"] = custom_url.rstrip("/")

cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
printf '%s\n' "${ROOT_DIR}" > "${CONFIG_DIR}/root"
echo "Persisted repository root into ${CONFIG_JSON} (and legacy ${CONFIG_DIR}/root)."

echo "Registering local Codex marketplace from ${ROOT_DIR} (non-destructive to other marketplaces)..."
EXISTING_MKT_ROOT="$(codex plugin marketplace list 2>/dev/null | awk '$1 == "product-hub-local" { $1=""; sub(/^[[:space:]]+/, ""); print; exit }' || true)"
if [[ -n "${EXISTING_MKT_ROOT}" && "${EXISTING_MKT_ROOT}" != "${ROOT_DIR}" ]]; then
  echo "Repointing product-hub-local marketplace from ${EXISTING_MKT_ROOT} to ${ROOT_DIR}..."
  codex plugin marketplace remove product-hub-local
  codex plugin marketplace add "${ROOT_DIR}"
elif [[ -z "${EXISTING_MKT_ROOT}" ]]; then
  codex plugin marketplace add "${ROOT_DIR}"
else
  echo "Marketplace product-hub-local already points to ${ROOT_DIR}."
fi

echo "Installing/refreshing product-hub@product-hub-local..."
codex plugin remove product-hub@product-hub-local >/dev/null 2>&1 || true
codex plugin add product-hub@product-hub-local

echo "Done! Start the backend with ${ROOT_DIR}/scripts/start-web.sh (default http://127.0.0.1:8765)."
echo "Override backend URL anytime via --url <URL>, ${CONFIG_JSON} (\"url\"), or PRODUCT_HUB_URL."
