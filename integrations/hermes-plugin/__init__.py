"""LOOM + YiCeNet — Hermes native lifecycle hooks (stdlib-only sidecar client).

Generated from loom.plugins.HermesPluginAdapter.
Heavy dependencies (ONNX Runtime, ChromaDB, YiCeNet) live in the single-instance
LOOM sidecar (~/.loom/sidecar/server.py on 127.0.0.1:7790), shared with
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
import sys
import threading
import time
from pathlib import Path
from typing import Any

logging.getLogger("loom-hooks").setLevel(logging.INFO)
logger = logging.getLogger("loom-hooks")

_SIDECAR_DIR = Path.home() / ".loom" / "sidecar"
_DEFAULT_PORT = 7790
_BUDGET_S = 0.8
_YICENET_BUFFER = str(Path.home() / "YiCeNet" / "data" / "flywheel_buffer.jsonl")

_session_usage: dict[str, dict[str, float]] = {}
_pre_tool_state: dict[str, dict[str, Any]] = {}


# ── Shared Hook Client Delegate (~/.loom/sidecar/hook_client.py) ─────────────


def _hc():
    """Lazy-load shared stdlib sidecar client (never runs during register())."""
    if str(_SIDECAR_DIR) not in sys.path:
        sys.path.insert(0, str(_SIDECAR_DIR))
    import hook_client
    return hook_client


def _ensure_sidecar_bg() -> None:
    try:
        _hc().ensure_sidecar_bg()
    except Exception as e:
        logger.debug("loom sidecar ensure skipped: %s", e)


def _sidecar_relay(payload: dict[str, Any], timeout: float = 0.4) -> dict[str, Any] | None:
    """Best-effort ephemeral relay request against local sidecar (/relay). Never raises."""
    try:
        return _hc().relay(payload, timeout=timeout)
    except Exception:
        return None


def _sidecar_solidify(insight: str, domain: str = "toolkit", source: str = "loom_hooks_tool") -> bool:
    """Persist a verified insight via the single-instance sidecar HTTP /solidify endpoint."""
    try:
        return bool(_hc().solidify(insight, domain=domain, source=source))
    except Exception as e:
        logger.warning("loom sidecar solidify failed: %s: %s", type(e).__name__, e)
        return False


# ── Native tools ─────────────────────────────────────────────────────────────

_bridge_mod: Any = None


def _bridge():
    """Shared tool schemas and dispatcher (~/.loom/sidecar/mcp_server.py), used in-process.

    Importing it is side-effect free: no MCP server, subprocess or network is started.
    """
    global _bridge_mod
    if _bridge_mod is None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("loom_sidecar_tools", _SIDECAR_DIR / "mcp_server.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _bridge_mod = mod
    return _bridge_mod


def _make_tool_handler(name: str):
    def handler(args: dict[str, Any] | None = None, session_id: str = "", **_: Any) -> str:
        payload = dict(args or {})
        if name == "loom_solidify":
            payload.setdefault("source", "hermes")
        elif name == "loom_relay":
            payload.setdefault("host", "hermes")
            if session_id:
                payload.setdefault("session_id", session_id)
        text, is_error = _bridge()._call_tool(name, payload)
        return json.dumps({"error": text}, ensure_ascii=False) if is_error else text

    return handler


def _register_tools(ctx) -> int:
    try:
        tools = _bridge().TOOLS
    except Exception as e:
        logger.warning("loom-hooks: LOOM tools unavailable (%s: %s)", type(e).__name__, e)
        return 0
    for tool in tools:
        parameters = json.loads(json.dumps(tool["inputSchema"]))
        source = parameters.get("properties", {}).get("source")
        if source:
            source.update(description="Origin tag (default: hermes).", default="hermes")
        ctx.register_tool(
            name=tool["name"],
            toolset="loom",
            schema={"name": tool["name"], "description": tool["description"], "parameters": parameters},
            handler=_make_tool_handler(tool["name"]),
            description=tool["description"],
        )
    return len(tools)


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
        {"total_tokens": 0, "api_calls": 0, "total_input": 0, "total_output": 0},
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
    usage = _session_usage.pop(session_id, {})
    token_cost = usage.get("total_tokens", 0) or int(response_chars * 0.25)
    token_efficiency = usage.get("efficiency", 0)
    if not token_efficiency:
        total = input_chars + response_chars + 1
        token_efficiency = response_chars / total if total > 0 else 0.5
    satisfaction = min(1.0, (0.6 if success else 0.2) + token_efficiency * 0.3)
    sample = {
        "user_text": f"[loom-hooks] sid={session_id[:12]}",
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
    }
    try:
        os.makedirs(os.path.dirname(_YICENET_BUFFER), exist_ok=True)
        with open(_YICENET_BUFFER, "a", encoding="utf-8") as f:
            f.write(json.dumps(sample) + "\n")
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
                {"action": "register", "session_id": sid, "host": "hermes", "workspace": ws},
                timeout=0.5,
            ),
            daemon=True,
            name="loom-relay-reg",
        ).start()


def pre_llm_call(**kw: Any) -> dict[str, str] | None:
    """Inject LOOM + YiCeNet + ephemeral relay context via sidecar (/pre_llm_call, 0.8s budget)."""
    msg = kw.get("user_message", "")
    if not isinstance(msg, str) or not msg.strip():
        return None
    t0 = time.perf_counter()
    try:
        hc = _hc()
        if not hc.sidecar_listening():
            logger.info("loom sidecar not listening -> no injection, warming in background")
            _ensure_sidecar_bg()
            return None
        data = hc.pre_llm_call(
            msg,
            session_id=str(kw.get("session_id", "") or ""),
            host="hermes",
            workspace=str(kw.get("workspace", "") or kw.get("platform", "") or ""),
            user_turns=_user_turns(kw.get("conversation_history", [])),
            timeout=_BUDGET_S,
        )
    except Exception as e:
        logger.warning(
            "loom sidecar unavailable (%s: %s) after %.0f ms -> no injection",
            type(e).__name__,
            e,
            (time.perf_counter() - t0) * 1000,
        )
        _ensure_sidecar_bg()
        return None
    if not data:
        return None
    ctx = data.get("context")
    logger.info(
        "loom sidecar ok %.0f ms server=%s skipped=%s ctx=%d ch",
        (time.perf_counter() - t0) * 1000,
        (data.get("ms") or {}).get("total"),
        data.get("skipped"),
        len(ctx or ""),
    )
    return {"context": ctx} if ctx else None


def pre_tool_call(**kw: Any) -> None:
    """Observe target path prior to tool write (never blocks execution)."""
    tool_name = kw.get("tool_name", "")
    args = kw.get("args", {})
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
                    path = parts[1].strip().split()[0].strip("'\"")
                    break
    else:
        return
    if not path or not _is_tool_path(path):
        return
    _pre_tool_state[tool_call_id] = {
        "path": path,
        "existed_before": os.path.exists(os.path.expanduser(path)),
    }


def post_tool_call(**kw: Any) -> None:
    """Solidify newly created Hermes tools via HTTP /solidify when all 6 conditions hold."""
    tool_name = kw.get("tool_name", "")
    args = kw.get("args", {})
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
        f"New Hermes tool: {os.path.basename(path)}\n"
        f"Path: {path}\n"
        f"Created via: {tool_name} ({duration_ms}ms)\n"
        f"Content preview: {content[:200]}"
    )
    if _sidecar_solidify(insight=insight, domain="toolkit", source="loom_hooks_tool"):
        logger.info("loom-hooks: solidified new tool %s via sidecar", path)


def transform_tool_result(tool_name: str = "", args: Any = None, result: Any = None, **kw: Any) -> str | None:
    """Append unread ephemeral peer relay messages mid-turn right onto string tool results."""
    if not isinstance(result, str):
        return None
    sid = str(kw.get("session_id", "") or "")
    if not sid:
        return None
    try:
        ws = str(kw.get("workspace", "") or kw.get("platform", "") or "")
        ctx, _ = _hc().poll_relay_context(sid, host="hermes", workspace=ws, timeout=0.25)
        if ctx:
            return result + "\n\n" + ctx
    except Exception:
        pass
    return None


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


def post_compaction(**kw: Any) -> None:
    """Refresh ephemeral relay heartbeat after context compaction."""
    sid = str(kw.get("session_id", "") or "")
    if not sid:
        return
    try:
        ws = str(kw.get("workspace", "") or kw.get("platform", "") or "")
        _hc().register_relay_bg(sid, host="hermes", workspace=ws)
    except Exception:
        pass


def on_session_end(**kw: Any) -> None:
    sid = str(kw.get("session_id", "") or "")
    logger.debug("loom-hooks: session_end sid=%s", sid or "?")
    if sid:
        _sidecar_relay({"action": "close", "session_id": sid}, timeout=0.35)


def on_session_finalize(**kw: Any) -> None:
    """Deterministic session teardown / reset cleanup for ephemeral relay."""
    on_session_end(**kw)


def register(ctx) -> None:
    """Register 10 lifecycle hooks and the LOOM tools; no network or process is started."""
    ctx.register_hook("on_session_start", on_session_start)
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_hook("post_tool_call", post_tool_call)
    ctx.register_hook("transform_tool_result", transform_tool_result)
    ctx.register_hook("post_llm_call", post_llm_call)
    ctx.register_hook("post_api_request", post_api_request)
    ctx.register_hook("post_compaction", post_compaction)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("on_session_finalize", on_session_finalize)
    n_tools = _register_tools(ctx)
    logger.info("loom-hooks: registered 10 lifecycle hooks and %d tools (sidecar mode)", n_tools)
