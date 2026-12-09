# Product Hub Plugin for Codex

Connects Codex to a standalone Product Hub Web dataflow server via Streamable HTTP MCP (`product-hub`, 38 Code-First dataflow tools at `/mcp`) and includes the `product-hub-dataflow` orchestration skill. No local Python or `uv` environment is required on the client machine.

## Official Install (Recommended)

```bash
codex plugin marketplace add WorkerXu/product-hub
codex plugin add product-hub@product-hub-local
```

## Direct Remote MCP (Custom URL / Local Port)

```bash
codex mcp add product-hub --url https://product-hub.xtmzb127896.space/mcp
```

## Local Directory Install

```bash
codex plugin marketplace add /opt/product-hub
codex plugin add product-hub@product-hub-local
```
