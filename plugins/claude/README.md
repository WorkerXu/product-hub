# Product Hub Plugin for Claude Code

Connects Claude Code to a standalone Product Hub Web dataflow server via MCP (`product-hub`, 54 tools) and includes the `product-hub-dataflow` orchestration skill.

## One-Command Install (Recommended)

1. Prepare the Python environment and start the Product Hub Web server:
   ```bash
   uv sync
   ./scripts/start-web.sh
   ```
2. Install and validate the Claude Code plugin (idempotent on re-runs):
   ```bash
   ./scripts/install-claude-plugin.sh
   # Optional: point to a custom or remote HTTPS backend
   ./scripts/install-claude-plugin.sh --url https://product-hub.xtmzb127896.space
   ```

## Install from GitHub Marketplace

In Claude Code 2.1.275+:

```text
/plugin install product-hub --marketplace WorkerXu/product-hub
```

## Manual Install / Local Load

```bash
claude plugin validate --strict plugins/claude
claude plugin validate --strict .
claude --plugin-dir plugins/claude
```

### Backend URL & Repository Root Configuration

- **Backend URL (`PRODUCT_HUB_URL`)**:
  1. Set `product_hub_url` in Claude Code plugin settings (`userConfig` in `plugin.json`, wired to `PRODUCT_HUB_URL`), OR
  2. Export `PRODUCT_HUB_URL=https://product-hub.xtmzb127896.space` (or `http://127.0.0.1:8765`), OR
  3. Set `"url"` in `~/.config/product-hub/config.json`:
     ```json
     {
       "root": "/opt/product-hub",
       "url": "http://127.0.0.1:8765"
     }
     ```
  - Precedence: valid `PRODUCT_HUB_URL` env > `~/.config/product-hub/config.json` `"url"` > `http://127.0.0.1:8765`.
- **Repository root (`PRODUCT_HUB_ROOT`)**:
  - When loaded from a local checkout (`plugins/claude`), `launch-mcp.sh` resolves `../..` automatically.
  - When installed from a remote marketplace/cache copy, ensure `PRODUCT_HUB_ROOT=/path/to/product-hub` is set, the repo lives at `/opt/product-hub`, or `"root"` is configured in `~/.config/product-hub/config.json`.
