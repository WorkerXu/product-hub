#!/usr/bin/env bash
# @desc: 同步 shared 插件技能与 MCP 启动脚本到 Claude/Codex 插件目录
# @risk: write
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

SHARED_SKILL="${ROOT_DIR}/plugins/shared/skills/product-hub-dataflow/SKILL.md"
SHARED_LAUNCHER="${ROOT_DIR}/plugins/shared/scripts/launch-mcp.sh"

if [[ ! -f "${SHARED_SKILL}" ]]; then
  echo "Error: shared skill not found at ${SHARED_SKILL}" >&2
  exit 1
fi
if [[ ! -f "${SHARED_LAUNCHER}" ]]; then
  echo "Error: shared launcher not found at ${SHARED_LAUNCHER}" >&2
  exit 1
fi

chmod +x "${SHARED_LAUNCHER}"

for target in claude codex; do
  skill_dest="${ROOT_DIR}/plugins/${target}/skills/product-hub-dataflow/SKILL.md"
  launcher_dest="${ROOT_DIR}/plugins/${target}/scripts/launch-mcp.sh"
  mkdir -p "$(dirname "${skill_dest}")" "$(dirname "${launcher_dest}")"
  # Copy regular files (not symlinks) so cached/distributed plugin copies stay self-contained.
  rm -f "${skill_dest}" "${launcher_dest}"
  cp -f "${SHARED_SKILL}" "${skill_dest}"
  cp -f "${SHARED_LAUNCHER}" "${launcher_dest}"
  chmod +x "${launcher_dest}"
done

echo "Synced shared plugin assets into plugins/claude and plugins/codex."
