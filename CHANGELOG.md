# LOOM Changelog

## Unreleased — P1 daemon contract

### Changes

- Embedding runs on ONNX Runtime + `tokenizers` (no PyTorch): default model `multilingual-e5-small` int8 (query 3.7 ms, cold start 0.8 s, ~430 MB), `query:`/`passage:` prefixes added automatically, L2-normalised, offline only. `sentence-transformers` is the optional `torch` extra and the fallback for models without ONNX.
- Knowledge base re-embedded from text (30,090 entries): about 22% of the old vectors did not match their text (SAP_SCM/PM/PS/UI5/PRESS), which is why unrelated SAP documents kept being recalled.
- `context_provider` no longer runs `hermes session search` on every recall (6–10 s per call, and a console window on Windows). Opt in with `LOOM_AGENT_SOURCES=1`.
- Every `subprocess` call passes `creationflags=NO_WINDOW` (`loom._winflags`), so no console window opens on Windows.
- The sidecar binds its port exclusively (`SO_EXCLUSIVEADDRUSE`); on Windows two sidecars could previously listen on one port.
- `recommend(query, *, embedding=None, filters=None)` returns structured `sections`; `inject()` only renders them. The first parameter was renamed from `user_input` to `query`.
- Filters: `min_score`, `exclude_sources`, `max_chars`, `chain_len`, `min_margin`, `hub_penalty`. All are off by default.
- One query embedding per turn (previously four), reusable by the caller.
- Search results are unique by document content before `top_k` is applied.
- The `memory_hint` vector dump and the EVAL block are no longer injected.
- `import loom` sets the Hugging Face offline variables; `chromadb` and `onnxruntime` load on first use.
- OpenTelemetry packages are constrained to one release family (`constraints.txt`, `[tool.uv]`).
- Sidecar HTTP server (`integrations/sidecar/server.py`) extended with `POST /query`, `POST /solidify`, `POST /flywheel` (`status`, `audit`, `rebuild_centroids`, `trigger`), and enriched `GET /health` metadata (`entries`, `model`, `endpoints`) behind a single-instance lock.
- Added zero-dependency stdlib MCP stdio bridge (`integrations/sidecar/mcp_server.py`) and unified 4-host plugin system (`loom.plugins`: `PluginSpec` + `McpStdioMixin` + `HostPluginAdapter` ABC with `AntigravityPluginAdapter`, `ClaudeCodePluginAdapter`, `ClaudeDesktopPluginAdapter`, and `HermesPluginAdapter` subclasses, plus `python -m loom.plugins` CLI).
- The Hermes plugin registers the five LOOM tools itself with `ctx.register_tool` instead of through an MCP server. `install` removes the `mcp_servers.loom` entry that earlier versions wrote to Hermes's `config.yaml` (other entries and comments are kept), and `verify` reports it as an error.
- DeepSeek Harness: LOOM is installed as a bundle (`loom-dsh-plugin`) with DSH's own `dsh plugin add`, so the Plugins page lists it. The previous loose row in `cordis.patch.yml` is removed, and is used only when the bundle cannot be installed.
- Relay is event-driven on every host that can start a turn: a peer message wakes an idle Hermes, Claude Code or DeepSeek Harness session within tens of milliseconds, with no polling schedule on any client. Each host keeps one blocking wake listener on the hub (`poll` with `wake_only`): Hermes hands the message to `ctx.inject_message` (a busy session queues it, nothing is interrupted), Claude Code runs an `asyncRewake` hook after `SessionStart` and `Stop` that exits 2 with the message (no `--channels` flag needed), DeepSeek Harness keeps using `agent.steer`. Antigravity and Claude Desktop have no wake entry point and still receive messages at their next turn or tool call; for Antigravity `hook_client.py agy-wait --session ID [--budget S]` blocks on the hub as one background task, whose end wakes the agent (its hooks are synchronous, so a waiting `Stop` hook would hold the session).
- Relay delivery is confirmed: a wake listener gets messages leased and acks them only after the host accepted them (`action: "ack"`); an unconfirmed lease is offered again up to 3 times, then left for the next turn's hooks, so a failed injection no longer loses the message. Piggyback drains never see leased messages, so nothing is delivered twice.
- Relay loop guard: messages carry a `hop` count. Replies (`reply_to`) do not wake the recipient unless `wake=true`; a session woken by hop N sends at hop N+1 until a human turn resets it; hop 3 and later never wake; each recipient gets at most 6 wake-ups a minute. Senders can pass `msg_id` for idempotent retries.
- The sidecar does not idle-exit while a wake listener is parked on it, and a session with a parked listener never expires. `GET /health` reports `relay_waiting`; `peers` reports `wakeable`.
- Claude Code, Antigravity and DeepSeek Harness hook sessions are told their relay `session_id` at session start, so `loom_relay` sends from the agent carry an id peers can answer.
- Hermes: `install` sets `plugins.entries.loom-hooks.allow_gateway_injection: true` (comments and layout kept, backup `config.yaml.bak-pre-loom-wake`), which Hermes requires for `inject_message`; `verify` reports it missing as an error. The plugin source moved to `src/loom/plugins/templates/hermes_loom_hooks.py`.
- Claude Desktop: `install` also builds `~/.loom/dist/loom.mcpb`, a Desktop Extension with the LOOM icon. After the user installs it, running `install` again removes the duplicate `mcpServers.loom` entry.

### Fixes

- Hermes: the relay session was closed at the end of every turn, because Hermes fires `on_session_end` after each turn. Unread peer messages were dropped and the session was invisible to peers between turns, exactly when it was idle. Only `on_session_finalize` closes it now.

- DeepSeek Harness native plugin: align with DSH 0.3 — use the `agent/created` event (the old `agent/session-start` no longer exists), attach relay watchers to already-live agents after reload, and send RAG context as a `kind: "loom", form: "notice"` user-message source instead of the obsolete `kind: "plugin"` shape that crashed DSH on injection. The plugin also registers its bundled `loom-rag` skill at runtime.
- `VectorStore.count_by_domain()`, `get_all()` and `get_by_domain()` no longer fail with `too many SQL variables` on large collections (reads are paged).
- Recall failures are logged as warnings instead of being silently ignored.
- Search scores are now the cosine similarity they were documented to be. On collections with Chroma's default L2 space they were `2 * cosine - 1`, so `min_score` 0.76 and `knowledge_min_score` 0.82 dropped relevant knowledge (cosine 0.88 was reported as 0.75). Existing data needs no migration; thresholds tuned against the old values should become `(old + 1) / 2`.
- Windows: the first knowledge write no longer kills the process on PCs whose System32 `msvcp140.dll` is older than 14.40. The `msvc-runtime` package is now a Windows dependency and is loaded first; without it, writes raise a readable error.
- The sidecar starts without YiCeNet, which is optional. Previously warm-up failed and every request was answered with `warming`.
- All LOOM text files are read and written as UTF-8 instead of the Windows locale encoding (`flywheel audit` failed with a `gbk` codec error).
- `python -m loom.plugins install --dry-run` no longer overwrites the scripts in `~/.loom/sidecar`.
- The Claude Desktop installer finds the config of the Microsoft Store (MSIX) build, which is redirected to `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude`. It previously reported `claude_desktop_config.json not found`.
- DeepSeek Harness: `install` replaces a LOOM bundle that a profile loads under another package name; it previously added `loom-dsh-plugin` next to it, so LOOM was mounted twice. If the old bundle cannot be removed, nothing is added, and `verify` reports it.
- DeepSeek Harness: `install` keeps the comments and layout of `cordis.patch.yml`, and does not write the file when there is nothing to change.

## v4.1.0 (2026-06-01) — Archive: KAFED Legacy Cleanup

### Cleanup

- **CHANGELOG.md** — Title fixed from "# KAFED Changelog" to "# LOOM Changelog". All KAFED references in v3.0+ entries migrated to LOOM. Old versions (v1.0.0–v2.2.2) archived to "Previous Versions" section at bottom.
- **`templates/SOUL-template.md`** — Deleted (outdated v3.1; root `SOUL-template.md` is the canonical current version).
- **README.md** — Badge version updated from 4.0.1 → 4.0.3. Dependencies section: removed specific model name ("bge-small-en-v1.5") in favor of generic "sentence-transformers".
- **ARCHITECTURE.md** — Config reference: removed specific model name ("bge-small-en-v1.5") in favor of generic description.
- **`__pycache__` / `.pytest_cache`** — All project-level bytecode caches cleaned.
- **`uv.lock`** — Regenerated to fix stale `name = "kafed"` entry (now correctly `name = "loom"`).

### Documentation

- **CHANGELOG.md** — This entry documents the cleanup. Future releases should maintain the clean LOOM brand throughout.

## v4.0.3 (2026-05-30) — Fix: ChromaDB Singleton Conflict

### Fixes

- **VectorStore ChromaDB singleton** — Added `_shared_clients` class-level cache to prevent `ValueError: An instance of Chroma already exists` when multiple `VectorStore`/`ContextProvider` instances are created in the same process. ChromaDB's internal singleton rejects a second `PersistentClient` if settings differ even slightly. Fix: first init creates the client; reuses cached client on subsequent inits.

### Tests

- 43/43 passed

## v4.0.2 (2026-05-30) — Fix: Hexagram Off-by-One & Output Formatting

### Fixes

- **Off-by-one in hexagram lookup** — `hexagram_display()`, `hexagram_symbol()`, `hexagram_judgment()`, `hexagram_chain()`, `hexagram_chain_compact()` all now use `hid+1` to correctly index into the 64-hexagram list. Previously, hexagram ID `1` would look up index `1` (the second hexagram) instead of index `0` (the first, ䷀ 乾). Hydrological hexagrams (水, 坎, etc.) were unaffected because their `hid` happened to match; the bug caused wrong symbols/names for all others.
- **Missing space in `inject()`** — Line 143 now adds a space between hexagram symbol and name (e.g. `䷀ 乾` instead of `䷀乾`).
- **Missing space in `hexagram_pulse()`** — Same fix: space between hexagram symbol and Chinese name in pulse output.

### Tests

- **43/43 passed** — All existing tests continue to pass with no regressions.

## v4.0.1 (2026-05-30) — Refactor: Clean Structure, Step Abstraction, Shuttle Takes Over

### Breaking Changes

- **`flow.py` deleted** — Fully replaced by Shuttle. `flow_enabled()` now respects the same `LOOM_SHUTTLE` default as `shuttle_enabled()` (default: ON). `[LOOM Pipeline]` no longer appears.
- **`director/` flattened** — `recommend.py`, `eval.py`, `hexagram.py` promoted to `src/loom/`. All import paths updated.
- **`loom/loom/` → `manager/`** — Nested directory flattened: `manager.py` → `client.py`, `shuttle.py`, `models.py`, `factory.py` moved to `manager/`.
- **`finder/` output migrated** — `flow.chain/hop/stop` replaced with `Shuttle.display()`.

### New Features

- **`Step` dataclass** (`manager/shuttle.py`) — Universal event record with `CxSyTz-N` ID, module, action, detail, status, duration.
- **`@step()` decorator** — Wraps any function, auto-generates ID, measures duration, registers to `Shuttle._steps`. try/except handled transparently.
- **Lifecycle events as Steps** — Session open/close (`S/session_open`/`session_close`), Conversation open/close (`C/conversation_open`/`conversation_close`) registered in `Shuttle._steps`.
- **`Shuttle.register_step()`** — Auto-generates `CxSyTz-N` ID from manager context when called without explicit ID.
- **`recommend()`** now calls `Shuttle.reset_steps()` at entry and `Shuttle.emit_flow()` at exit. Four step functions decorated with `@step()`.
- **Solidify emits via Shuttle** — `solidifier.py` removed `flow_step()` dependency; outputs `[ LOOM ]  D固(...)`.
- **`Shuttle.steps_snapshot()`** — Read-only access to the unified step log. Filter by `id.startswith("C1S2T3")` for per-layer or per-turn queries.

### Fixes

- **ID collision fix** — `ingest.py`: UUID suffix appended on MD5 collision.
- **flow_enabled() default** — Changed from `""` (fallthrough to `isatty()`) to `"1"` (consistent with shuttle).
- **`TurnFactory.from_recommend()`** — Accepts `str`, `tuple`, `Step`, or legacy `FlowEntry` objects.

### Documentation

- **SOUL-template.md** — Cleaned up, simplified Chinese, removed over-specific technical content.
- **README.md** — Advanced Hermes Plugin Integration section for `loom-hooks` and `yicenet-hooks`.
- **ARCHITECTURE.md** — Updated import path in code example.
- **CHANGELOG.md** — This entry.
- **Tests** — 43/43 passed (`test_loom.py`). Test suite path imports updated for new directory structure.

## v4.0.0 (2026-05-28) — Conversation Context (Loom)

### Architecture

- **New: Conversation Context (Loom)** — Cross-cutting conversation management layer wrapping the recommend → solidify cycle. Weaves individual turns into coherent conversations (Conversation → Session → Turn hierarchy).
- **New: ARCHITECTURE.md Section 3** — Full documentation of the Loom architecture, three-tier model, auto-integration, and Producer/Consumer flywheel interface.

### New Modules

- **`loom/manager.py`** — `_ConversationManager` singleton. `start_turn()`, `end_turn()`, `get_or_create_conversation()`, `close_conversation()`, `record_solidify()`, `reward_for_flywheel()`.
- **`loom/models.py`** — Three-tier data models: `TurnRecord`, `SessionRecord`, `ConversationRecord` with reward signals, hexagram pattern detection, key turn scoring, and session summarization.
- **`loom/factory.py`** — `TurnFactory`, `SessionFactory`, `ConversationFactory` with create/from_recommend/from_dict/is_expired/should_close methods.
- **`loom/shuttle.py`** — Shuttle (梭子) visualization: `flow_chain()`, `hexagram_trail()`, `session_tapestry()`, `conversation_tapestry()`. Optional YiCeNet dependency with graceful fallback.

### Integration

- **`solidify()` auto-records to active Loom conversation** — `analyzer/solidifier.py` now calls `loom.record_solidify()` automatically when a conversation is active. Zero Agent code change.
- **`close_conversation()` submits to YiCeNet flywheel** — Calls `submit_trajectory()` with complete reward signal. Non-fatal (silent no-op when YiCeNet not installed).
- **External Producer API** — `submit_trajectory()` standard interface for any module to feed training data to YiCeNet's flywheel buffer.

### Documentation

- **ARCHITECTURE.md** — New Section 3 (Conversation Context / Loom) with architecture diagram, three-tier table, auto-integration examples, Shuttle modes, Producer/Consumer diagram, design decisions.
- **docs/loom-architecture.md** — Full technical reference: data model, lifecycle, reward signal table, Shuttle API, Factory API.
- **README.md** — Added Loom section (concept-level).

### Fixes

- **`loom/factory.py`** — `from_recommend()` now accepts both FlowEntry objects and simple tuples (tuple compatibility for Agent code and tests).
- **`loom/shuttle.py`** — `hexagram_trail()` graceful fallback when YiCeNet not installed (uses `#N` instead of Unicode hexagram symbols).

### Tests

- **`tests/test_loom.py`** — 34 new tests: Conversation lifecycle (5), Turn lifecycle (5), Solidify integration (3), Reward/flywheel (3), Shuttle (7), Model properties (8), Solidifier API (2).

---

## v3.0.0 (2026-05-27) — Total Rewrite: Frontend/Backend, 5W1H, Hexagram, EVAL

### Architecture Redesign

- **Single entry point**: `director.recommend()` replaces multi-variant Pipeline (soul_core/quick/deep). Four mandatory steps per turn: 5W1H → Hexagram → Knowledge Recall → EVAL. No step can be skipped.
- **Agent owns decisions, LOOM provides context**: LOOM no longer attempts to split tasks, select models, or orchestrate execution. The Agent receives enriched context and acts freely.
- **Frontend/Backend separation**: Director + Finder are the decision-support frontend (per-turn). Analyzer + Scheduler are the learning backend (async).
- **Removed Executor layer**: DAG scheduling, dispatcher, and feedback loop removed. Hermes `delegate_task` handles parallel subtask execution natively.
- **Removed Backlog layer**: LOOM's custom backlog replaced by Hermes native backlog.
- **Removed ActionRegistry**: Over-engineered Command pattern that was registered but never driven by PipelineRunner.

### New Modules

- **`director/hexagram.py`**: Full 64-hexagram Unicode mapping (U+4DC0–U+4DFF) with Chinese/English names, six-line monograms (⚊⚋), hexagram chain tracking, and compact display (`䷀→䷫→䷠→䷋`).
- **`director/recommend.py`**: Single entry point. Full 5W1H decomposition (heuristic, domain-aware), YiCeNet integration with chain history, ContextProvider recall, EVAL with hexagram modulation.
- **`analyzer/solidifier.py`**: Extracted solidify + session_end_audit from deleted entry.py. Clean API: `solidify(insight, domain, source)`.
- **`scheduler/`**: Task scheduling with WSL compensation. `TaskRegistry` + `TaskRunner` + 5 built-in tasks (heartbeat, centroid_flywheel, explorer_scan, knowledge_audit, flywheel_daily).
- **`tools/hermes_tools.py`**: New canonical location for Hermes tool functions: `loom_recommend`, `loom_find_partners`, `loom_solidify`, `loom_query`, `loom_ingest`, `loom_status`, `loom_classify`, `loom_loom_close`.
- **`knowledge/ingest.py`**: Rewritten. Added `batch_ingest()` and `batch_ingest_files()` for offline scheduled ingestion. Fixed metadata preservation: `chunk_document()` heading chain, quality score, character count, and chunk index now stored in ChromaDB metadata (was lost in v2).
- **5W1H Decomposition**: Heuristic extraction of What/Why/Who/Where/When/How from user input, used as enriched input signal for YiCeNet hexagram prediction.

### Module Renames

| Old | New | Reason |
|-----|-----|--------|
| `analyzer/pulse.py` | `analyzer/maintenance.py` | "Pulse" was vague |
| `analyzer/kb_audit.py` | `analyzer/knowledge_audit.py` | No abbreviations |
| `knowledge/flywheel/event_checker.py` | `knowledge/flywheel_events.py` | Flatter, clearer |
| `client/flow.py` | `flow.py` | Not a "client" — it's a visualizer |
| `client/loom_tool.py` | `tools/hermes_tools.py` | Hermes integration, not a client |

### Removed

| Module | Reason |
|--------|--------|
| `executor/` (5 files) | DAG/dispatch/engine — Hermes `delegate_task` handles this |
| `entry.py` | Replaced by `director/recommend.py` |
| `backlog.py` | Hermes native backlog |
| `director/planner.py` | Task planning is Agent's responsibility |
| `director/decision.py` | Decision tree is Agent's judgment |
| `action_registry.py` | Registered but never driven by PipelineRunner |
| `*/actions.py` (5 files) | All action registrations |
| `scripts/` (12 one-off scripts) | Admin tools cleaned |

### Renamed Scripts

| Old | New |
|-----|-----|
| `scripts/centroid_flywheel.py` | `scripts/cron/centroid_flywheel.py` |
| `scripts/loom-bootstrap.sh` | `scripts/install/loom-bootstrap.sh` |
| — | `scripts/install/symlink-tools.sh` (new) |

### Hexagram Display

- Hexagram output now shows Unicode symbol + name + six-line monograms: `䷀ 乾 ⚊⚊⚊⚊⚊⚊`
- Hexagram chain display: `䷀→䷫→䷠→䷋`
- Candidate hexagrams shown as symbol row
- English environment: `䷀ Qian / The Creative`
- All 64 hexagrams mapped in `director/hexagram.py` with King Wen sequence

### Metadata Preservation Fix

`_ingest()` now stores `chunk_document()` output completely:
- `heading` — section title
- `heading_chain` — full breadcrumb path (comma-joined)
- `quality_score` — 0.0–1.0 quality rating
- `chars` — character count
- `chunk_index` — position in document

Previously only `domain` and `source` were stored — all structural metadata was discarded.

### Tests

- `tests/flow_demo.py`: Two-scenario demo (simple SAP task + complex LOOM refactoring with find_partners). Shows compact and detailed visualization modes with hexagram symbols.
- `tests/km_ingest_demo.py`: Two-scenario KM ingestion test (online solidify + offline batch_ingest_files). Validates RAG recall, metadata preservation, and flywheel event triggering.
- `tests/test_pipeline.py`: Updated for v3 API (recommend, solidify, find_partners, scheduler).

### Documentation

- **README.md**: Rewritten — community-facing with Before/After metrics, quick start, Personal AI Manifesto.
- **ARCHITECTURE.md**: Rewritten — complete technical design of v3.0, no legacy references.
- **SOUL.md**: Updated — new turn flow: `loom_recommend → Agent acts → loom_solidify`.

---

## Previous Versions (Archive)

### v2.2.2 (2026-05-26)

- `plan()` deleted — Director now calls `finder.router.find_partners()` directly
- README API examples updated
- `kpak` module activated with CLI entry point
- Backlog default path fixed to `~/.hermes/data/`
- Finder 3-vector aggregation finalized (task ⊗ model ⊗ status)
- Explorer single-source discovery from Hermes config.yaml
- Heartbeat exponential freshness decay with backoff scheduling

### v2.2.0 (2026-05-25)

- Bootstrap installation system (7-phase auto-init)
- Finder v2 dual-mode routing (fast_route + full_route)
- ContextProvider budget-aware recall with soft classification
- Explorer full Hermes model discovery with role detection
- Heartbeat v2: async exponential decay
- YiCeNet soft dependency integration

### v2.1.0 (2026-05-23)

- Six-phase hierarchical clustering (Entity + Registry)
- soft_classify module with boundary expansion
- Level 33 + Type 98 domain naming
- Centroid flywheel cron (weekly)
- ContextProvider multi-source embedding recall

### v2.0.0 (2026-05-22)

- Five-layer architecture: Director/Finder/Executor/Analyzer/Knowledge
- Global config system with secrets isolation
- Executor supervised feedback loop
- FlowVisualizer (bus-stop style)
- Pipeline commitment chain (soul_core/quick/deep)

### v1.0.0 (2026-05-20)

- Initial release
- ChromaDB vector store + RAG engine
- Core flywheel framework
- MIT License
