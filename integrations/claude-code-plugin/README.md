# LOOM Local RAG — Claude Code Plugin

LOOM Local RAG connects Claude Code to the shared single-instance LOOM local RAG & ephemeral relay sidecar on `127.0.0.1:7790`, exposing `loom_query`, `loom_solidify`, `loom_health`, `loom_flywheel`, and `loom_relay` over stdio MCP alongside native lifecycle hooks (`SessionStart`, `UserPromptSubmit`, `PostToolUse`, `Stop`, `PreCompact`, `SessionEnd`) and the `loom-rag` skill. A background `asyncRewake` hook after `SessionStart` and `Stop` wakes an idle session the moment a peer relay message arrives (no polling schedule, no `--channels` flag). It shares one ONNX `multilingual-e5-small` model and one ChromaDB handle across Hermes, Antigravity, Claude Code, and Claude Desktop with zero HNSW lock conflicts.

## Install

From the GitHub marketplace:

```text
/plugin install loom --marketplace ahillzhao-msn/LOOM
```

Or install locally via the unified LOOM plugin manager:

```powershell
python -m loom.plugins install --platform claude-code
claude plugin validate ~/.claude/skills/loom
```
