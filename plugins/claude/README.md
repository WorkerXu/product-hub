# Product Hub Plugin for Claude Code

Connects Claude Code to a standalone Product Hub Web dataflow server via MCP (`product-hub`) and includes the `product-hub-dataflow` orchestration skill.

## Quick Start

1. Start the Product Hub Web server:
   ```bash
   ./scripts/start-web.sh
   ```
2. Validate or load this plugin in Claude Code:
   ```bash
   claude plugin validate plugins/claude
   claude --plugin-dir plugins/claude
   ```
3. Optionally point to a non-default backend URL via `PRODUCT_HUB_URL=http://127.0.0.1:8765`.
