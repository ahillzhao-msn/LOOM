# LOOM Local RAG Discipline

- **Query local RAG first**: Before doing broad file scans on SAP, IID, GIS, or recurring local projects (`PROJECT_LOOM`, `PROJECT_GO`, `PROJECT_YICENET`, `PROJECT_DESIGN`, `PROJECT_SSRS`), call `loom_query` to retrieve existing knowledge at ~15ms local latency and save cloud tokens.
- **Solidify verified learnings**: After resolving a non-trivial bug, deployment trap, or architectural decision, store a concise pure-English note with `loom_solidify` under the appropriate domain.
- **Respect ChromaDB single-process exclusivity**: Never open `~/.loom/data/chroma` directly in a second process while the LOOM sidecar (`127.0.0.1:7790`) is active; always access it through the `loom` MCP tools (`loom_query`, `loom_solidify`, `loom_health`, `loom_relay`) or sidecar HTTP endpoints.
- **Ephemeral vs. persistent knowledge**: Use `loom_relay` strictly for live, session-scoped peer communication across clients (in-memory only, vanishes on close); use `loom_solidify` only for verified facts worth persisting to the flywheel RAG.
