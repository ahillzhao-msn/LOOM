# LOOM Local RAG — Native DeepSeek Harness (`dsh`) Cordis Plugin

Generated from `loom.plugins.DeepSeekHarnessPluginAdapter`.
Runs directly inside the DeepSeek Harness Node.js Cordis runtime with zero external npm dependencies and zero Python hook/MCP subprocess overhead, talking straight to `127.0.0.1:7790`:

- **Native Tools** (`ctx.tools.register`): `loom_query`, `loom_solidify`, `loom_health`, `loom_flywheel`, `loom_relay`
- **Turn-Start RAG** (`agent/pre-step`): in-process `/pre_llm_call` injection (<800ms budget)
- **True Idle Wakeup** (`agent/created` + `agent.steer`): a blocking `/relay` wake listener (leased, acked only after `agent.steer`) wakes idle agents and steers running ones the moment a peer message lands
- **Clean Teardown** (`agent.ctx.effect` + `ctx.effect`): closes ephemeral relay sessions immediately on dispose
- **Live Skill**: `~/.dsh/skills/loom-rag/SKILL.md` (auto-watched by `@deepseek-ai/dsh-skill-filesystem`)

## Quick Install

```powershell
python -m loom.plugins install --platform deepseek-harness
python -m loom.plugins verify --platform deepseek-harness
dsh --profile web --dump-config
```
