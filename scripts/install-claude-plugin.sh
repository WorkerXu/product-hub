#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
CONFIG_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/product-hub"

if ! command -v claude >/dev/null 2>&1; then
  echo "Error: 'claude' CLI not found on PATH." >&2
  exit 1
fi

# Persist repo root pointer so cached plugin copies can locate scripts/run-mcp.sh.
mkdir -p "${CONFIG_DIR}"
printf '%s\n' "${ROOT_DIR}" > "${CONFIG_DIR}/root"

echo "Validating Claude Code plugin..."
claude plugin validate "${ROOT_DIR}/plugins/claude"

echo "Registering local Claude Code marketplace from ${ROOT_DIR}..."
claude plugin marketplace add "${ROOT_DIR}"

echo "Installing product-hub@product-hub-local..."
claude plugin install product-hub@product-hub-local

echo "Done! You can also load directly without marketplace install via:"
echo "  claude --plugin-dir ${ROOT_DIR}/plugins/claude"
