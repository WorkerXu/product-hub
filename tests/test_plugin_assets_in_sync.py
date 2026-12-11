"""Guard against drift between plugins/shared, plugins/claude, and plugins/codex."""

from __future__ import annotations

import os
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
SHARED_DIR = REPO_ROOT / "plugins" / "shared"
CLAUDE_DIR = REPO_ROOT / "plugins" / "claude"
CODEX_DIR = REPO_ROOT / "plugins" / "codex"

SYNCED_RELATIVE_PATHS = (
    Path("skills/product-hub-dataflow/SKILL.md"),
    Path("scripts/launch-mcp.sh"),
)


def test_shared_plugin_assets_byte_for_byte_in_sync():
    for rel in SYNCED_RELATIVE_PATHS:
        shared_file = SHARED_DIR / rel
        claude_file = CLAUDE_DIR / rel
        codex_file = CODEX_DIR / rel

        assert shared_file.is_file() and not shared_file.is_symlink(), f"Missing shared source: {shared_file}"
        assert claude_file.is_file() and not claude_file.is_symlink(), f"Claude copy must be a regular file: {claude_file}"
        assert codex_file.is_file() and not codex_file.is_symlink(), f"Codex copy must be a regular file: {codex_file}"

        expected = shared_file.read_bytes()
        assert claude_file.read_bytes() == expected, (
            f"Drift detected in {claude_file}. Run scripts/sync-plugin-assets.sh."
        )
        assert codex_file.read_bytes() == expected, (
            f"Drift detected in {codex_file}. Run scripts/sync-plugin-assets.sh."
        )

    for launcher in (
        SHARED_DIR / "scripts/launch-mcp.sh",
        CLAUDE_DIR / "scripts/launch-mcp.sh",
        CODEX_DIR / "scripts/launch-mcp.sh",
    ):
        assert os.access(launcher, os.X_OK), f"Launcher must be executable: {launcher}"


def test_plugin_png_icons_valid_512x512():
    for icon_path in (
        CLAUDE_DIR / "assets/icon.png",
        CODEX_DIR / "assets/icon.png",
    ):
        assert icon_path.is_file(), f"Missing plugin icon: {icon_path}"
        with Image.open(icon_path) as img:
            assert img.format == "PNG"
            assert img.size == (512, 512)
