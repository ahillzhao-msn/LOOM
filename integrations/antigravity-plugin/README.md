# LOOM Local RAG — Antigravity Plugin

This plugin bundles the LOOM MCP bridge, rules, skill guide, and vector icon so
Antigravity / Gemini agents share the single-instance LOOM sidecar (`127.0.0.1:7790`)
with Hermes without ChromaDB HNSW lock conflicts or duplicate embedding memory.

## Contents

- `plugin.json`: Plugin manifest and starter prompts.
- `mcp_config.json.example`: Template MCP stdio registration (copy to `mcp_config.json` and fill in local Python and script paths).
- `rules/AGENTS.md`: Always-on plugin rules while enabled (prefer `loom_query`, solidify verified learnings, respect ChromaDB exclusivity).
- `skills/loom-rag/SKILL.md`: On-demand workflow reference and domain list.
- `assets/logo.svg`: Custom 256x256 vector icon (I Ching Hexagram 63 plain weave + golden shuttle).

## Installation

1. Copy `integrations/sidecar/server.py` and `integrations/sidecar/mcp_server.py` into `~/.loom/sidecar/`.
2. Copy `integrations/sidecar/config.json.example` to `~/.loom/sidecar/config.json` and set `"python"` to your LOOM venv interpreter.
3. Copy `integrations/antigravity-plugin/` to `~/.gemini/config/plugins/loom/`.
4. Copy `mcp_config.json.example` to `mcp_config.json` inside `~/.gemini/config/plugins/loom/` and set absolute paths for your Python 3 interpreter and `~/.loom/sidecar/mcp_server.py`.
5. Reload plugins or open a new Antigravity conversation. The MCP bridge automatically starts the sidecar on first use.
