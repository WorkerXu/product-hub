# Product Hub Plugin for Codex

Connects Codex to a standalone Product Hub Web dataflow server via MCP (`product-hub`, 54 tools) and includes the `product-hub-dataflow` orchestration skill.

## One-Command Install (Recommended)

1. Prepare the Python environment and start the Product Hub Web server:
   ```bash
   uv sync
   ./scripts/start-web.sh
   ```
2. Install the Codex plugin (writes `~/.config/product-hub/config.json`, preserves existing marketplaces, and is idempotent on re-runs):
   ```bash
   ./scripts/install-codex-plugin.sh
   # Optional: point to a custom or remote HTTPS backend
   ./scripts/install-codex-plugin.sh --url https://product-hub.xtmzb127896.space
   ```

## Manual Install

Codex copies plugin files into `~/.codex/plugins/cache/...` where relative `../..` cannot locate the repository checkout. If you install manually without `scripts/install-codex-plugin.sh`, configure `~/.config/product-hub/config.json` (or `PRODUCT_HUB_ROOT`) first:

```bash
mkdir -p ~/.config/product-hub
cat > ~/.config/product-hub/config.json <<'EOF'
{
  "root": "/abs/path/to/product-hub",
  "url": "http://127.0.0.1:8765"
}
EOF

codex plugin marketplace add /abs/path/to/product-hub
codex plugin add product-hub@product-hub-local
```

### Backend URL & Repository Root Precedence

- **`PRODUCT_HUB_URL`**: valid env `PRODUCT_HUB_URL` > `~/.config/product-hub/config.json` `"url"` > `http://127.0.0.1:8765`.
- **`PRODUCT_HUB_ROOT`**: valid env `PRODUCT_HUB_ROOT` > `../..` (if it contains `mcp-server/product_hub_mcp`) > `/opt/product-hub` > `~/.config/product-hub/config.json` `"root"` > `~/.config/product-hub/root`.
