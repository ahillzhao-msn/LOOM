/**
 * Native DeepSeek Harness (Cordis) plugin for LOOM Local RAG & Ephemeral Cross-Host Relay.
 *
 * Generated from loom.plugins.DeepSeekHarnessPluginAdapter.
 * Zero external npm dependencies (pure Node.js stdlib + native fetch).
 *
 * Capabilities:
 *   - Native ctx.tools registration (loom_query, loom_solidify, loom_health, loom_flywheel, loom_relay)
 *   - In-process agent/pre-step RAG injection (<800ms budget, skips plugin-steered turns)
 *   - True idle-agent wakeup via per-agent blocking wake listener (/relay poll wake_only + ack) + agent.steer(...)
 *   - Deterministic /relay close cleanup on agent disposal and plugin reload
 */
import { randomUUID } from "node:crypto";
import { spawn } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

export const name = "loom";
export const inject = ["tools"];

const HOST_NAME = "deepseek-harness";
const SIDECAR_DIR = join(homedir(), ".loom", "sidecar");
const PLUGIN_SOURCE = Object.freeze({ kind: "loom", form: "notice", summary: "LOOM knowledge context" });
const TEXT_OUTPUT = Object.freeze({
  schema: {
    type: "object",
    properties: { text: { type: "string" } },
    required: ["text"],
    additionalProperties: false,
  },
  render(_args, value) {
    return [{ type: "text", text: String(value?.text ?? "") }];
  },
});

let lastSpawnMs = 0;

function deepFreeze(obj) {
  if (obj && typeof obj === "object" && !Object.isFrozen(obj)) {
    Object.freeze(obj);
    for (const v of Object.values(obj)) deepFreeze(v);
  }
  return obj;
}

function makePluginMessage(text) {
  return deepFreeze({
    id: randomUUID(),
    role: "user",
    content: [{ type: "text", text }],
    source: PLUGIN_SOURCE,
  });
}

function loadSidecarCfg() {
  try {
    return JSON.parse(readFileSync(join(SIDECAR_DIR, "config.json"), "utf8"));
  } catch {
    return {};
  }
}

function resolveBaseUrl(config) {
  if (config?.sidecarUrl) return String(config.sidecarUrl).replace(/\/+$/, "");
  const cfg = loadSidecarCfg();
  const port = Number(config?.sidecarPort ?? cfg.port ?? 7790);
  return `http://127.0.0.1:${port}`;
}

function resolveWorkspace(agent) {
  const cwd = agent?.session?.header?.cwd;
  return typeof cwd === "string" && cwd.trim() ? basename(cwd.trim()) : "";
}

function extractBlocksText(messages) {
  const parts = [];
  for (const m of messages || []) {
    if (m?.source?.kind === "loom") continue;
    for (const block of m?.content || []) {
      if (block?.type === "text" && typeof block.text === "string" && block.text.trim()) {
        parts.push(block.text.trim());
      }
    }
  }
  return parts.join("\n").trim();
}

function formatRelayMessages(msgs) {
  if (!Array.isArray(msgs) || msgs.length === 0) return "";
  const lines = ["▎Ephemeral Peer Relay (in-memory only, session-scoped):"];
  for (const m of msgs) {
    const ts = new Date((Number(m.ts) || Date.now() / 1000) * 1000).toTimeString().slice(0, 8);
    const sender = `${m.from_host || "peer"}:${m.from_session || "?"}`;
    const ws = m.from_workspace ? ` (${m.from_workspace})` : "";
    const topic = m.topic ? ` [${m.topic}]` : "";
    const mid = m.msg_id ? ` #${m.msg_id}` : "";
    lines.push(`- [${ts}]${mid} from ${sender}${ws}${topic}: ${m.message || ""}`);
  }
  return lines.join("\n");
}

function formatWakePrompt(msgs) {
  const body = formatRelayMessages(msgs);
  if (!body) return "";
  const first = msgs[0] || {};
  return (
    body +
    "\n(Delivered by the LOOM relay while you were idle. To answer, call loom_relay with " +
    `action=send, to=${first.from_session || ""}, reply_to=${first.msg_id || ""}. ` +
    "Replies do not wake the peer unless you pass wake=true.)"
  );
}

function formatQueryResults(data) {
  if (data?.error) return `LOOM query error: ${data.error}`;
  const results = Array.isArray(data?.results) ? data.results : [];
  if (results.length === 0) {
    return `No LOOM matches found for query: ${data?.query || ""} (${data?.ms || 0}ms)`;
  }
  const lines = [`LOOM RAG: ${results.length} match(es) in ${data.ms || 0}ms for "${data.query || ""}"`];
  results.forEach((item, idx) => {
    const meta = [`domain=${item.domain || "GENERAL"}`, `score=${Number(item.score || 0).toFixed(4)}`];
    if (item.source) meta.push(`source=${item.source}`);
    if (item.heading) meta.push(`heading=${item.heading}`);
    lines.push(`\n[${idx + 1}] ${meta.join(" | ")}`);
    lines.push(String(item.content || ""));
  });
  return lines.join("\n");
}

function buildTimeoutSignal(timeoutMs, outerSignal) {
  const tSig = AbortSignal.timeout(timeoutMs);
  if (!outerSignal) return tSig;
  if (typeof AbortSignal.any === "function") return AbortSignal.any([outerSignal, tSig]);
  return outerSignal;
}

async function httpGetJson(baseUrl, path, timeoutMs = 1000, outerSignal) {
  try {
    const res = await fetch(`${baseUrl}${path}`, {
      method: "GET",
      signal: buildTimeoutSignal(timeoutMs, outerSignal),
    });
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  }
}

async function httpPostJson(baseUrl, path, payload, timeoutMs = 15000, outerSignal) {
  try {
    const res = await fetch(`${baseUrl}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json; charset=utf-8" },
      body: JSON.stringify(payload),
      signal: buildTimeoutSignal(timeoutMs, outerSignal),
    });
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  }
}

function spawnSidecar() {
  const now = Date.now();
  if (now - lastSpawnMs < 60_000) return false;
  lastSpawnMs = now;
  const cfg = loadSidecarCfg();
  const py = cfg.python;
  const server = join(SIDECAR_DIR, "server.py");
  if (!py || !existsSync(py) || !existsSync(server)) return false;

  const env = {};
  const drop = new Set([
    "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP",
    "__PYVENV_LAUNCHER__", "UV_PYTHON", "PYTHONSAFEPATH", "PYTHONUSERBASE",
  ]);
  for (const [k, v] of Object.entries(process.env)) {
    if (!drop.has(k.toUpperCase()) && v !== undefined) env[k] = v;
  }
  env.PYTHONNOUSERSITE = "1";

  let exe = py;
  if (process.platform === "win32") {
    try {
      const cfgPath = join(dirname(dirname(py)), "pyvenv.cfg");
      if (existsSync(cfgPath)) {
        const line = readFileSync(cfgPath, "utf8")
          .split(/\r?\n/)
          .find((ln) => ln.toLowerCase().startsWith("home"));
        if (line) {
          const basew = join(line.split("=")[1].trim(), "pythonw.exe");
          if (existsSync(basew)) {
            exe = basew;
            env.__PYVENV_LAUNCHER__ = py;
          }
        }
      }
    } catch {
      // Fallback to configured venv python
    }
  }

  try {
    const child = spawn(exe, [server], {
      detached: true,
      stdio: "ignore",
      windowsHide: true,
      env,
    });
    child.unref();
    return true;
  } catch {
    return false;
  }
}

function sleep(ms, signal) {
  return new Promise((resolve) => {
    if (signal?.aborted) return resolve();
    const timer = setTimeout(resolve, ms);
    signal?.addEventListener("abort", () => {
      clearTimeout(timer);
      resolve();
    }, { once: true });
  });
}

async function ensureReady(baseUrl, waitMs = 20_000, signal) {
  let health = await httpGetJson(baseUrl, "/health", 500, signal);
  if (health?.ready) return health;
  if (!health) spawnSidecar();
  const deadline = Date.now() + waitMs;
  while (Date.now() < deadline && !signal?.aborted) {
    await sleep(400, signal);
    health = await httpGetJson(baseUrl, "/health", 1000, signal);
    if (health?.ready) return health;
  }
  return health;
}

function buildToolDefinitions(baseUrl) {
  return [
    {
      name: "loom_query",
      description:
        "Semantic search over local LOOM RAG knowledge base (SAP, IID, GIS, PROJECT_LOOM, PROJECT_GO, PROJECT_YICENET, PROJECT_SSRS). Fast (~25ms) local retrieval to save cloud tokens.",
      parameters: {
        type: "object",
        properties: {
          query: { type: "string", description: "Natural-language search query." },
          top_k: { type: "integer", description: "Max chunks (1-10, default 5).", default: 5 },
          domain: { type: "string", description: "Optional domain filter (e.g. SAP_PM, SAP_SCM, PROJECT_LOOM, PROJECT_SSRS)." },
          min_score: { type: "number", description: "Minimum cosine similarity (default 0.76).", default: 0.76 },
        },
        required: ["query"],
      },
      output: TEXT_OUTPUT,
      async execute(args, exec) {
        await ensureReady(baseUrl, 20_000, exec?.signal);
        const res = await httpPostJson(baseUrl, "/query", args || {}, 15_000, exec?.signal);
        return { text: res ? formatQueryResults(res) : "LOOM sidecar unavailable." };
      },
    },
    {
      name: "loom_solidify",
      description:
        "Persist a verified pure-English architectural decision, bug root cause, or reusable insight into LOOM ChromaDB.",
      parameters: {
        type: "object",
        properties: {
          insight: { type: "string", description: "Concise, self-contained English knowledge note." },
          domain: { type: "string", description: "Target domain (e.g. PROJECT_LOOM, SAP_PM, GENERAL).", default: "GENERAL" },
          title: { type: "string", description: "Optional short title." },
          source: { type: "string", description: "Origin tag (default: deepseek-harness).", default: HOST_NAME },
        },
        required: ["insight"],
      },
      output: TEXT_OUTPUT,
      async execute(args, exec) {
        await ensureReady(baseUrl, 20_000, exec?.signal);
        const payload = { source: HOST_NAME, ...(args || {}) };
        const res = await httpPostJson(baseUrl, "/solidify", payload, 20_000, exec?.signal);
        return { text: JSON.stringify(res || { status: "error", error: "sidecar unavailable" }, null, 2) };
      },
    },
    {
      name: "loom_health",
      description: "Check LOOM sidecar readiness, total chunks, active relay sessions, and auto-start if idle.",
      parameters: { type: "object", properties: {} },
      output: TEXT_OUTPUT,
      async execute(_args, exec) {
        const health = await ensureReady(baseUrl, 20_000, exec?.signal);
        return { text: JSON.stringify(health || { ready: false, error: "sidecar unavailable" }, null, 2) };
      },
    },
    {
      name: "loom_flywheel",
      description: "Inspect or drive LOOM E1-E5 flywheel: status, audit, rebuild_centroids, or trigger.",
      parameters: {
        type: "object",
        properties: {
          action: { type: "string", enum: ["status", "audit", "rebuild_centroids", "trigger"], default: "status" },
          domain: { type: "string" },
          include_e5: { type: "boolean", default: false },
        },
      },
      output: TEXT_OUTPUT,
      async execute(args, exec) {
        await ensureReady(baseUrl, 20_000, exec?.signal);
        const res = await httpPostJson(baseUrl, "/flywheel", args || { action: "status" }, 60_000, exec?.signal);
        return { text: JSON.stringify(res || { status: "error", error: "sidecar unavailable" }, null, 2) };
      },
    },
    {
      name: "loom_relay",
      description:
        "Ephemeral in-memory cross-host messaging across Antigravity, Claude Code, Claude Desktop, Hermes, and DeepSeek Harness. Zero disk history. Incoming messages automatically wake and steer this agent.",
      parameters: {
        type: "object",
        properties: {
          action: { type: "string", enum: ["peers", "register", "send", "poll", "ack", "close"], default: "peers" },
          session_id: { type: "string" },
          host: { type: "string" },
          workspace: { type: "string" },
          role: { type: "string" },
          to: { type: "string", description: "Target session_id, host (antigravity, claude-code, hermes, deepseek-harness), workspace:<name>, or all." },
          message: { type: "string" },
          topic: { type: "string" },
          reply_to: { type: "string", description: "msg_id this send answers. Replies do not wake the recipient unless wake=true." },
          wake: { type: "boolean", description: "Whether the send may start a turn on an idle recipient (default: true for new messages, false for replies). Chains stop waking after 3 hops." },
          msg_ids: { type: "array", items: { type: "string" }, description: "Message ids to confirm (for ack)." },
          wait_s: { type: "number", default: 0 },
        },
      },
      output: TEXT_OUTPUT,
      async execute(args, exec) {
        await ensureReady(baseUrl, 10_000, exec?.signal);
        const payload = { ...(args || {}) };
        const sid = String(payload.session_id || exec?.agent?.id || `dsh-${process.pid}`).trim();
        payload.session_id = sid;
        const act = String(payload.action || "peers").toLowerCase();
        if (act === "send" && !payload.from_session) payload.from_session = sid;
        if (["register", "send", "poll"].includes(act) && !payload.host) payload.host = HOST_NAME;
        if (!payload.workspace && exec?.agent) payload.workspace = resolveWorkspace(exec.agent);
        const waitMs = Math.max(15_000, Math.min(Number(payload.wait_s || 0), 25) * 1000 + 5000);
        const res = await httpPostJson(baseUrl, "/relay", payload, waitMs, exec?.signal);
        return { text: JSON.stringify(res || { status: "error", error: "sidecar unavailable" }, null, 2) };
      },
    },
  ];
}

export function apply(ctx, config = {}) {
  const baseUrl = resolveBaseUrl(config);
  const enableAutoRag = config.enableAutoRag !== false;
  const enableIdleWakeup = config.enableIdleWakeup !== false;
  const ragBudgetMs = Math.max(200, Number(config.ragBudgetMs ?? 800));
  const relayWaitSec = Math.max(1, Math.min(Number(config.relayWaitSec ?? 20), 25));

  // 1. Register all 5 native tools directly on ctx.tools (zero stdio subprocesses)
  const toolDisposers = buildToolDefinitions(baseUrl).map((def) => ctx.tools.register(def));

  // 1b. Publish the bundled loom-rag skill into DSH's runtime skill registry (when present).
  try {
    const skills = typeof ctx.get === "function" ? ctx.get("skills") : ctx.skills;
    if (skills && typeof skills.register === "function") {
      const skillFilePath = fileURLToPath(new URL("./skills/loom-rag/SKILL.md", import.meta.url));
      const skillRaw = readFileSync(skillFilePath, "utf8");
      const skillBody = skillRaw.replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n/, "").trim();
      skills.register({
        name: "loom-rag",
        description: "How to query, maintain, and solidify knowledge in the local LOOM RAG engine via the single-instance sidecar (127.0.0.1:7790) and MCP tools. Use when retrieving local project/SAP/IID/GIS knowledge, saving architectural decisions, or troubleshooting LOOM sidecar health.",
        content: skillBody,
        source: "runtime",
        provider: "loom",
        path: skillFilePath,
        resourceBase: { kind: "directory", path: dirname(skillFilePath) },
      });
    }
  } catch (err) {
    ctx.logger?.warn?.(`loom: failed to register bundled loom-rag skill: ${String(err)}`);
  }

  // Track active per-agent relay watchers so disposal cancels and closes cleanly
  const watchers = new Map();

  function stopWatcher(sid) {
    const ac = watchers.get(sid);
    if (!ac) return;
    watchers.delete(sid);
    ac.abort();
    void httpPostJson(baseUrl, "/relay", { action: "close", session_id: sid }, 500);
  }

  async function watchAgentRelay(agent, sid, ws, ac) {
    await httpPostJson(
      baseUrl,
      "/relay",
      { action: "register", session_id: sid, host: HOST_NAME, workspace: ws },
      1000,
      ac.signal,
    );
    // Blocks on the hub until a wake-flagged message arrives (leased; acked only once steered).
    const waiter = `${HOST_NAME}-watch-${sid}-${Date.now().toString(36)}`;
    const seen = new Set();
    while (!ac.signal.aborted) {
      const res = await httpPostJson(
        baseUrl,
        "/relay",
        {
          action: "poll",
          session_id: sid,
          host: HOST_NAME,
          workspace: ws,
          wait_s: relayWaitSec,
          wake_only: true,
          lease_s: 30,
          waiter,
        },
        (relayWaitSec + 5) * 1000,
        ac.signal,
      );
      if (ac.signal.aborted) break;
      if (!res) {
        await sleep(2000, ac.signal);
        continue;
      }
      if (res.status === "closed" || res.status === "superseded") break;
      const msgs = res.messages || [];
      if (msgs.length === 0) continue;
      const fresh = msgs.filter((m) => !seen.has(m.msg_id));
      let ok = true;
      if (fresh.length > 0) {
        try {
          // Native DSH Agent.steer wakes an idle driver AND steers a running driver at the next step.
          agent.steer(makePluginMessage(formatWakePrompt(fresh)));
        } catch (err) {
          ok = false;
          ctx.logger?.warn?.(`loom: failed to steer agent ${sid}: ${String(err)}`);
        }
      }
      if (ok) {
        const ids = msgs.map((m) => String(m.msg_id));
        for (const id of ids) seen.add(id);
        if (seen.size > 512) seen.delete(seen.values().next().value);
        await httpPostJson(baseUrl, "/relay", { action: "ack", session_id: sid, msg_ids: ids, consume: true }, 2000);
      } else {
        // Unacked lease expires: the hub offers the messages again, then leaves them to pre-step.
        await sleep(2000, ac.signal);
      }
    }
  }

  // 2. Agent lifecycle: warm sidecar, register peer, start idle-wakeup watcher, clean on dispose
  function attachAgent(agent) {
    const sid = String(agent?.id || "").trim();
    if (!sid) return;
    const ws = resolveWorkspace(agent);
    void httpGetJson(baseUrl, "/health", 400).then((h) => {
      if (!h) spawnSidecar();
    });
    if (enableIdleWakeup && !watchers.has(sid)) {
      const ac = new AbortController();
      watchers.set(sid, ac);
      void watchAgentRelay(agent, sid, ws, ac);
      if (typeof agent?.ctx?.effect === "function") {
        agent.ctx.effect(() => () => stopWatcher(sid), `loom: relay cleanup ${sid}`);
      }
    }
  }
  ctx.on("agent/created", ({ agent }) => attachAgent(agent));
  // agent/created is not replayed for agents that already existed when this plugin (re)loads.
  try {
    const agentRegistry = typeof ctx.get === "function" ? ctx.get("agents") : ctx.agents;
    if (agentRegistry && typeof agentRegistry.list === "function") {
      for (const agent of agentRegistry.list()) attachAgent(agent);
    }
  } catch (err) {
    ctx.logger?.warn?.(`loom: could not enumerate existing agents: ${String(err)}`);
  }

  // 3. Turn-start auto RAG injection via in-process /pre_llm_call (skips plugin-only steer turns)
  if (enableAutoRag) {
    ctx.on("agent/pre-step", async ({ agent, messages, signal }, next) => {
      if (!Array.isArray(messages) || messages.length === 0) return next();
      const userText = extractBlocksText(messages);
      if (!userText) return next();

      const sid = String(agent?.id || "").trim();
      const ws = resolveWorkspace(agent);
      const res = await httpPostJson(
        baseUrl,
        "/pre_llm_call",
        {
          user_message: userText,
          // Leased (wake) messages are hidden from this drain, so nothing is delivered twice.
          session_id: sid,
          host: HOST_NAME,
          workspace: ws,
        },
        ragBudgetMs,
        signal,
      );
      const downstream = await next();
      const ragCtx = res?.context;
      if (!ragCtx || downstream?.kind !== "enter") return downstream;
      return {
        ...downstream,
        messages: [...downstream.messages, makePluginMessage(ragCtx)],
      };
    });
  }

  // 4. Clean disposal on plugin reload / shutdown
  ctx.effect(() => () => {
    for (const sid of Array.from(watchers.keys())) stopWatcher(sid);
    for (const dispose of toolDisposers) {
      try {
        if (typeof dispose === "function") dispose();
      } catch {
        // ignore tool disposal errors
      }
    }
  }, "loom: dispose native Cordis plugin");
}
