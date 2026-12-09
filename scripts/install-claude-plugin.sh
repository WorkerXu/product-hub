#!/usr/bin/env bash
# @desc: 校验并安装/更新 Product Hub 的 Claude Code 本地插件
# @risk: write
# @args: [--url <PRODUCT_HUB_URL>] [--write-root]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
CONFIG_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/product-hub"
CONFIG_JSON="${CONFIG_DIR}/config.json"

CUSTOM_URL=""
WRITE_ROOT=false

usage() {
  cat <<'EOF'
Usage: scripts/install-claude-plugin.sh [--url <PRODUCT_HUB_URL>] [--write-root]

Options:
  --url <URL>     Persist Product Hub backend URL into ~/.config/product-hub/config.json
  --write-root    Also persist current repository root into ~/.config/product-hub/config.json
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
    --write-root)
      WRITE_ROOT=true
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

if ! command -v claude >/dev/null 2>&1; then
  echo "Error: 'claude' CLI not found on PATH." >&2
  exit 1
fi

if [[ -n "${CUSTOM_URL}" || "${WRITE_ROOT}" == "true" ]]; then
  mkdir -p "${CONFIG_DIR}"
  "${PYTHON_BIN}" - "${CONFIG_JSON}" "${CUSTOM_URL}" "${WRITE_ROOT}" "${ROOT_DIR}" <<'PY'
import json, sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
custom_url = sys.argv[2].strip()
write_root = sys.argv[3] == "true"
root_dir = sys.argv[4]

data = {}
if cfg_path.is_file():
    try:
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}

if custom_url:
    data["url"] = custom_url.rstrip("/")
if write_root:
    data["root"] = root_dir

cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  echo "Updated ${CONFIG_JSON}."
fi

echo "Validating Claude Code plugin and marketplace (--strict)..."
claude plugin validate --strict "${ROOT_DIR}/plugins/claude"
claude plugin validate --strict "${ROOT_DIR}"

echo "Registering/updating local Claude Code marketplace from ${ROOT_DIR}..."
EXISTING_CLAUDE_ROOT="$("${PYTHON_BIN}" - "${HOME}/.claude/plugins/known_marketplaces.json" <<'PY' 2>/dev/null || true
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
if not p.is_file():
    sys.exit(0)
try:
    data = json.loads(p.read_text(encoding="utf-8"))
    entry = data.get("product-hub-local") if isinstance(data, dict) else None
    if isinstance(entry, dict):
        src = entry.get("source")
        if isinstance(src, dict) and isinstance(src.get("path"), str):
            print(src["path"])
        elif isinstance(entry.get("installLocation"), str):
            print(entry["installLocation"])
except Exception:
    pass
PY
)"
if [[ -n "${EXISTING_CLAUDE_ROOT}" && "${EXISTING_CLAUDE_ROOT}" != "${ROOT_DIR}" ]]; then
  echo "Repointing product-hub-local marketplace from ${EXISTING_CLAUDE_ROOT} to ${ROOT_DIR}..."
  claude plugin marketplace remove product-hub-local
  claude plugin marketplace add "${ROOT_DIR}"
elif [[ -z "${EXISTING_CLAUDE_ROOT}" ]]; then
  claude plugin marketplace add "${ROOT_DIR}"
else
  claude plugin marketplace update product-hub-local
fi

echo "Installing/updating product-hub@product-hub-local..."
INSTALL_ARGS=(product-hub@product-hub-local)
if [[ -n "${CUSTOM_URL}" ]]; then
  INSTALL_ARGS=(--config "product_hub_url=${CUSTOM_URL%/}" product-hub@product-hub-local)
fi
if claude plugin list 2>/dev/null | grep -q "product-hub@product-hub-local"; then
  claude plugin update product-hub@product-hub-local || claude plugin install "${INSTALL_ARGS[@]}"
  if [[ -n "${CUSTOM_URL}" ]]; then
    claude plugin install "${INSTALL_ARGS[@]}" || true
  fi
else
  claude plugin install "${INSTALL_ARGS[@]}"
fi

echo "Done! Start the backend with ${ROOT_DIR}/scripts/start-web.sh (default http://127.0.0.1:8765)."
echo "Configure a custom backend URL via Claude plugin settings (product_hub_url), --url <URL>, or PRODUCT_HUB_URL."
echo "You can also load directly without marketplace install via:"
echo "  claude --plugin-dir ${ROOT_DIR}/plugins/claude"
