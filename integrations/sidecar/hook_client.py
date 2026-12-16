"""Shared Python stdlib hook client for LOOM hook-capable hosts (Hermes, Claude Code).

Runs directly under any host Python 3.9+ interpreter with zero third-party
dependencies. All heavy RAG, YiCeNet, and in-memory relay state stays inside the
single-instance LOOM sidecar on 127.0.0.1:7790.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

_SIDECAR_DIR = Path.home() / ".loom" / "sidecar"
_DEFAULT_PORT = 7790
_PRE_LLM_TIMEOUT_S = 0.8
_SOLIDIFY_TIMEOUT_S = 1.5
_RELAY_TIMEOUT_S = 0.35
_FAST_PING_S = 0.05
_SPAWN_COOLDOWN_S = 60.0

_spawn_lock = threading.Lock()
_last_spawn = 0.0


def sidecar_cfg() -> dict[str, Any]:
    try:
        return json.loads((_SIDECAR_DIR / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def sidecar_port() -> int:
    return int(sidecar_cfg().get("port", _DEFAULT_PORT))


def sidecar_url(path: str) -> str:
    return f"http://127.0.0.1:{sidecar_port()}{path}"


def sidecar_healthy(timeout: float = 0.25) -> bool:
    try:
        with urllib.request.urlopen(sidecar_url("/health"), timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def sidecar_listening(timeout: float = 0.15) -> bool:
    try:
        socket.create_connection(("127.0.0.1", sidecar_port()), timeout=timeout).close()
        return True
    except OSError:
        return False


def spawn_sidecar() -> bool:
    """Start the shared sidecar detached and windowless. Never blocks, never raises."""
    global _last_spawn
    with _spawn_lock:
        if time.monotonic() - _last_spawn < _SPAWN_COOLDOWN_S:
            return False
        _last_spawn = time.monotonic()
    try:
        cfg = sidecar_cfg()
        py = cfg.get("python")
        server = _SIDECAR_DIR / "server.py"
        if not py or not os.path.exists(py) or not server.exists():
            return False
        env = {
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
        }
        env["PYTHONNOUSERSITE"] = "1"
        exe, kw = py, {}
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
            kw = {"creationflags": flags, "startupinfo": si}
        subprocess.Popen(
            [exe, str(server)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            env=env,
            **kw,
        )
        return True
    except Exception:
        return False


def ensure_sidecar_bg() -> None:
    def _run() -> None:
        if not sidecar_healthy(0.5):
            spawn_sidecar()

    threading.Thread(target=_run, daemon=True, name="loom-sidecar-ensure").start()


def _post_json(path: str, payload: dict[str, Any], timeout: float, *, ping_timeout: float = 0.15) -> dict[str, Any] | None:
    if not sidecar_listening(timeout=ping_timeout):
        return None
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        sidecar_url(path),
        data=body,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def relay(
    payload: dict[str, Any],
    timeout: float = _RELAY_TIMEOUT_S,
    *,
    ping_timeout: float = _FAST_PING_S,
) -> dict[str, Any] | None:
    """Best-effort ephemeral relay call; never raises and leaves zero disk history."""
    return _post_json("/relay", payload, timeout, ping_timeout=ping_timeout)


def poll_relay_context(
    session_id: str,
    *,
    host: str = "",
    workspace: str = "",
    timeout: float = _RELAY_TIMEOUT_S,
) -> tuple[str, list[dict[str, Any]]]:
    """Drain unread peer messages once and format for prompt/tool injection."""
    sid = (session_id or "").strip()
    if not sid:
        return "", []
    res = relay(
        {
            "action": "poll",
            "session_id": sid,
            "host": host,
            "workspace": workspace,
            "wait_s": 0.0,
        },
        timeout=timeout,
        ping_timeout=_FAST_PING_S,
    )
    msgs = (res or {}).get("messages") or []
    return _format_poll_messages(msgs), msgs


def register_relay_bg(
    session_id: str,
    *,
    host: str,
    workspace: str = "",
    role: str = "",
) -> None:
    if not session_id:
        return

    def _run() -> None:
        relay(
            {
                "action": "register",
                "session_id": session_id,
                "host": host,
                "workspace": workspace,
                "role": role,
            },
            timeout=0.5,
        )

    threading.Thread(target=_run, daemon=True, name="loom-relay-reg").start()


def pre_llm_call(
    user_message: str,
    *,
    session_id: str = "",
    host: str = "",
    workspace: str = "",
    user_turns: list[str] | None = None,
    timeout: float = _PRE_LLM_TIMEOUT_S,
) -> dict[str, Any] | None:
    """Fetch RAG + YiCeNet + unread ephemeral relay messages within strict latency budget."""
    msg = (user_message or "").strip()
    if not msg:
        return None
    payload: dict[str, Any] = {
        "user_message": msg,
        "session_id": session_id,
        "host": host,
        "workspace": workspace,
    }
    if user_turns is not None:
        payload["user_turns"] = user_turns
    return _post_json("/pre_llm_call", payload, timeout)


def solidify(
    insight: str,
    *,
    domain: str = "toolkit",
    source: str = "loom_hooks_tool",
    timeout: float = _SOLIDIFY_TIMEOUT_S,
) -> bool:
    """Persist a verified insight through /solidify; spawns sidecar if offline."""
    res = _post_json(
        "/solidify",
        {"insight": insight, "domain": domain, "source": source},
        timeout,
    )
    if res is None:
        ensure_sidecar_bg()
        return False
    return res.get("status") == "ok"


def _format_poll_messages(msgs: list[dict[str, Any]]) -> str:
    if not msgs:
        return ""
    lines = ["▎Ephemeral Peer Relay (in-memory only, session-scoped):"]
    for m in msgs:
        ts_str = time.strftime("%H:%M:%S", time.localtime(float(m.get("ts", time.time()))))
        sender = f"{m.get('from_host', 'peer')}:{m.get('from_session', '?')}"
        ws = f" ({m['from_workspace']})" if m.get("from_workspace") else ""
        topic = f" [{m['topic']}]" if m.get("topic") else ""
        lines.append(f"- [{ts_str}] from {sender}{ws}{topic}: {m.get('message', '')}")
    return "\n".join(lines)


def handle_claude_code_event(
    event: str,
    data: dict[str, Any],
    *,
    host: str = "claude-code",
) -> dict[str, Any] | None:
    """Process one Claude-Code-dialect hook event (used by Claude Code & DeepSeek Harness).

    Supported events: SessionStart, UserPromptSubmit, PostToolUse, Stop,
    PreCompact, SessionEnd.
    """
    sid = str(data.get("session_id") or "").strip()
    cwd = str(data.get("cwd") or "").strip()
    ws = os.path.basename(os.path.normpath(cwd)) if cwd else ""
    ev = (event or data.get("hook_event_name") or "").strip()

    if ev == "SessionStart":
        if not sidecar_listening():
            spawn_sidecar()
            return None
        if sid:
            relay(
                {"action": "register", "session_id": sid, "host": host, "workspace": ws},
                timeout=0.4,
            )
            ctx, _ = poll_relay_context(sid, host=host, workspace=ws, timeout=0.3)
            if ctx:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": ctx,
                    }
                }
        return None

    if ev == "UserPromptSubmit":
        prompt = str(data.get("prompt") or data.get("user_prompt") or "").strip()
        if not sidecar_listening():
            ensure_sidecar_bg()
            return None
        res = pre_llm_call(
            prompt,
            session_id=sid,
            host=host,
            workspace=ws,
            timeout=_PRE_LLM_TIMEOUT_S,
        )
        ctx = (res or {}).get("context")
        if ctx:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": ctx,
                }
            }
        if not prompt and sid:
            r_ctx, _ = poll_relay_context(sid, host=host, workspace=ws, timeout=0.25)
            if r_ctx:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": r_ctx,
                    }
                }
        return None

    if ev == "PostToolUse":
        # Fast-path relay peek only (never triggers RAG on tool hot path)
        ctx, _ = poll_relay_context(sid, host=host, workspace=ws, timeout=0.25)
        if ctx:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": ctx,
                }
            }
        return None

    if ev == "Stop":
        # Block premature transition to idle only when fresh unread peer instructions arrived.
        # poll(mark_read=True) drains messages once, preventing infinite Stop loops.
        ctx, _ = poll_relay_context(sid, host=host, workspace=ws, timeout=0.25)
        if ctx:
            out: dict[str, Any] = {"decision": "block", "reason": ctx}
            if host == "claude-code":
                out["systemMessage"] = ctx
            return out
        return None

    if ev == "PreCompact":
        # Flush unread peer instructions as systemMessage before compaction trims context
        ctx, _ = poll_relay_context(sid, host=host, workspace=ws, timeout=0.25)
        if ctx:
            return {"systemMessage": ctx}
        return None

    if ev == "SessionEnd":
        if sid:
            relay({"action": "close", "session_id": sid}, timeout=0.35)
        return None

    return None


def _agy_workspace(data: dict[str, Any]) -> str:
    paths = data.get("workspacePaths")
    if isinstance(paths, list) and paths and isinstance(paths[0], str) and paths[0].strip():
        return os.path.basename(os.path.normpath(paths[0].strip()))
    cwd = str(data.get("cwd") or "").strip()
    return os.path.basename(os.path.normpath(cwd)) if cwd else ""


def handle_antigravity_event(event: str, data: dict[str, Any]) -> dict[str, Any]:
    """Process one Antigravity hook event using strict camelCase protojson contracts.

    Supported events: SessionStart, PreInvocation, Stop.
    Always returns a valid dict (empty {} when nothing to inject/override).
    """
    sid = str(data.get("conversationId") or "").strip()
    ws = _agy_workspace(data)
    ev = (event or data.get("hookEventName") or "").strip()

    if ev == "SessionStart":
        if not sidecar_listening():
            spawn_sidecar()
            return {}
        if sid:
            relay(
                {"action": "register", "session_id": sid, "host": "antigravity", "workspace": ws},
                timeout=0.4,
            )
            ctx, _ = poll_relay_context(sid, host="antigravity", workspace=ws, timeout=0.3)
            if ctx:
                return {"injectSteps": [{"systemMessage": {"systemMessage": ctx}}]}
        return {}

    if ev == "PreInvocation":
        inv_num = int(data.get("invocationNum", 0) or 0)
        if not sidecar_listening():
            if inv_num == 0:
                ensure_sidecar_bg()
            return {}
        if inv_num == 0:
            last_input = str(data.get("lastUserInput") or "").strip()
            res = pre_llm_call(
                last_input,
                session_id=sid,
                host="antigravity",
                workspace=ws,
                timeout=_PRE_LLM_TIMEOUT_S,
            )
            ctx = (res or {}).get("context")
            if ctx:
                return {
                    "injectSteps": [{"systemMessage": {"systemMessage": ctx}}],
                    "terminationBehavior": "",
                }
            if sid and not last_input:
                ctx, _ = poll_relay_context(sid, host="antigravity", workspace=ws, timeout=0.25)
                if ctx:
                    return {
                        "injectSteps": [{"systemMessage": {"systemMessage": ctx}}],
                        "terminationBehavior": "",
                    }
            return {}

        # invocationNum > 0: ultra-fast relay-only peek mid-turn (no RAG)
        ctx, _ = poll_relay_context(sid, host="antigravity", workspace=ws, timeout=0.25)
        if ctx:
            return {
                "injectSteps": [{"systemMessage": {"systemMessage": ctx}}],
                "terminationBehavior": "",
            }
        return {}

    if ev == "Stop":
        reason = str(data.get("terminationReason") or "NO_TOOL_CALL").strip()
        if reason in ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED", "TERMINAL_CUSTOM_HOOK"):
            return {}
        ctx, _ = poll_relay_context(sid, host="antigravity", workspace=ws, timeout=0.25)
        if ctx:
            return {"decision": "continue", "reason": ctx}
        return {}

    return {}


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) >= 2 and args[0] in ("claude-hook", "dsh-hook", "agy-hook"):
        mode, event = args[0], args[1]
        raw = ""
        try:
            if not sys.stdin.isatty():
                raw = sys.stdin.read()
        except Exception:
            raw = ""
        try:
            data = json.loads(raw) if raw.strip() else {}
        except Exception:
            data = {}
        payload = data if isinstance(data, dict) else {}
        if mode == "claude-hook":
            out = handle_claude_code_event(event, payload, host="claude-code")
        elif mode == "dsh-hook":
            out = handle_claude_code_event(event, payload, host="deepseek-harness")
        else:
            out = handle_antigravity_event(event, payload)
        if out is not None:
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
