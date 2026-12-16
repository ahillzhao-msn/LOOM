"""Hermes Agent host plugin adapter (7 native lifecycle hooks over sidecar HTTP)."""
from __future__ import annotations

import os
import py_compile
import shutil
from pathlib import Path

from loom.plugins.base import (
    HostPluginAdapter,
    InstallReport,
    McpStdioMixin,
    PluginSpec,
    RuntimeEnv,
    VerifyReport,
)


class HermesPluginAdapter(McpStdioMixin, HostPluginAdapter):
    """Packages LOOM for Hermes Agent & Hermes Desktop (7 lifecycle hooks + MCP server).

    Provides both:
      1. Passive auto-injection & new-tool solidification via stdlib hooks (plugins/loom-hooks),
      2. Active MCP tools (loom_query / loom_solidify / loom_health) via config.yaml mcp_servers.loom,
         sharing the exact same ~/.loom/sidecar/mcp_server.py and 127.0.0.1:7790 sidecar.
    """

    platform_id = "hermes"
    display_name = "Hermes Agent / Desktop"
    capabilities = frozenset({"hooks", "sidecar-http", "auto-inject", "mcp"})

    def detect_hermes_home(self, runtime: RuntimeEnv) -> Path | None:
        local_app = Path(os.environ.get("LOCALAPPDATA", runtime.home / "AppData" / "Local"))
        win_home = local_app / "hermes"
        if (win_home / "plugins").is_dir() or (win_home / "config.yaml").is_file():
            return win_home
        hermes_home = Path(os.environ.get("HERMES_HOME", runtime.home / ".hermes"))
        if (hermes_home / "plugins").is_dir() or (hermes_home / "config.yaml").is_file():
            return hermes_home
        return None

    def detect_target(self, runtime: RuntimeEnv) -> Path | None:
        home = self.detect_hermes_home(runtime)
        return (home / "plugins" / "loom-hooks") if home is not None else None

    def render_bundle(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, portable: bool = False
    ) -> dict[str, str]:
        files: dict[str, str] = {
            "plugin.yaml": self._render_plugin_yaml(spec),
            "__init__.py": self._render_init_py(spec),
        }
        if portable:
            import yaml

            entry = self.build_mcp_entry(runtime, portable=True)
            files["mcp_servers.example.yaml"] = yaml.safe_dump(
                {"mcp_servers": {spec.mcp_server_name: entry}},
                sort_keys=False,
                allow_unicode=True,
                default_flow_style=False,
            )
            files["README.md"] = self._render_readme(spec)
        return files

    def install(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, dry_run: bool = False
    ) -> InstallReport:
        hermes_home = self.detect_hermes_home(runtime)
        if hermes_home is None:
            return InstallReport(
                platform=self.platform_id,
                installed=False,
                target="",
                notes=["Hermes home directory not found on this machine."],
            )
        target = hermes_home / "plugins" / "loom-hooks"
        notes: list[str] = []
        existing_init = target / "__init__.py"
        if not dry_run and existing_init.is_file():
            bak = target / "__init__.py.bak-pre-unified"
            if not bak.exists():
                shutil.copy2(existing_init, bak)
                notes.append(f"Backed up previous __init__.py to {bak.name}.")
        files = self.render_bundle(spec, runtime, portable=False)
        written = self.write_bundle(target, files, dry_run=dry_run)

        cfg_yaml = hermes_home / "config.yaml"
        if cfg_yaml.is_file():
            entry = self.build_mcp_entry(runtime, portable=False)
            if not dry_run:
                self.merge_mcp_into_yaml_file(
                    cfg_yaml, spec.mcp_server_name, entry, section_key="mcp_servers", backup=True
                )
            written.append(str(cfg_yaml))
            notes.append(
                f"Registered mcp_servers.{spec.mcp_server_name} in {cfg_yaml.name} "
                "(preserved sibling config; .bak-pre-loom backup kept)."
            )
        notes.append(
            "Updated loom-hooks with zero-side-effect register() and HTTP /solidify "
            "via the shared LOOM sidecar. Restart Hermes Desktop to load changes."
        )
        return InstallReport(
            platform=self.platform_id,
            installed=not dry_run,
            target=str(target),
            files_written=written,
            notes=notes,
        )

    def verify(self, spec: PluginSpec, runtime: RuntimeEnv) -> VerifyReport:
        hermes_home = self.detect_hermes_home(runtime)
        target = (hermes_home / "plugins" / "loom-hooks") if hermes_home else None
        if target is None or not target.is_dir():
            return VerifyReport(
                platform=self.platform_id,
                ok=False,
                target=str(target or ""),
                errors=["Hermes loom-hooks plugin directory not found."],
            )
        checks: list[str] = []
        errors: list[str] = []
        manifest = target / "plugin.yaml"
        init_py = target / "__init__.py"

        if manifest.is_file():
            text = manifest.read_text(encoding="utf-8")
            if "name: loom-hooks" in text and "pre_llm_call" in text:
                checks.append("OK plugin.yaml")
            else:
                errors.append("plugin.yaml missing required loom-hooks metadata")
        else:
            errors.append("Missing plugin.yaml")

        if init_py.is_file():
            try:
                py_compile.compile(str(init_py), doraise=True)
                src = init_py.read_text(encoding="utf-8")
                if "def register(" in src and "/pre_llm_call" in src and "/solidify" in src:
                    checks.append("OK __init__.py (py_compile + /pre_llm_call + /solidify)")
                else:
                    errors.append("__init__.py missing expected register() or sidecar HTTP routes")
            except Exception as exc:
                errors.append(f"Invalid Python in __init__.py: {exc}")
        else:
            errors.append("Missing __init__.py")

        cfg_yaml = hermes_home / "config.yaml" if hermes_home else None
        if cfg_yaml and cfg_yaml.is_file():
            try:
                import yaml

                data = yaml.safe_load(cfg_yaml.read_text(encoding="utf-8")) or {}
                srv = (data.get("mcp_servers") or {}).get(spec.mcp_server_name)
                if isinstance(srv, dict) and srv.get("command"):
                    checks.append(f"OK config.yaml mcp_servers.{spec.mcp_server_name}")
                else:
                    errors.append(f"mcp_servers.{spec.mcp_server_name} not configured in config.yaml")
            except Exception as exc:
                errors.append(f"Invalid YAML in config.yaml: {exc}")

        return VerifyReport(
            platform=self.platform_id,
            ok=not errors,
            target=str(target),
            checks=checks,
            errors=errors,
        )

    @staticmethod
    def _render_plugin_yaml(spec: PluginSpec) -> str:
        return (
            "name: loom-hooks\n"
            f"version: {spec.version}\n"
            "description: >\n"
            "  LOOM knowledge flywheel as native Hermes lifecycle hooks backed by the\n"
            f"  single-instance LOOM sidecar (127.0.0.1:{spec.sidecar_port}):\n"
            "    on_session_start -> non-blocking sidecar warm-up\n"
            "    pre_llm_call     -> HTTP /pre_llm_call context injection (0.8s budget)\n"
            "    pre_tool_call    -> observe tool path before write\n"
            "    post_tool_call   -> 6-condition new-tool filter -> HTTP /solidify\n"
            "    post_llm_call    -> lightweight YiCeNet flywheel reward signal\n"
            "    post_api_request -> accumulate per-session token usage\n"
            f"author: {spec.author}\n"
            "hooks:\n"
            "  - on_session_start\n"
            "  - pre_llm_call\n"
            "  - pre_tool_call\n"
            "  - post_tool_call\n"
            "  - post_llm_call\n"
            "  - post_api_request\n"
            "  - on_session_end\n"
        )

    @staticmethod
    def _render_init_py(spec: PluginSpec) -> str:
        port = spec.sidecar_port
        return f'''"""LOOM + YiCeNet — Hermes native lifecycle hooks (stdlib-only sidecar client).

Generated from loom.plugins.HermesPluginAdapter.
Heavy dependencies (ONNX Runtime, ChromaDB, YiCeNet) live in the single-instance
LOOM sidecar (~/.loom/sidecar/server.py on 127.0.0.1:{port}), shared with
Antigravity, Claude Code, and Claude Desktop.

Design invariants:
  - Pure stdlib only (safe inside Hermes managed Python runtime).
  - register() is strictly side-effect free (no network or process spawn).
  - pre_llm_call enforces a hard 0.8s budget and degrades cleanly to None.
  - post_tool_call solidifies newly created tools over HTTP POST /solidify.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

logging.getLogger("loom-hooks").setLevel(logging.INFO)
logger = logging.getLogger("loom-hooks")

_SIDECAR_DIR = Path.home() / ".loom" / "sidecar"
_DEFAULT_PORT = {port}
_BUDGET_S = 0.8
_SOLIDIFY_TIMEOUT_S = 1.5
_YICENET_BUFFER = str(Path.home() / "YiCeNet" / "data" / "flywheel_buffer.jsonl")

_session_usage: dict[str, dict[str, float]] = {{}}
_pre_tool_state: dict[str, dict[str, Any]] = {{}}
_spawn_lock = threading.Lock()
_last_spawn = 0.0


# ── Sidecar Client (stdlib only) ─────────────────────────────────────────────


def _sidecar_cfg() -> dict[str, Any]:
    try:
        return json.loads((_SIDECAR_DIR / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return {{}}


def _sidecar_port() -> int:
    return int(_sidecar_cfg().get("port", _DEFAULT_PORT))


def _sidecar_url(path: str) -> str:
    return f"http://127.0.0.1:{{_sidecar_port()}}{{path}}"


def _sidecar_healthy(timeout: float = 0.25) -> bool:
    try:
        with urllib.request.urlopen(_sidecar_url("/health"), timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _spawn_sidecar() -> None:
    """Start the sidecar detached and windowless. Never blocks, never raises."""
    global _last_spawn
    with _spawn_lock:
        if time.monotonic() - _last_spawn < 60:
            return
        _last_spawn = time.monotonic()
    try:
        cfg = _sidecar_cfg()
        py = cfg.get("python")
        server = _SIDECAR_DIR / "server.py"
        if not py or not os.path.exists(py) or not server.exists():
            logger.warning("loom sidecar not startable (python=%s server=%s)", py, server.exists())
            return
        env = {{
            k: v
            for k, v in os.environ.items()
            if k.upper()
            not in (
                "PYTHONPATH",
                "PYTHONHOME",
                "VIRTUAL_ENV",
                "PYTHONSTARTUP",
                "__PYVENV_LAUNCHER__",
                "UV_PYTHON",
                "PYTHONSAFEPATH",
                "PYTHONUSERBASE",
            )
        }}
        env["PYTHONNOUSERSITE"] = "1"
        exe, kw = py, {{}}
        if os.name == "nt":
            flags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
            try:
                cfgf = Path(py).parent.parent / "pyvenv.cfg"
                home = next(
                    (
                        ln.split("=", 1)[1].strip()
                        for ln in cfgf.read_text(encoding="utf-8").splitlines()
                        if ln.lower().startswith("home")
                    ),
                    "",
                )
                basew = Path(home) / "pythonw.exe"
                if basew.exists():
                    exe = str(basew)
                    env["__PYVENV_LAUNCHER__"] = py
            except Exception:
                pass
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            kw = {{"creationflags": flags, "startupinfo": si}}
        subprocess.Popen(
            [exe, str(server)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            env=env,
            **kw,
        )
        logger.info("loom sidecar spawned")
    except Exception as e:
        logger.warning("loom sidecar spawn failed: %s", e)


def _ensure_sidecar_bg() -> None:
    def run() -> None:
        if not _sidecar_healthy(0.5):
            _spawn_sidecar()

    threading.Thread(target=run, daemon=True, name="loom-sidecar-ensure").start()


def _sidecar_relay(payload: dict[str, Any], timeout: float = 0.4) -> dict[str, Any] | None:
    """Best-effort ephemeral relay request against local sidecar. Never raises."""
    try:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            _sidecar_url("/relay"),
            data=body,
            method="POST",
            headers={{"Content-Type": "application/json; charset=utf-8"}},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _sidecar_solidify(insight: str, domain: str = "toolkit", source: str = "loom_hooks_tool") -> bool:
    """Persist a verified insight via the single-instance sidecar HTTP /solidify endpoint."""
    try:
        socket.create_connection(("127.0.0.1", _sidecar_port()), timeout=0.15).close()
    except OSError:
        _ensure_sidecar_bg()
        return False
    body = json.dumps(
        {{"insight": insight, "domain": domain, "source": source}},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        _sidecar_url("/solidify"),
        data=body,
        method="POST",
        headers={{"Content-Type": "application/json; charset=utf-8"}},
    )
    try:
        with urllib.request.urlopen(req, timeout=_SOLIDIFY_TIMEOUT_S) as r:
            res = json.loads(r.read().decode("utf-8"))
        return res.get("status") == "ok"
    except Exception as e:
        logger.warning("loom sidecar solidify failed: %s: %s", type(e).__name__, e)
        return False


# ── Helpers ──────────────────────────────────────────────────────────────────


def _user_turns(history: list) -> list[str]:
    out = []
    for msg in history or []:
        if isinstance(msg, dict) and msg.get("role") == "user":
            c = msg.get("content", "")
            if isinstance(c, list):
                c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
            out.append(str(c)[:500])
    return out[-200:]


def _record_api_usage(session_id: str, usage_data: dict | None) -> None:
    if not session_id or not usage_data:
        return
    acc = _session_usage.setdefault(
        session_id,
        {{"total_tokens": 0, "api_calls": 0, "total_input": 0, "total_output": 0}},
    )
    acc["total_tokens"] += usage_data.get("total_tokens", 0) or 0
    acc["api_calls"] += 1
    in_tok = usage_data.get("input_tokens", 0) or usage_data.get("prompt_tokens", 0) or 0
    out_tok = usage_data.get("output_tokens", 0) or usage_data.get("completion_tokens", 0) or 0
    acc["total_input"] += in_tok
    acc["total_output"] += out_tok
    total = acc["total_input"] + acc["total_output"]
    acc["efficiency"] = acc["total_output"] / total if total > 0 else 0.5


def _yicenet_feedback(
    session_id: str,
    response_chars: int,
    input_chars: int,
    n_turns: int,
    model: str,
    platform: str,
    success: bool = True,
) -> None:
    if not _YICENET_BUFFER:
        return
    usage = _session_usage.pop(session_id, {{}})
    token_cost = usage.get("total_tokens", 0) or int(response_chars * 0.25)
    token_efficiency = usage.get("efficiency", 0)
    if not token_efficiency:
        total = input_chars + response_chars + 1
        token_efficiency = response_chars / total if total > 0 else 0.5
    satisfaction = min(1.0, (0.6 if success else 0.2) + token_efficiency * 0.3)
    sample = {{
        "user_text": f"[loom-hooks] sid={{session_id[:12]}}",
        "producer": "loom-hooks",
        "conversation_id": session_id,
        "hexagram_evolution": [],
        "timestamp": time.time(),
        "token_cost": int(token_cost),
        "token_efficiency": round(token_efficiency, 4),
        "continued": False,
        "corrected": False,
        "completed": n_turns > 0,
        "praised": False,
        "abandoned": False,
        "satisfaction": round(satisfaction, 4),
    }}
    try:
        os.makedirs(os.path.dirname(_YICENET_BUFFER), exist_ok=True)
        with open(_YICENET_BUFFER, "a", encoding="utf-8") as f:
            f.write(json.dumps(sample) + "\\n")
    except Exception as e:
        logger.debug("yicenet_feedback write failed: %s", e)


def _is_tool_path(path: str) -> bool:
    resolved = os.path.abspath(os.path.expanduser(path))
    tools_dir = os.path.abspath(
        os.path.join(
            os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")),
            "hermes-agent",
            "tools",
        )
    )
    return resolved.startswith(tools_dir)


def _has_registry_register(content: str) -> bool:
    return "registry.register(" in content


def _is_draft_content(content: str) -> bool:
    return any(m in content for m in ("Draft", "WIP", "TODO", "FIXME", "HACK", "TEMP"))


# ── Lifecycle Hooks ──────────────────────────────────────────────────────────


def on_session_start(**kw: Any) -> None:
    """Warm the sidecar asynchronously and register ephemeral relay session."""
    sid = str(kw.get("session_id", "") or "")
    ws = str(kw.get("workspace", "") or kw.get("platform", "") or "")
    logger.debug("loom-hooks: session_start sid=%s", sid or "?")
    _ensure_sidecar_bg()
    if sid:
        threading.Thread(
            target=lambda: _sidecar_relay(
                {{"action": "register", "session_id": sid, "host": "hermes", "workspace": ws}},
                timeout=0.5,
            ),
            daemon=True,
            name="loom-relay-reg",
        ).start()


def pre_llm_call(**kw: Any) -> dict[str, str] | None:
    """Inject LOOM context + YiCeNet prescription via sidecar with a 0.8s hard budget."""
    msg = kw.get("user_message", "")
    if not isinstance(msg, str) or not msg.strip():
        return None
    t0 = time.perf_counter()
    try:
        socket.create_connection(("127.0.0.1", _sidecar_port()), timeout=0.15).close()
    except OSError:
        logger.info("loom sidecar not listening -> no injection, warming in background")
        _ensure_sidecar_bg()
        return None
    body = json.dumps(
        {{
            "user_message": msg,
            "session_id": kw.get("session_id", ""),
            "host": "hermes",
            "workspace": str(kw.get("workspace", "") or kw.get("platform", "") or ""),
            "user_turns": _user_turns(kw.get("conversation_history", [])),
        }},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        _sidecar_url("/pre_llm_call"),
        data=body,
        method="POST",
        headers={{"Content-Type": "application/json; charset=utf-8"}},
    )
    try:
        with urllib.request.urlopen(req, timeout=_BUDGET_S) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        logger.warning(
            "loom sidecar unavailable (%s: %s) after %.0f ms -> no injection",
            type(e).__name__,
            e,
            (time.perf_counter() - t0) * 1000,
        )
        _ensure_sidecar_bg()
        return None
    ctx = data.get("context")
    logger.info(
        "loom sidecar ok %.0f ms server=%s skipped=%s ctx=%d ch",
        (time.perf_counter() - t0) * 1000,
        (data.get("ms") or {{}}).get("total"),
        data.get("skipped"),
        len(ctx or ""),
    )
    return {{"context": ctx}} if ctx else None


def pre_tool_call(**kw: Any) -> None:
    """Observe target path prior to tool write (never blocks execution)."""
    tool_name = kw.get("tool_name", "")
    args = kw.get("args", {{}})
    tool_call_id = kw.get("tool_call_id", "")
    if not tool_call_id:
        return
    path = ""
    if tool_name in ("write_file", "patch"):
        path = args.get("path", "")
    elif tool_name == "terminal":
        cmd = args.get("command", "")
        for marker in (">>", ">"):
            if marker in cmd:
                parts = cmd.split(marker, 1)
                if len(parts) > 1 and parts[1].strip():
                    path = parts[1].strip().split()[0].strip("'\\"")
                    break
    else:
        return
    if not path or not _is_tool_path(path):
        return
    _pre_tool_state[tool_call_id] = {{
        "path": path,
        "existed_before": os.path.exists(os.path.expanduser(path)),
    }}


def post_tool_call(**kw: Any) -> None:
    """Solidify newly created Hermes tools via HTTP /solidify when all 6 conditions hold."""
    tool_name = kw.get("tool_name", "")
    args = kw.get("args", {{}})
    result = kw.get("result", "")
    tool_call_id = kw.get("tool_call_id", "")
    duration_ms = kw.get("duration_ms", 0)
    if tool_name not in ("write_file", "patch", "terminal"):
        return
    state = _pre_tool_state.pop(tool_call_id, None)
    if not state or state["existed_before"]:
        return
    path = state["path"]
    if isinstance(result, str):
        try:
            res = json.loads(result)
            if isinstance(res, dict) and "error" in res:
                return
        except (json.JSONDecodeError, TypeError):
            pass
    if tool_name == "write_file":
        content = args.get("content", "")
    elif tool_name == "patch":
        content = args.get("new_string", "")
    else:
        content = "registry.register()"
        if _is_draft_content(args.get("command", "")):
            return
    if not _has_registry_register(content) or _is_draft_content(content):
        return
    insight = (
        f"New Hermes tool: {{os.path.basename(path)}}\\n"
        f"Path: {{path}}\\n"
        f"Created via: {{tool_name}} ({{duration_ms}}ms)\\n"
        f"Content preview: {{content[:200]}}"
    )
    if _sidecar_solidify(insight=insight, domain="toolkit", source="loom_hooks_tool"):
        logger.info("loom-hooks: solidified new tool %s via sidecar", path)


def post_llm_call(**kw: Any) -> None:
    """Record lightweight YiCeNet flywheel reward signal after each response."""
    assistant_response = kw.get("assistant_response", "")
    if not assistant_response or not assistant_response.strip():
        return
    history = kw.get("conversation_history", [])
    n_turns = sum(1 for m in history if isinstance(m, dict) and m.get("role") == "assistant")
    _yicenet_feedback(
        session_id=kw.get("session_id", ""),
        response_chars=len(assistant_response),
        input_chars=len(kw.get("user_message", "") or ""),
        n_turns=n_turns,
        model=kw.get("model", "unknown"),
        platform=kw.get("platform", ""),
    )


def post_api_request(**kw: Any) -> None:
    """Accumulate per-session API token usage."""
    usage = kw.get("usage")
    if usage and isinstance(usage, dict):
        _record_api_usage(kw.get("session_id", ""), usage)


def on_session_end(**kw: Any) -> None:
    sid = str(kw.get("session_id", "") or "")
    logger.debug("loom-hooks: session_end sid=%s", sid or "?")
    if sid:
        _sidecar_relay({{"action": "close", "session_id": sid}}, timeout=0.35)


def register(ctx) -> None:
    """Register all 7 lifecycle hooks with zero side effects (safe for plugins list/doctor)."""
    ctx.register_hook("on_session_start", on_session_start)
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_hook("post_tool_call", post_tool_call)
    ctx.register_hook("post_llm_call", post_llm_call)
    ctx.register_hook("post_api_request", post_api_request)
    ctx.register_hook("on_session_end", on_session_end)
    logger.info("loom-hooks: registered 7 lifecycle hooks (sidecar mode)")
'''

    @staticmethod
    def _render_readme(spec: PluginSpec) -> str:
        return (
            f"# {spec.display_name} — Hermes Agent Plugin (`loom-hooks`)\n\n"
            "Generated from `loom.plugins.HermesPluginAdapter`.\n"
            f"Connects Hermes Agent's 7 native lifecycle hooks to the shared LOOM sidecar "
            f"(`127.0.0.1:{spec.sidecar_port}`) with zero third-party dependencies in Hermes's runtime.\n\n"
            "## Quick Install\n\n"
            "```powershell\n"
            "python -m loom.plugins install --platform hermes\n"
            "python -m loom.plugins verify --platform hermes\n"
            "```\n"
        )
