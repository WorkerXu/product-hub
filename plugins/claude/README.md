# Product Hub Plugin for Claude Code

Connects Claude Code to a standalone Product Hub Web dataflow server via Streamable HTTP MCP (`product-hub`, 38 Code-First dataflow tools at `/mcp`) and includes the `product-hub-dataflow` orchestration skill. No local Python or `uv` environment is required on the client machine.

## Official Install (Recommended)

### CLI

```bash
claude plugin marketplace add WorkerXu/product-hub
claude plugin install product-hub@product-hub-local --config product_hub_url=https://product-hub.xtmzb127896.space
```

### Inside Claude Code

```text
/plugin marketplace add WorkerXu/product-hub
/plugin install product-hub@product-hub-local
```

Configure or change the backend URL anytime via `/plugin configure` (`product_hub_url`).

## Direct Remote MCP (No Skill)

```bash
claude mcp add --transport http product-hub https://product-hub.xtmzb127896.space/mcp
```

## Local Directory Install

```bash
claude plugin marketplace add /opt/product-hub
claude plugin install product-hub@product-hub-local
```
