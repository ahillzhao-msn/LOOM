# LOOM Local RAG — DeepSeek Harness (`dsh`) Integration

Generated from `loom.plugins.DeepSeekHarnessPluginAdapter`.
Connects DeepSeek Harness to the shared single-instance LOOM sidecar (`127.0.0.1:7790`) using first-party Cordis bridges:

- `@deepseek-ai/dsh-mcp-client` (`mcp__loom__loom_query`, `loom_solidify`, `loom_health`, `loom_flywheel`, `loom_relay`)
- `@deepseek-ai/dsh-hooks-claude-code` (`SessionStart`, `UserPromptSubmit`, `PostToolUse`, `Stop`)
- `@deepseek-ai/dsh-skill-filesystem` (`~/.dsh/skills/loom-rag/SKILL.md`)

## Quick Install

```powershell
python -m loom.plugins install --platform deepseek-harness
python -m loom.plugins verify --platform deepseek-harness
dsh --profile web --dump-config
```
