"""Plugin metadata & downloadable official plugin bundle routes (`/desktop/plugins/*`)."""

from __future__ import annotations

import io
import json
from pathlib import Path
import re
from typing import Any
import zipfile

from fastapi import APIRouter, HTTPException, Query, Response

_SKIP_PARTS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".git", ".venv", "node_modules"})
_SKIP_SUFFIXES = (".pyc", ".pyo", ".db", ".db-wal", ".db-shm", ".sqlite", ".log")
_URL_RE = re.compile(r"^https?://[^\s\x00-\x1f\x7f]{1,500}$")
_DEFAULT_PUBLIC_URL = "https://product-hub.xtmzb127896.space"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _read_plugin_meta(root: Path, target: str) -> dict[str, Any]:
    manifest_rel = (
        Path("plugins/claude/.claude-plugin/plugin.json")
        if target == "claude"
        else Path("plugins/codex/.codex-plugin/plugin.json")
    )
    data = _read_json(root / manifest_rel)
    available = (root / manifest_rel).is_file()
    return {
        "available": available,
        "version": str(data.get("version") or "0.1.0"),
        "repository": str(data.get("repository") or "https://github.com/WorkerXu/product-hub"),
    }


def _sanitize_backend_url(raw: str | None) -> str:
    if not raw or not raw.strip():
        return _DEFAULT_PUBLIC_URL
    cleaned = raw.strip().rstrip("/")
    if not _URL_RE.match(cleaned):
        raise HTTPException(status_code=400, detail="后端地址必须以 http:// 或 https:// 开头。")
    return cleaned


def _add_path_to_zip(
    zf: zipfile.ZipFile,
    base_root: Path,
    rel_path: Path,
    *,
    prefix: str = "product-hub",
    skip_relpaths: set[str] | None = None,
) -> None:
    full = base_root / rel_path
    if not full.exists():
        return
    if full.is_file():
        rel_posix = rel_path.as_posix()
        if skip_relpaths and rel_posix in skip_relpaths:
            return
        if full.suffix.lower() in _SKIP_SUFFIXES:
            return
        arcname = f"{prefix}/{rel_posix}"
        st = full.stat()
        zi = zipfile.ZipInfo(arcname)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.external_attr = (st.st_mode & 0xFFFF) << 16
        zf.writestr(zi, full.read_bytes())
        return
    for child in sorted(full.rglob("*")):
        if not child.is_file():
            continue
        rel = child.relative_to(base_root)
        if any(part in _SKIP_PARTS for part in rel.parts):
            continue
        if child.suffix.lower() in _SKIP_SUFFIXES:
            continue
        _add_path_to_zip(zf, base_root, rel, prefix=prefix, skip_relpaths=skip_relpaths)


def build_plugin_zip(app_root: Path, target: str, backend_url: str) -> bytes:
    """Build a self-contained official Claude Code or Codex plugin archive (HTTP MCP, zero local Python deps)."""
    if target not in ("claude", "codex"):
        raise HTTPException(status_code=404, detail=f"未知插件类型: {target}")

    plugin_dir = app_root / "plugins" / target
    if not plugin_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"未找到 {target} 插件目录。")

    mcp_endpoint = f"{backend_url}/mcp"
    override_relpaths = {f"plugins/{target}/.mcp.json"}
    if target == "claude":
        override_relpaths.add("plugins/claude/.claude-plugin/plugin.json")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        include_paths = [
            Path("plugins") / target,
            Path(".claude-plugin/marketplace.json") if target == "claude" else Path(".agents/plugins/marketplace.json"),
            Path("LICENSE"),
            Path("LICENSE.zh-CN.md"),
        ]
        for rel in include_paths:
            _add_path_to_zip(zf, app_root, rel, skip_relpaths=override_relpaths)

        if target == "claude":
            plugin_manifest = _read_json(app_root / "plugins/claude/.claude-plugin/plugin.json")
            user_cfg = plugin_manifest.get("userConfig")
            if isinstance(user_cfg, dict) and isinstance(user_cfg.get("product_hub_url"), dict):
                user_cfg["product_hub_url"]["default"] = backend_url
            zf.writestr(
                "product-hub/plugins/claude/.claude-plugin/plugin.json",
                json.dumps(plugin_manifest, ensure_ascii=False, indent=2) + "\n",
            )
            claude_mcp = {
                "mcpServers": {
                    "product-hub": {
                        "type": "http",
                        "url": "${user_config.product_hub_url}/mcp",
                    }
                }
            }
            zf.writestr(
                "product-hub/plugins/claude/.mcp.json",
                json.dumps(claude_mcp, ensure_ascii=False, indent=2) + "\n",
            )
            install_md = (
                "# Product Hub · Claude Code 官方插件安装指南\n\n"
                f"该插件通过远程 Streamable HTTP MCP 直连 `{mcp_endpoint}`，客户端无需安装 Python 或 clone 源码。\n\n"
                "## 从解压目录安装（官方 CLI）\n\n"
                "```bash\n"
                "claude plugin marketplace add ./product-hub\n"
                f"claude plugin install product-hub@product-hub-local --config product_hub_url={backend_url}\n"
                "```\n\n"
                "## 或在 Claude Code 对话中安装\n\n"
                "```text\n"
                "/plugin marketplace add ./product-hub\n"
                "/plugin install product-hub@product-hub-local\n"
                "```\n\n"
                "后续可通过 `/plugin configure` 随时修改 `product_hub_url`。\n"
            )
        else:
            codex_mcp = {
                "mcpServers": {
                    "product-hub": {
                        "type": "http",
                        "url": mcp_endpoint,
                    }
                }
            }
            zf.writestr(
                "product-hub/plugins/codex/.mcp.json",
                json.dumps(codex_mcp, ensure_ascii=False, indent=2) + "\n",
            )
            install_md = (
                "# Product Hub · Codex 官方插件安装指南\n\n"
                f"该插件通过远程 Streamable HTTP MCP 直连 `{mcp_endpoint}`，客户端无需安装 Python 或 clone 源码。\n\n"
                "## 从解压目录安装（官方 CLI）\n\n"
                "```bash\n"
                "codex plugin marketplace add ./product-hub\n"
                "codex plugin add product-hub@product-hub-local\n"
                "```\n\n"
                "## 或仅添加远程 MCP（单行命令）\n\n"
                "```bash\n"
                f"codex mcp add product-hub --url {mcp_endpoint}\n"
                "```\n"
            )

        zf.writestr("product-hub/INSTALL.md", install_md)

    return buf.getvalue()


def create_plugin_router(app_root: Path) -> APIRouter:
    router = APIRouter(prefix="/desktop/plugins", tags=["plugins"])

    @router.get("/info")
    async def get_plugin_info() -> dict[str, Any]:
        claude_meta = _read_plugin_meta(app_root, "claude")
        codex_meta = _read_plugin_meta(app_root, "codex")
        claude_mkt = _read_json(app_root / ".claude-plugin/marketplace.json")
        codex_mkt = _read_json(app_root / ".agents/plugins/marketplace.json")
        repo = claude_meta.get("repository") or codex_meta.get("repository") or "https://github.com/WorkerXu/product-hub"
        github_slug = repo.rstrip("/").replace("https://github.com/", "").replace(".git", "")
        return {
            "installRoot": str(app_root),
            "repository": repo,
            "githubRepo": github_slug,
            "mcpPath": "/mcp",
            "version": claude_meta.get("version") or codex_meta.get("version") or "0.1.0",
            "plugins": {
                "claude": {
                    "available": claude_meta["available"],
                    "version": claude_meta["version"],
                    "marketplace": str(claude_mkt.get("name") or "product-hub-local"),
                    "pluginSpec": f"product-hub@{claude_mkt.get('name') or 'product-hub-local'}",
                },
                "codex": {
                    "available": codex_meta["available"],
                    "version": codex_meta["version"],
                    "marketplace": str(codex_mkt.get("name") or "product-hub-local"),
                    "pluginSpec": f"product-hub@{codex_mkt.get('name') or 'product-hub-local'}",
                },
            },
        }

    @router.get("/download/{target}")
    async def download_plugin_bundle(
        target: str,
        url: str | None = Query(default=None),
    ) -> Response:
        backend_url = _sanitize_backend_url(url)
        payload = build_plugin_zip(app_root, target, backend_url)
        filename = f"product-hub-{target}-plugin.zip"
        return Response(
            content=payload,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    return router
