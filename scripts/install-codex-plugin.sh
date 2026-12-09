#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
CONFIG_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/product-hub"

if ! command -v codex >/dev/null 2>&1; then
  echo "Error: 'codex' CLI not found on PATH." >&2
  exit 1
fi

# Persist repo root pointer so Codex's cached copy of the plugin can locate scripts/run-mcp.sh.
mkdir -p "${CONFIG_DIR}"
printf '%s\n' "${ROOT_DIR}" > "${CONFIG_DIR}/root"

echo "Registering local Codex marketplace from ${ROOT_DIR} (preserving existing marketplaces)..."
codex plugin marketplace add "${ROOT_DIR}"

echo "Installing product-hub@product-hub-local..."
codex plugin add product-hub@product-hub-local

echo "Done! Start the backend with ${ROOT_DIR}/scripts/start-web.sh (default http://127.0.0.1:8765)."
echo "Override backend URL anytime with PRODUCT_HUB_URL=http://127.0.0.1:<port>."
