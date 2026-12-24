# LOOM Local RAG — Hermes Agent Plugin (`loom-hooks`)

Generated from `loom.plugins.HermesPluginAdapter`.
Connects Hermes Agent to the shared LOOM sidecar (`127.0.0.1:7790`) with 10 native lifecycle hooks and 5 native tools (`ctx.register_tool`). No MCP server is configured, and Hermes's runtime needs no third-party packages.

## Quick Install

```powershell
python -m loom.plugins install --platform hermes
python -m loom.plugins verify --platform hermes
```
