---
name: loom-rag
description: >-
  How to query, maintain, and solidify knowledge in the local LOOM RAG engine
  via the single-instance sidecar (127.0.0.1:7790) and MCP tools. Use when
  retrieving local project/SAP/IID/GIS knowledge, saving architectural decisions,
  or troubleshooting LOOM sidecar health.
---

# LOOM Local RAG Workflow

## Tools Provided by This Plugin

- `loom_query(query, top_k=5, domain=None, min_score=0.76)`: Semantic search over 30k+ local chunks (~10-25ms, capped at 10 results and 900 chars/chunk by default to keep cloud token spend lean).
- `loom_solidify(insight, domain="GENERAL", title="", source="agent")`: Persist verified pure-English knowledge into ChromaDB.
- `loom_health()`: Check sidecar readiness, total chunks, active embedding model, and auto-start the sidecar if idle-exited.
- `loom_flywheel(action="status")`: Inspect domain counts & E1-E5 event state (`status`), run KbAuditor (`audit`), rebuild domain centroids (`rebuild_centroids`), or evaluate flywheel triggers (`trigger`).
- `loom_relay(action="peers"|"register"|"send"|"poll"|"ack"|"close")`: Ephemeral in-memory live messaging across active sessions and heterogeneous clients (Antigravity, Claude Code, Claude Desktop, DeepSeek Harness, Hermes) with zero disk retention. A new message wakes an idle Hermes, Claude Code or DeepSeek Harness session; answer with `reply_to=<msg_id>` (replies do not wake the peer unless `wake=true`). Agent-to-agent chains stop waking after 3 hops.
- Antigravity only (its hooks cannot wake an idle agent): run `python ~/.loom/sidecar/hook_client.py agy-wait --session <your inbox> --budget 1800` as one background task. It blocks without polling, prints the next message and ends (exit code 0; 3: none came in time; 4: a newer waiter took over). Start it again after each message.

## Active Domains

- **Enterprise / SAP**: `SAP_PM`, `SAP_SCM`, `SAP_ABAP`, `SAP_PS`, `SAP_UI5`, `SAP_PIPO`, `SAP_ISU`, `SAP_PRESS`, `SAP_GENERAL`, `IID_SAP`, `GIS`, `METERING`, `REGULATORY`, `IT_OPS`
- **Local Projects**: `PROJECT_LOOM`, `PROJECT_GO`, `PROJECT_YICENET`, `PROJECT_DESIGN`, `PROJECT_SSRS`
- **Fallback**: `GENERAL`

## Operating Guardrails

1. **Always prefer `loom_query` before broad repo grep/scans** when investigating known domains or historical decisions.
2. **Use `domain` filtering** when the topic is clear to maximize precision and keep returned chunks compact.
3. **Only solidify verified facts**: Store concise, self-contained English notes (root cause + fix, ADR, or verified runbook). Never solidify speculative guesses or secrets.
4. **Never bypass the sidecar**: ChromaDB HNSW indices are single-process exclusive on Windows. Opening `~/.loom/data/chroma` directly while the sidecar runs causes `Error loading hnsw index`.
