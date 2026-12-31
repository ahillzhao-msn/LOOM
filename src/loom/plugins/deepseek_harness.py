"""DeepSeek Harness (dsh) native Cordis plugin adapter.

Ships a zero-dependency native ESM Cordis plugin (~/.dsh/plugins/loom/index.mjs)
that integrates directly with DSH's in-process extension seams instead of spawning
Python hook subprocesses or stdio MCP bridges:
  - ctx.tools.register(...)  -> native loom_query / loom_solidify / loom_health / loom_flywheel / loom_relay
  - agent/created            -> registers ephemeral relay + starts background long-poll idle wakeup (agent.steer)
  - agent/pre-step           -> in-process HTTP /pre_llm_call RAG injection (<800ms budget)
  - agent.ctx.effect         -> deterministic /relay close cleanup on session disposal
  - ~/.dsh/skills/loom-rag   -> live-watched SKILL.md via @deepseek-ai/dsh-skill-filesystem
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from loom._winflags import NO_WINDOW
from loom.plugins.base import (
    CAP_AUTO_INJECT,
    CAP_HOOKS,
    CAP_IDLE_WAKEUP,
    CAP_MCP,
    CAP_MIDTURN_RELAY,
    CAP_NATIVE_PLUGIN,
    CAP_RELAY_AUTO,
    CAP_SIDECAR_HTTP,
    CAP_SKILLS,
    HostPluginAdapter,
    InstallReport,
    McpStdioMixin,
    PluginSpec,
    RuntimeEnv,
    SidecarHookMixin,
    VerifyReport,
)

BUNDLE_PACKAGE = "loom-dsh-plugin"
_LEGACY_BRIDGE_IDS = frozenset({"mcp-loom", "hooks-loom"})


def _inserted_rows(data: Any) -> list[dict[str, Any]]:
    """Rows that a parsed cordis patch inserts."""
    return [
        row
        for entry in (data if isinstance(data, list) else [])
        if isinstance(entry, dict) and isinstance(entry.get("insert"), list)
        for row in entry["insert"]
        if isinstance(row, dict)
    ]


class DeepSeekHarnessPluginAdapter(SidecarHookMixin, McpStdioMixin, HostPluginAdapter):
    """Packages LOOM as a first-class native Cordis plugin for DeepSeek Harness (dsh)."""

    platform_id = "deepseek-harness"
    display_name = "DeepSeek Harness (dsh)"
    capabilities = frozenset({
        CAP_NATIVE_PLUGIN,
        CAP_MCP,
        CAP_SKILLS,
        CAP_HOOKS,
        CAP_SIDECAR_HTTP,
        CAP_AUTO_INJECT,
        CAP_RELAY_AUTO,
        CAP_MIDTURN_RELAY,
        CAP_IDLE_WAKEUP,
    })

    def hook_events(self) -> tuple[str, ...]:
        return ("agent/created", "agent/pre-step", "relay/idle-wakeup", "agent/dispose")

    def detect_dsh_home(self, runtime: RuntimeEnv) -> Path | None:
        env_home = os.environ.get("DSH_HOME", "").strip()
        if env_home:
            p = Path(env_home)
            if p.is_dir():
                return p
        default_home = runtime.home / ".dsh"
        if default_home.is_dir():
            return default_home
        return None

    def _profile_patch_files(self, dsh_home: Path) -> list[Path]:
        profiles_dir = dsh_home / "profiles"
        if not profiles_dir.is_dir():
            return []
        found: list[Path] = []
        for child in sorted(profiles_dir.iterdir()):
            if not child.is_dir() or child.name == "node_modules":
                continue
            patch_file = child / "cordis.patch.yml"
            if patch_file.is_file() or (child / "cordis.yml").is_file():
                found.append(patch_file)
        return found

    def detect_target(self, runtime: RuntimeEnv) -> Path | None:
        dsh_home = self.detect_dsh_home(runtime)
        if dsh_home is None:
            return None
        patches = self._profile_patch_files(dsh_home)
        if patches:
            return patches[0]
        return dsh_home / "plugins" / "loom"

    def _build_patch_rows(self, spec: PluginSpec) -> list[dict[str, Any]]:
        return [
            {
                "id": spec.name,
                "name": "../../plugins/loom/index.mjs",
                "config": {
                    "sidecarPort": spec.sidecar_port,
                    "enableAutoRag": True,
                    "enableIdleWakeup": True,
                    "ragBudgetMs": 800,
                    "relayWaitSec": 20,
                },
            }
        ]

    def _bundle_files(self, spec: PluginSpec, runtime: RuntimeEnv) -> dict[str, str]:
        """Package files that make the plugin a DSH bundle, which DSH lists on its Plugins page."""
        import yaml

        svg = spec.load_logo_svg(runtime.repo_root)
        package: dict[str, Any] = {
            "name": BUNDLE_PACKAGE,
            "version": spec.version,
            "description": spec.description,
            "license": spec.license,
            "repository": spec.repository,
            "type": "module",
            "main": "index.mjs",
            "exports": {
                ".": "./index.mjs",
                "./package.json": "./package.json",
                "./cordis.patch.yml": "./cordis.patch.yml",
                "./locale/*.json": "./locale/*.json",
            },
            "dsh": {"bundle": {"patch": "./cordis.patch.yml"}},
        }
        if svg:
            package["icon"] = "./icon.svg"
        rows = [{**row, "name": BUNDLE_PACKAGE} for row in self._build_patch_rows(spec)]
        zh = "通过本机 LOOM 后台进程提供语义检索、知识沉淀和跨会话消息，并在每轮对话开始时自动注入相关知识。"
        files = {
            "package.json": json.dumps(package, indent=2, ensure_ascii=False) + "\n",
            "cordis.patch.yml": yaml.safe_dump([{"insert": rows}], sort_keys=False, allow_unicode=True),
        }
        for lang, title, text in (("en", spec.display_name, spec.description), ("zh", "LOOM 本地知识库", zh)):
            meta = {"meta": {"title": title, "description": text}}
            files[f"locale/{lang}.json"] = json.dumps(meta, indent=2, ensure_ascii=False) + "\n"
        if svg:
            files["icon.svg"] = svg
        return files

    @staticmethod
    def _find_dsh_cli() -> str | None:
        found = shutil.which("dsh")
        if found:
            return found
        local = os.environ.get("LOCALAPPDATA", "")
        cli = Path(local, "Programs", "DeepSeek Harness", "resources", "runtime", "cli", "bin", "dsh.cmd")
        return str(cli) if local and cli.is_file() else None

    @staticmethod
    def _bundle_selected(profile_dir: Path) -> bool:
        try:
            manifest = json.loads((profile_dir / "package.json").read_text(encoding="utf-8"))
            return (
                BUNDLE_PACKAGE in manifest["dependencies"]
                and BUNDLE_PACKAGE in manifest["dsh"]["profile"]["bundles"]
            )
        except (OSError, ValueError, KeyError, TypeError):
            return False

    @staticmethod
    def _other_loom_bundles(profile_dir: Path, row_id: str) -> list[str]:
        """Bundles of this profile that mount LOOM under another package name."""
        import yaml

        def read_json(path: Path) -> Any:
            return json.loads(path.read_text(encoding="utf-8"))

        try:
            names = read_json(profile_dir / "package.json")["dsh"]["profile"]["bundles"]
        except (OSError, ValueError, KeyError, TypeError):
            return []
        found: list[str] = []
        for name in names:
            if name == BUNDLE_PACKAGE:
                continue
            try:
                root = profile_dir / "node_modules" / name
                patches = read_json(root / "package.json")["dsh"]["bundle"]["patch"]
                for rel in [patches] if isinstance(patches, str) else patches:
                    data = yaml.safe_load((root / rel).read_text(encoding="utf-8"))
                    if any(row.get("id") == row_id for row in _inserted_rows(data)):
                        found.append(name)
                        break
            except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
                continue  # DSH's own bundles are not in the profile's node_modules
        return found

    @staticmethod
    def _dsh_plugin(cli: str, dsh_home: Path, profile_dir: Path, *args: str) -> tuple[bool, str]:
        """Run DSH's own package command in a profile. Returns success and the end of its output."""
        try:
            run = subprocess.run(
                [cli, "plugin", "--profile", profile_dir.name, *args],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
                env={**os.environ, "DSH_HOME": str(dsh_home)}, cwd=str(dsh_home), creationflags=NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)
        return run.returncode == 0, (run.stderr or run.stdout).strip()[-300:] or f"exit code {run.returncode}"

    def _install_bundle(self, cli: str, dsh_home: Path, profile_dir: Path, plugin_dir: Path) -> str | None:
        """Install the bundle with DSH's own package command. Returns an error text, or None."""
        ok, output = self._dsh_plugin(cli, dsh_home, profile_dir, "add", str(plugin_dir))
        return None if ok and self._bundle_selected(profile_dir) else output

    def _remove_bundles(self, cli: str | None, dsh_home: Path, profile_dir: Path, names: list[str]) -> str | None:
        """Remove bundles from a profile (their source folders stay). Returns an error text, or None."""
        if not names:
            return None
        if cli is None:
            return "the dsh command was not found"
        ok, output = self._dsh_plugin(cli, dsh_home, profile_dir, "remove", *names)
        return None if ok else output

    @staticmethod
    def _edit_patch_text(raw: str, managed_ids: set[str], rows: list[dict[str, Any]], *, empty: bool) -> str:
        """Drop the managed rows and append `rows` line by line; every other line stays as it is."""
        import yaml

        def row_id(node: yaml.Node) -> str | None:
            pairs = node.value if isinstance(node, yaml.MappingNode) else []
            return next((v.value for k, v in pairs if k.value == "id"), None)

        doomed: list[int] = []
        root = yaml.compose(raw, Loader=yaml.SafeLoader)
        for entry in root.value if isinstance(root, yaml.SequenceNode) else []:
            pairs = entry.value if isinstance(entry, yaml.MappingNode) else []
            items = next((v.value for k, v in pairs if k.value == "insert" and isinstance(v, yaml.SequenceNode)), [])
            gone = [item for item in items if row_id(item) in managed_ids]
            doomed += [node.start_mark.line for node in ([entry] if gone and len(gone) == len(items) else gone)]

        lines = raw.splitlines(keepends=True)
        for start in reversed(doomed):
            indent = len(lines[start]) - len(lines[start].lstrip())
            last = start
            for i in range(start + 1, len(lines)):
                text = lines[i].strip()
                if not text or text.startswith("#"):
                    continue
                if len(lines[i]) - len(lines[i].lstrip()) <= indent:
                    break
                last = i
            del lines[start:last + 1]
        if empty:
            lines = [line for line in lines if line.strip() != "[]"]
        text = "".join(lines)
        if rows or empty:
            if text and not text.endswith("\n"):
                text += "\n"
            text += yaml.safe_dump([{"insert": rows}] if rows else [], sort_keys=False, allow_unicode=True)
        return text

    @classmethod
    def _merge_cordis_patch(
        cls,
        patch_path: Path,
        rows: list[dict[str, Any]],
        *,
        backup: bool = True,
    ) -> None:
        """Idempotently merge native LOOM Cordis row (or, without rows, remove it) while migrating away legacy bridge rows.

        The file belongs to the user: it is not written when nothing changes, and comments are kept.
        """
        import yaml

        patch_path.parent.mkdir(parents=True, exist_ok=True)
        # Bytes, so that the user's line endings survive.
        raw = patch_path.read_bytes().decode("utf-8") if patch_path.exists() else ""
        data = yaml.safe_load(raw) if raw.strip() else []
        if not isinstance(data, list):
            data = []

        managed_ids = {"loom", *(r["id"] for r in rows), *_LEGACY_BRIDGE_IDS}
        entries: list[Any] = []
        for entry in data:
            inserted = entry.get("insert") if isinstance(entry, dict) else None
            if isinstance(inserted, list):
                kept = [i for i in inserted if not (isinstance(i, dict) and i.get("id") in managed_ids)]
                if len(kept) < len(inserted):
                    if not kept:
                        continue
                    entry = {**entry, "insert": kept}
            entries.append(entry)
        expected = [*entries, {"insert": rows}] if rows else entries
        if patch_path.exists() and expected == data:
            return

        try:
            updated = cls._edit_patch_text(raw, managed_ids, rows, empty=not entries)
            edited = yaml.safe_load(updated) == expected
        except yaml.YAMLError:
            edited = False
        if not edited:
            # Unusual layout (flow style, anchors): rewrite the file rather than risk a bad edit.
            updated = (
                "# Cordis profile patch layer (native LOOM plugin: id=loom).\n"
                "# Preserves all non-LOOM entries; live-reloaded when patchReload: live.\n"
            ) + yaml.safe_dump(expected, sort_keys=False, allow_unicode=True, default_flow_style=False)
        if backup and patch_path.exists():
            bak = patch_path.with_suffix(patch_path.suffix + ".bak-pre-loom")
            if not bak.exists():
                shutil.copy2(patch_path, bak)
        patch_path.write_bytes(updated.encode("utf-8"))

    @staticmethod
    def _render_cordis_plugin_mjs(spec: PluginSpec) -> str:
        port = spec.sidecar_port
        default_top_k = spec.default_top_k
        default_min_score = spec.default_min_score
        return f'''/**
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
import {{ randomUUID }} from "node:crypto";
import {{ spawn }} from "node:child_process";
import {{ existsSync, readFileSync }} from "node:fs";
import {{ homedir }} from "node:os";
import {{ basename, dirname, join }} from "node:path";
import {{ fileURLToPath }} from "node:url";

export const name = "loom";
export const inject = ["tools"];

const HOST_NAME = "deepseek-harness";
const SIDECAR_DIR = join(homedir(), ".loom", "sidecar");
const PLUGIN_SOURCE = Object.freeze({{ kind: "loom", form: "notice", summary: "LOOM knowledge context" }});
const TEXT_OUTPUT = Object.freeze({{
  schema: {{
    type: "object",
    properties: {{ text: {{ type: "string" }} }},
    required: ["text"],
    additionalProperties: false,
  }},
  render(_args, value) {{
    return [{{ type: "text", text: String(value?.text ?? "") }}];
  }},
}});

let lastSpawnMs = 0;

function deepFreeze(obj) {{
  if (obj && typeof obj === "object" && !Object.isFrozen(obj)) {{
    Object.freeze(obj);
    for (const v of Object.values(obj)) deepFreeze(v);
  }}
  return obj;
}}

function makePluginMessage(text) {{
  return deepFreeze({{
    id: randomUUID(),
    role: "user",
    content: [{{ type: "text", text }}],
    source: PLUGIN_SOURCE,
  }});
}}

function loadSidecarCfg() {{
  try {{
    return JSON.parse(readFileSync(join(SIDECAR_DIR, "config.json"), "utf8"));
  }} catch {{
    return {{}};
  }}
}}

function resolveBaseUrl(config) {{
  if (config?.sidecarUrl) return String(config.sidecarUrl).replace(/\\/+$/, "");
  const cfg = loadSidecarCfg();
  const port = Number(config?.sidecarPort ?? cfg.port ?? {port});
  return `http://127.0.0.1:${{port}}`;
}}

function resolveWorkspace(agent) {{
  const cwd = agent?.session?.header?.cwd;
  return typeof cwd === "string" && cwd.trim() ? basename(cwd.trim()) : "";
}}

function extractBlocksText(messages) {{
  const parts = [];
  for (const m of messages || []) {{
    if (m?.source?.kind === "loom") continue;
    for (const block of m?.content || []) {{
      if (block?.type === "text" && typeof block.text === "string" && block.text.trim()) {{
        parts.push(block.text.trim());
      }}
    }}
  }}
  return parts.join("\\n").trim();
}}

function formatRelayMessages(msgs) {{
  if (!Array.isArray(msgs) || msgs.length === 0) return "";
  const lines = ["▎Ephemeral Peer Relay (in-memory only, session-scoped):"];
  for (const m of msgs) {{
    const ts = new Date((Number(m.ts) || Date.now() / 1000) * 1000).toTimeString().slice(0, 8);
    const sender = `${{m.from_host || "peer"}}:${{m.from_session || "?"}}`;
    const ws = m.from_workspace ? ` (${{m.from_workspace}})` : "";
    const topic = m.topic ? ` [${{m.topic}}]` : "";
    const mid = m.msg_id ? ` #${{m.msg_id}}` : "";
    lines.push(`- [${{ts}}]${{mid}} from ${{sender}}${{ws}}${{topic}}: ${{m.message || ""}}`);
  }}
  return lines.join("\\n");
}}

function formatWakePrompt(msgs) {{
  const body = formatRelayMessages(msgs);
  if (!body) return "";
  const first = msgs[0] || {{}};
  return (
    body +
    "\\n(Delivered by the LOOM relay while you were idle. To answer, call loom_relay with " +
    `action=send, to=${{first.from_session || ""}}, reply_to=${{first.msg_id || ""}}. ` +
    "Replies do not wake the peer unless you pass wake=true.)"
  );
}}

function formatQueryResults(data) {{
  if (data?.error) return `LOOM query error: ${{data.error}}`;
  const results = Array.isArray(data?.results) ? data.results : [];
  if (results.length === 0) {{
    return `No LOOM matches found for query: ${{data?.query || ""}} (${{data?.ms || 0}}ms)`;
  }}
  const lines = [`LOOM RAG: ${{results.length}} match(es) in ${{data.ms || 0}}ms for "${{data.query || ""}}"`];
  results.forEach((item, idx) => {{
    const meta = [`domain=${{item.domain || "GENERAL"}}`, `score=${{Number(item.score || 0).toFixed(4)}}`];
    if (item.source) meta.push(`source=${{item.source}}`);
    if (item.heading) meta.push(`heading=${{item.heading}}`);
    lines.push(`\\n[${{idx + 1}}] ${{meta.join(" | ")}}`);
    lines.push(String(item.content || ""));
  }});
  return lines.join("\\n");
}}

function buildTimeoutSignal(timeoutMs, outerSignal) {{
  const tSig = AbortSignal.timeout(timeoutMs);
  if (!outerSignal) return tSig;
  if (typeof AbortSignal.any === "function") return AbortSignal.any([outerSignal, tSig]);
  return outerSignal;
}}

async function httpGetJson(baseUrl, path, timeoutMs = 1000, outerSignal) {{
  try {{
    const res = await fetch(`${{baseUrl}}${{path}}`, {{
      method: "GET",
      signal: buildTimeoutSignal(timeoutMs, outerSignal),
    }});
    if (!res.ok) return null;
    return await res.json();
  }} catch {{
    return null;
  }}
}}

async function httpPostJson(baseUrl, path, payload, timeoutMs = 15000, outerSignal) {{
  try {{
    const res = await fetch(`${{baseUrl}}${{path}}`, {{
      method: "POST",
      headers: {{ "Content-Type": "application/json; charset=utf-8" }},
      body: JSON.stringify(payload),
      signal: buildTimeoutSignal(timeoutMs, outerSignal),
    }});
    if (!res.ok) return null;
    return await res.json();
  }} catch {{
    return null;
  }}
}}

function spawnSidecar() {{
  const now = Date.now();
  if (now - lastSpawnMs < 60_000) return false;
  lastSpawnMs = now;
  const cfg = loadSidecarCfg();
  const py = cfg.python;
  const server = join(SIDECAR_DIR, "server.py");
  if (!py || !existsSync(py) || !existsSync(server)) return false;

  const env = {{}};
  const drop = new Set([
    "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP",
    "__PYVENV_LAUNCHER__", "UV_PYTHON", "PYTHONSAFEPATH", "PYTHONUSERBASE",
  ]);
  for (const [k, v] of Object.entries(process.env)) {{
    if (!drop.has(k.toUpperCase()) && v !== undefined) env[k] = v;
  }}
  env.PYTHONNOUSERSITE = "1";

  let exe = py;
  if (process.platform === "win32") {{
    try {{
      const cfgPath = join(dirname(dirname(py)), "pyvenv.cfg");
      if (existsSync(cfgPath)) {{
        const line = readFileSync(cfgPath, "utf8")
          .split(/\\r?\\n/)
          .find((ln) => ln.toLowerCase().startsWith("home"));
        if (line) {{
          const basew = join(line.split("=")[1].trim(), "pythonw.exe");
          if (existsSync(basew)) {{
            exe = basew;
            env.__PYVENV_LAUNCHER__ = py;
          }}
        }}
      }}
    }} catch {{
      // Fallback to configured venv python
    }}
  }}

  try {{
    const child = spawn(exe, [server], {{
      detached: true,
      stdio: "ignore",
      windowsHide: true,
      env,
    }});
    child.unref();
    return true;
  }} catch {{
    return false;
  }}
}}

function sleep(ms, signal) {{
  return new Promise((resolve) => {{
    if (signal?.aborted) return resolve();
    const timer = setTimeout(resolve, ms);
    signal?.addEventListener("abort", () => {{
      clearTimeout(timer);
      resolve();
    }}, {{ once: true }});
  }});
}}

async function ensureReady(baseUrl, waitMs = 20_000, signal) {{
  let health = await httpGetJson(baseUrl, "/health", 500, signal);
  if (health?.ready) return health;
  if (!health) spawnSidecar();
  const deadline = Date.now() + waitMs;
  while (Date.now() < deadline && !signal?.aborted) {{
    await sleep(400, signal);
    health = await httpGetJson(baseUrl, "/health", 1000, signal);
    if (health?.ready) return health;
  }}
  return health;
}}

function buildToolDefinitions(baseUrl) {{
  return [
    {{
      name: "loom_query",
      description:
        "Semantic search over local LOOM RAG knowledge base (SAP, IID, GIS, PROJECT_LOOM, PROJECT_GO, PROJECT_YICENET, PROJECT_SSRS). Fast (~25ms) local retrieval to save cloud tokens.",
      parameters: {{
        type: "object",
        properties: {{
          query: {{ type: "string", description: "Natural-language search query." }},
          top_k: {{ type: "integer", description: "Max chunks (1-10, default {default_top_k}).", default: {default_top_k} }},
          domain: {{ type: "string", description: "Optional domain filter (e.g. SAP_PM, SAP_SCM, PROJECT_LOOM, PROJECT_SSRS)." }},
          min_score: {{ type: "number", description: "Minimum cosine similarity (default {default_min_score}).", default: {default_min_score} }},
        }},
        required: ["query"],
      }},
      output: TEXT_OUTPUT,
      async execute(args, exec) {{
        await ensureReady(baseUrl, 20_000, exec?.signal);
        const res = await httpPostJson(baseUrl, "/query", args || {{}}, 15_000, exec?.signal);
        return {{ text: res ? formatQueryResults(res) : "LOOM sidecar unavailable." }};
      }},
    }},
    {{
      name: "loom_solidify",
      description:
        "Persist a verified pure-English architectural decision, bug root cause, or reusable insight into LOOM ChromaDB.",
      parameters: {{
        type: "object",
        properties: {{
          insight: {{ type: "string", description: "Concise, self-contained English knowledge note." }},
          domain: {{ type: "string", description: "Target domain (e.g. PROJECT_LOOM, SAP_PM, GENERAL).", default: "GENERAL" }},
          title: {{ type: "string", description: "Optional short title." }},
          source: {{ type: "string", description: "Origin tag (default: deepseek-harness).", default: HOST_NAME }},
        }},
        required: ["insight"],
      }},
      output: TEXT_OUTPUT,
      async execute(args, exec) {{
        await ensureReady(baseUrl, 20_000, exec?.signal);
        const payload = {{ source: HOST_NAME, ...(args || {{}}) }};
        const res = await httpPostJson(baseUrl, "/solidify", payload, 20_000, exec?.signal);
        return {{ text: JSON.stringify(res || {{ status: "error", error: "sidecar unavailable" }}, null, 2) }};
      }},
    }},
    {{
      name: "loom_health",
      description: "Check LOOM sidecar readiness, total chunks, active relay sessions, and auto-start if idle.",
      parameters: {{ type: "object", properties: {{}} }},
      output: TEXT_OUTPUT,
      async execute(_args, exec) {{
        const health = await ensureReady(baseUrl, 20_000, exec?.signal);
        return {{ text: JSON.stringify(health || {{ ready: false, error: "sidecar unavailable" }}, null, 2) }};
      }},
    }},
    {{
      name: "loom_flywheel",
      description: "Inspect or drive LOOM E1-E5 flywheel: status, audit, rebuild_centroids, or trigger.",
      parameters: {{
        type: "object",
        properties: {{
          action: {{ type: "string", enum: ["status", "audit", "rebuild_centroids", "trigger"], default: "status" }},
          domain: {{ type: "string" }},
          include_e5: {{ type: "boolean", default: false }},
        }},
      }},
      output: TEXT_OUTPUT,
      async execute(args, exec) {{
        await ensureReady(baseUrl, 20_000, exec?.signal);
        const res = await httpPostJson(baseUrl, "/flywheel", args || {{ action: "status" }}, 60_000, exec?.signal);
        return {{ text: JSON.stringify(res || {{ status: "error", error: "sidecar unavailable" }}, null, 2) }};
      }},
    }},
    {{
      name: "loom_relay",
      description:
        "Ephemeral in-memory cross-host messaging across Antigravity, Claude Code, Claude Desktop, Hermes, and DeepSeek Harness. Zero disk history. Incoming messages automatically wake and steer this agent.",
      parameters: {{
        type: "object",
        properties: {{
          action: {{ type: "string", enum: ["peers", "register", "send", "poll", "ack", "close"], default: "peers" }},
          session_id: {{ type: "string" }},
          host: {{ type: "string" }},
          workspace: {{ type: "string" }},
          role: {{ type: "string" }},
          to: {{ type: "string", description: "Target session_id, host (antigravity, claude-code, hermes, deepseek-harness), workspace:<name>, or all." }},
          message: {{ type: "string" }},
          topic: {{ type: "string" }},
          reply_to: {{ type: "string", description: "msg_id this send answers. Replies do not wake the recipient unless wake=true." }},
          wake: {{ type: "boolean", description: "Whether the send may start a turn on an idle recipient (default: true for new messages, false for replies). Chains stop waking after 3 hops." }},
          msg_ids: {{ type: "array", items: {{ type: "string" }}, description: "Message ids to confirm (for ack)." }},
          wait_s: {{ type: "number", default: 0 }},
        }},
      }},
      output: TEXT_OUTPUT,
      async execute(args, exec) {{
        await ensureReady(baseUrl, 10_000, exec?.signal);
        const payload = {{ ...(args || {{}}) }};
        const sid = String(payload.session_id || exec?.agent?.id || `dsh-${{process.pid}}`).trim();
        payload.session_id = sid;
        const act = String(payload.action || "peers").toLowerCase();
        if (act === "send" && !payload.from_session) payload.from_session = sid;
        if (["register", "send", "poll"].includes(act) && !payload.host) payload.host = HOST_NAME;
        if (!payload.workspace && exec?.agent) payload.workspace = resolveWorkspace(exec.agent);
        const waitMs = Math.max(15_000, Math.min(Number(payload.wait_s || 0), 25) * 1000 + 5000);
        const res = await httpPostJson(baseUrl, "/relay", payload, waitMs, exec?.signal);
        return {{ text: JSON.stringify(res || {{ status: "error", error: "sidecar unavailable" }}, null, 2) }};
      }},
    }},
  ];
}}

export function apply(ctx, config = {{}}) {{
  const baseUrl = resolveBaseUrl(config);
  const enableAutoRag = config.enableAutoRag !== false;
  const enableIdleWakeup = config.enableIdleWakeup !== false;
  const ragBudgetMs = Math.max(200, Number(config.ragBudgetMs ?? 800));
  const relayWaitSec = Math.max(1, Math.min(Number(config.relayWaitSec ?? 20), 25));

  // 1. Register all 5 native tools directly on ctx.tools (zero stdio subprocesses)
  const toolDisposers = buildToolDefinitions(baseUrl).map((def) => ctx.tools.register(def));

  // 1b. Publish the bundled loom-rag skill into DSH's runtime skill registry (when present).
  try {{
    const skills = typeof ctx.get === "function" ? ctx.get("skills") : ctx.skills;
    if (skills && typeof skills.register === "function") {{
      const skillFilePath = fileURLToPath(new URL("./skills/loom-rag/SKILL.md", import.meta.url));
      const skillRaw = readFileSync(skillFilePath, "utf8");
      const skillBody = skillRaw.replace(/^---\\r?\\n[\\s\\S]*?\\r?\\n---\\r?\\n/, "").trim();
      skills.register({{
        name: "loom-rag",
        description: "How to query, maintain, and solidify knowledge in the local LOOM RAG engine via the single-instance sidecar (127.0.0.1:7790) and MCP tools. Use when retrieving local project/SAP/IID/GIS knowledge, saving architectural decisions, or troubleshooting LOOM sidecar health.",
        content: skillBody,
        source: "runtime",
        provider: "loom",
        path: skillFilePath,
        resourceBase: {{ kind: "directory", path: dirname(skillFilePath) }},
      }});
    }}
  }} catch (err) {{
    ctx.logger?.warn?.(`loom: failed to register bundled loom-rag skill: ${{String(err)}}`);
  }}

  // Track active per-agent relay watchers so disposal cancels and closes cleanly
  const watchers = new Map();

  function stopWatcher(sid) {{
    const ac = watchers.get(sid);
    if (!ac) return;
    watchers.delete(sid);
    ac.abort();
    void httpPostJson(baseUrl, "/relay", {{ action: "close", session_id: sid }}, 500);
  }}

  async function watchAgentRelay(agent, sid, ws, ac) {{
    await httpPostJson(
      baseUrl,
      "/relay",
      {{ action: "register", session_id: sid, host: HOST_NAME, workspace: ws }},
      1000,
      ac.signal,
    );
    // Blocks on the hub until a wake-flagged message arrives (leased; acked only once steered).
    const waiter = `${{HOST_NAME}}-watch-${{sid}}-${{Date.now().toString(36)}}`;
    const seen = new Set();
    while (!ac.signal.aborted) {{
      const res = await httpPostJson(
        baseUrl,
        "/relay",
        {{
          action: "poll",
          session_id: sid,
          host: HOST_NAME,
          workspace: ws,
          wait_s: relayWaitSec,
          wake_only: true,
          lease_s: 30,
          waiter,
        }},
        (relayWaitSec + 5) * 1000,
        ac.signal,
      );
      if (ac.signal.aborted) break;
      if (!res) {{
        await sleep(2000, ac.signal);
        continue;
      }}
      if (res.status === "closed" || res.status === "superseded") break;
      const msgs = res.messages || [];
      if (msgs.length === 0) continue;
      const fresh = msgs.filter((m) => !seen.has(m.msg_id));
      let ok = true;
      if (fresh.length > 0) {{
        try {{
          // Native DSH Agent.steer wakes an idle driver AND steers a running driver at the next step.
          agent.steer(makePluginMessage(formatWakePrompt(fresh)));
        }} catch (err) {{
          ok = false;
          ctx.logger?.warn?.(`loom: failed to steer agent ${{sid}}: ${{String(err)}}`);
        }}
      }}
      if (ok) {{
        const ids = msgs.map((m) => String(m.msg_id));
        for (const id of ids) seen.add(id);
        if (seen.size > 512) seen.delete(seen.values().next().value);
        await httpPostJson(baseUrl, "/relay", {{ action: "ack", session_id: sid, msg_ids: ids, consume: true }}, 2000);
      }} else {{
        // Unacked lease expires: the hub offers the messages again, then leaves them to pre-step.
        await sleep(2000, ac.signal);
      }}
    }}
  }}

  // 2. Agent lifecycle: warm sidecar, register peer, start idle-wakeup watcher, clean on dispose
  function attachAgent(agent) {{
    const sid = String(agent?.id || "").trim();
    if (!sid) return;
    const ws = resolveWorkspace(agent);
    void httpGetJson(baseUrl, "/health", 400).then((h) => {{
      if (!h) spawnSidecar();
    }});
    if (enableIdleWakeup && !watchers.has(sid)) {{
      const ac = new AbortController();
      watchers.set(sid, ac);
      void watchAgentRelay(agent, sid, ws, ac);
      if (typeof agent?.ctx?.effect === "function") {{
        agent.ctx.effect(() => () => stopWatcher(sid), `loom: relay cleanup ${{sid}}`);
      }}
    }}
  }}
  ctx.on("agent/created", ({{ agent }}) => attachAgent(agent));
  // agent/created is not replayed for agents that already existed when this plugin (re)loads.
  try {{
    const agentRegistry = typeof ctx.get === "function" ? ctx.get("agents") : ctx.agents;
    if (agentRegistry && typeof agentRegistry.list === "function") {{
      for (const agent of agentRegistry.list()) attachAgent(agent);
    }}
  }} catch (err) {{
    ctx.logger?.warn?.(`loom: could not enumerate existing agents: ${{String(err)}}`);
  }}

  // 3. Turn-start auto RAG injection via in-process /pre_llm_call (skips plugin-only steer turns)
  if (enableAutoRag) {{
    ctx.on("agent/pre-step", async ({{ agent, messages, signal }}, next) => {{
      if (!Array.isArray(messages) || messages.length === 0) return next();
      const userText = extractBlocksText(messages);
      if (!userText) return next();

      const sid = String(agent?.id || "").trim();
      const ws = resolveWorkspace(agent);
      const res = await httpPostJson(
        baseUrl,
        "/pre_llm_call",
        {{
          user_message: userText,
          // Leased (wake) messages are hidden from this drain, so nothing is delivered twice.
          session_id: sid,
          host: HOST_NAME,
          workspace: ws,
        }},
        ragBudgetMs,
        signal,
      );
      const downstream = await next();
      const ragCtx = res?.context;
      if (!ragCtx || downstream?.kind !== "enter") return downstream;
      return {{
        ...downstream,
        messages: [...downstream.messages, makePluginMessage(ragCtx)],
      }};
    }});
  }}

  // 4. Clean disposal on plugin reload / shutdown
  ctx.effect(() => () => {{
    for (const sid of Array.from(watchers.keys())) stopWatcher(sid);
    for (const dispose of toolDisposers) {{
      try {{
        if (typeof dispose === "function") dispose();
      }} catch {{
        // ignore tool disposal errors
      }}
    }}
  }}, "loom: dispose native Cordis plugin");
}}
'''

    def render_bundle(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, portable: bool = False
    ) -> dict[str, str]:
        import yaml

        patch_rows = self._build_patch_rows(spec)
        patch_yaml = (
            "# Merge into ~/.dsh/profiles/<profile>/cordis.patch.yml\n"
            + yaml.safe_dump(
                [{"insert": patch_rows}],
                sort_keys=False,
                allow_unicode=True,
                default_flow_style=False,
            )
        )
        return {
            "index.mjs": self._render_cordis_plugin_mjs(spec),
            **self._bundle_files(spec, runtime),
            f"skills/{spec.skill_name}/SKILL.md": spec.render_skill_markdown(),
            "cordis.patch.example.yml": patch_yaml,
            "README.md": self._render_readme(spec),
        }

    def install(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, dry_run: bool = False
    ) -> InstallReport:
        dsh_home = self.detect_dsh_home(runtime)
        if dsh_home is None:
            return InstallReport(
                platform=self.platform_id,
                installed=False,
                target="",
                notes=["DeepSeek Harness home (~/.dsh) not found on this machine."],
            )

        plugin_dir = dsh_home / "plugins" / spec.name
        skill_dir = dsh_home / "skills" / spec.skill_name
        bundle = self.render_bundle(spec, runtime, portable=False)

        files = {"index.mjs": bundle["index.mjs"], **self._bundle_files(spec, runtime)}
        written = self.write_bundle(plugin_dir, files, dry_run=dry_run)
        legacy_hooks_dir = plugin_dir / "hooks"
        if not dry_run and legacy_hooks_dir.is_dir():
            shutil.rmtree(legacy_hooks_dir, ignore_errors=True)

        skill_path = skill_dir / "SKILL.md"
        written.append(str(skill_path))
        if not dry_run:
            skill_path.parent.mkdir(parents=True, exist_ok=True)
            skill_path.write_text(bundle[f"skills/{spec.skill_name}/SKILL.md"], encoding="utf-8")

        patch_files = self._profile_patch_files(dsh_home)
        patch_rows = self._build_patch_rows(spec)
        notes: list[str] = []
        cli = self._find_dsh_cli()
        for pf in patch_files:
            written.append(str(pf))
            others = self._other_loom_bundles(pf.parent, spec.name)
            if dry_run and others:
                notes.append(f"{BUNDLE_PACKAGE} replaces {', '.join(others)} in profile {pf.parent.name}.")
                continue
            if not dry_run and (cli or others or self._bundle_selected(pf.parent)):
                # DSH mounts a loose row and every bundle, so the old ones go before the new bundle comes.
                self._merge_cordis_patch(pf, [], backup=True)
                error = self._remove_bundles(cli, dsh_home, pf.parent, others)
                if error is not None:
                    notes.append(
                        f"Profile {pf.parent.name} still loads LOOM from {', '.join(others)}, which could not be "
                        f"removed; remove it and run install again: {error}"
                    )
                    continue
                if others:
                    notes.append(f"Removed older LOOM bundle {', '.join(others)} from profile {pf.parent.name}.")
                if not self._bundle_selected(pf.parent):
                    error = self._install_bundle(str(cli), dsh_home, pf.parent, plugin_dir)
                if error is None:
                    notes.append(f"Installed bundle {BUNDLE_PACKAGE} in profile {pf.parent.name} (Plugins page).")
                    continue
                notes.append(f"Bundle install failed in profile {pf.parent.name}, using a loose row: {error}")
            if not dry_run:
                self._merge_cordis_patch(pf, patch_rows, backup=True)
            notes.append(f"Mounted native Cordis plugin id={spec.name} in {pf.parent.name}/cordis.patch.yml.")

        if not patch_files:
            notes.append("No ~/.dsh/profiles/*/cordis.patch.yml found; native plugin & skill staged only.")
        notes.append("Verify composed profile config with: dsh --profile web --dump-config")

        return InstallReport(
            platform=self.platform_id,
            installed=not dry_run,
            target=str(patch_files[0] if patch_files else plugin_dir),
            files_written=written,
            notes=notes,
        )

    def verify(self, spec: PluginSpec, runtime: RuntimeEnv) -> VerifyReport:
        import yaml

        dsh_home = self.detect_dsh_home(runtime)
        if dsh_home is None:
            return VerifyReport(
                platform=self.platform_id,
                ok=False,
                target="",
                errors=["DeepSeek Harness home (~/.dsh) not found."],
            )

        plugin_mjs = dsh_home / "plugins" / spec.name / "index.mjs"
        skill_path = dsh_home / "skills" / spec.skill_name / "SKILL.md"
        checks: list[str] = []
        errors: list[str] = []

        if plugin_mjs.is_file():
            src = plugin_mjs.read_text(encoding="utf-8")
            if 'export const name = "loom"' in src and "export function apply(" in src:
                node_exe = shutil.which("node")
                if node_exe:
                    chk = subprocess.run([node_exe, "--check", str(plugin_mjs)], capture_output=True, text=True)
                    if chk.returncode == 0:
                        checks.append("OK plugins/loom/index.mjs (node --check + Cordis exports)")
                    else:
                        errors.append(f"node --check failed on index.mjs: {chk.stderr.strip()}")
                else:
                    checks.append("OK plugins/loom/index.mjs (Cordis exports)")
            else:
                errors.append("plugins/loom/index.mjs missing Cordis name/apply exports")
        else:
            errors.append("Missing plugins/loom/index.mjs")

        if skill_path.is_file():
            checks.append(f"OK skills/{spec.skill_name}/SKILL.md")
        else:
            errors.append(f"Missing skills/{spec.skill_name}/SKILL.md")

        patch_files = self._profile_patch_files(dsh_home)
        for pf in patch_files:
            try:
                parsed = yaml.safe_load(pf.read_text(encoding="utf-8")) or []
                by_id = {row.get("id"): row for row in _inserted_rows(parsed)}
                others = self._other_loom_bundles(pf.parent, spec.name)
                if others:
                    errors.append(f"profile {pf.parent.name} loads LOOM from {', '.join(others)}; run install again")
                elif self._bundle_selected(pf.parent):
                    if spec.name in by_id:
                        errors.append(f"{pf} mounts LOOM a second time next to the bundle; run install again")
                    else:
                        checks.append(f"OK profile {pf.parent.name} (bundle {BUNDLE_PACKAGE})")
                elif spec.name in by_id and str(by_id[spec.name].get("name", "")).endswith("plugins/loom/index.mjs"):
                    checks.append(f"OK {pf.parent.name}/cordis.patch.yml (native plugin id={spec.name})")
                else:
                    errors.append(f"{pf} missing native Cordis plugin row id={spec.name}")
            except Exception as exc:
                errors.append(f"Invalid YAML in {pf}: {exc}")

        return VerifyReport(
            platform=self.platform_id,
            ok=not errors,
            target=str(patch_files[0] if patch_files else plugin_mjs),
            checks=checks,
            errors=errors,
        )

    @staticmethod
    def _render_readme(spec: PluginSpec) -> str:
        return (
            f"# {spec.display_name} — Native DeepSeek Harness (`dsh`) Cordis Plugin\n\n"
            "Generated from `loom.plugins.DeepSeekHarnessPluginAdapter`.\n"
            "Runs directly inside the DeepSeek Harness Node.js Cordis runtime with zero external npm dependencies "
            f"and zero Python hook/MCP subprocess overhead, talking straight to `127.0.0.1:{spec.sidecar_port}`:\n\n"
            "- **Native Tools** (`ctx.tools.register`): `loom_query`, `loom_solidify`, `loom_health`, `loom_flywheel`, `loom_relay`\n"
            "- **Turn-Start RAG** (`agent/pre-step`): in-process `/pre_llm_call` injection (<800ms budget)\n"
            "- **True Idle Wakeup** (`agent/created` + `agent.steer`): a blocking `/relay` wake listener (leased, acked only after `agent.steer`) wakes idle agents and steers running ones the moment a peer message lands\n"
            "- **Clean Teardown** (`agent.ctx.effect` + `ctx.effect`): closes ephemeral relay sessions immediately on dispose\n"
            "- **Live Skill**: `~/.dsh/skills/loom-rag/SKILL.md` (auto-watched by `@deepseek-ai/dsh-skill-filesystem`)\n\n"
            "## Quick Install\n\n"
            "```powershell\n"
            "python -m loom.plugins install --platform deepseek-harness\n"
            "python -m loom.plugins verify --platform deepseek-harness\n"
            "dsh --profile web --dump-config\n"
            "```\n"
        )
