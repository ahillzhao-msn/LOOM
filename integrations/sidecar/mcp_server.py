"""Stdlib-only MCP stdio bridge for the LOOM local RAG sidecar (127.0.0.1:7790).

Runs on system Python 3.12 with zero third-party dependencies. All ChromaDB and
ONNX embedding operations remain isolated in the single-instance LOOM sidecar,
avoiding HNSW lock conflicts and duplicate model memory across agents.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SIDECAR_DIR = Path.home() / ".loom" / "sidecar"
SERVER_INFO = {"name": "loom-rag", "version": "1.0.0"}
_DEFAULT_HOST = os.environ.get("LOOM_HOST", "").strip() or "mcp"
_DEFAULT_SESSION_ID = f"{_DEFAULT_HOST}-{os.getpid()}"
_RELAY_SESSIONS_USED: set[str] = set()

TOOLS = [
    {
        "name": "loom_query",
        "description": (
            "Query the local LOOM RAG knowledge base (30k+ chunks covering SAP, "
            "IID, GIS, PROJECT_LOOM, PROJECT_GO, PROJECT_YICENET, PROJECT_DESIGN, "
            "and GENERAL). Fast (~50ms) local semantic search to avoid redundant "
            "file reads and token spend."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language search query.",
                },
                "top_k": {
                    "type": "integer",
                    "description": "Maximum number of chunks to return (1-10, default 5).",
                    "default": 5,
                },
                "domain": {
                    "type": "string",
                    "description": (
                        "Optional domain filter, e.g. SAP_PM, SAP_SCM, SAP_ABAP, "
                        "IID_SAP, PROJECT_LOOM, PROJECT_GO, PROJECT_YICENET, PROJECT_SSRS, GENERAL."
                    ),
                },
                "min_score": {
                    "type": "number",
                    "description": "Minimum cosine similarity threshold (default 0.76).",
                    "default": 0.76,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "loom_solidify",
        "description": (
            "Persist a verified architectural decision, troubleshooting fix, or "
            "reusable project insight into the local LOOM RAG knowledge base."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "insight": {
                    "type": "string",
                    "description": "Concise, self-contained English knowledge note to store.",
                },
                "domain": {
                    "type": "string",
                    "description": "Target domain label (e.g. PROJECT_LOOM, SAP_PM, GENERAL).",
                    "default": "GENERAL",
                },
                "title": {
                    "type": "string",
                    "description": "Optional short title for the knowledge entry.",
                },
                "source": {
                    "type": "string",
                    "description": "Origin tag (default: antigravity).",
                    "default": "antigravity",
                },
            },
            "required": ["insight"],
        },
    },
    {
        "name": "loom_health",
        "description": (
            "Check LOOM local RAG sidecar status, readiness, total indexed chunks, "
            "and active embedding model. Auto-starts the sidecar if idle-exited."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "loom_flywheel",
        "description": (
            "Inspect or drive LOOM's E1-E5 knowledge flywheel through the single-instance "
            "sidecar: 'status' (domain distribution + event state), 'audit' (KbAuditor health "
            "report), 'rebuild_centroids' (recompute domain centroids and update DomainRegistry), "
            "or 'trigger' (evaluate E1-E5 flywheel events)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "audit", "rebuild_centroids", "trigger"],
                    "description": "Flywheel operation to run (default: status).",
                    "default": "status",
                },
                "domain": {
                    "type": "string",
                    "description": "Optional domain name for 'trigger' action.",
                },
                "include_e5": {
                    "type": "boolean",
                    "description": "Whether 'trigger' also checks E5 staleness (default false).",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "loom_relay",
        "description": (
            "Ephemeral in-memory cross-session / cross-host live messaging across local AI clients "
            "(Antigravity, Claude Code, Claude Desktop, Hermes, DeepSeek Harness). Messages to a host "
            "that can be woken (Hermes, Claude Code, DeepSeek Harness) start a turn there even when it "
            "is idle; others receive them at their next turn or tool call. Zero disk history: "
            "disappears when sessions close or expire; does NOT write to ChromaDB or the knowledge flywheel."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["peers", "register", "send", "poll", "ack", "close"],
                    "description": (
                        "Relay action: list active peers, register session, send message, poll inbox, "
                        "ack leased messages, or close session."
                    ),
                    "default": "peers",
                },
                "session_id": {
                    "type": "string",
                    "description": "Your relay session identifier (use the one your session start note gives).",
                },
                "host": {
                    "type": "string",
                    "description": "Caller host label, e.g. antigravity, claude-code, claude-desktop, hermes, deepseek-harness.",
                },
                "workspace": {
                    "type": "string",
                    "description": "Optional workspace/repo name for discovery and routing.",
                },
                "role": {
                    "type": "string",
                    "description": "Optional short role label (e.g. coordinator, reviewer, worker).",
                },
                "to": {
                    "type": "string",
                    "description": "Target session_id, host name (e.g. hermes, claude-code), 'workspace:<name>', or 'all' (for send).",
                },
                "message": {
                    "type": "string",
                    "description": "Live message text to deliver ephemerally (for send).",
                },
                "topic": {
                    "type": "string",
                    "description": "Optional short subject tag (for send).",
                },
                "reply_to": {
                    "type": "string",
                    "description": "msg_id this send answers. Replies do not wake the recipient unless wake=true.",
                },
                "wake": {
                    "type": "boolean",
                    "description": (
                        "Whether the send may start a turn on an idle recipient (default: true for new "
                        "messages, false for replies). Agent-to-agent chains stop waking after 3 hops."
                    ),
                },
                "msg_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Message ids to confirm (for ack).",
                },
                "wait_s": {
                    "type": "number",
                    "description": "Optional long-poll wait in seconds (0..25, default 0) for poll.",
                    "default": 0,
                },
            },
        },
    },
]


def _load_cfg() -> dict[str, Any]:
    try:
        return json.loads((SIDECAR_DIR / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return {"port": 7790}


def _base_url() -> str:
    return f"http://127.0.0.1:{int(_load_cfg().get('port', 7790))}"


def _http_get(path: str, timeout: float = 2.0) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(f"{_base_url()}{path}", timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return None


def _http_post(path: str, payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{_base_url()}{path}",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _spawn_sidecar() -> None:
    cfg = _load_cfg()
    py = cfg.get("python")
    server = SIDECAR_DIR / "server.py"
    if not py or not os.path.exists(py) or not server.exists():
        raise RuntimeError(f"LOOM sidecar not startable (python={py}, server={server.exists()})")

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

    exe = py
    kw: dict[str, Any] = {}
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


def _ensure_ready(wait_s: float = 25.0) -> dict[str, Any]:
    health = _http_get("/health", timeout=0.5)
    if health and health.get("ready"):
        return health
    if health is None:
        _spawn_sidecar()
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        time.sleep(0.4)
        health = _http_get("/health", timeout=1.0)
        if health and health.get("ready"):
            return health
    raise RuntimeError(f"LOOM sidecar did not become ready within {wait_s:.0f}s (last={health})")


def _format_query_results(data: dict[str, Any]) -> str:
    if data.get("error"):
        return f"LOOM query error: {data['error']}"
    results = data.get("results") or []
    if not results:
        return f"No LOOM matches found for query: {data.get('query', '')} ({data.get('ms', 0)}ms)"
    lines = [
        f"LOOM RAG: {len(results)} match(es) in {data.get('ms', 0)}ms for \"{data.get('query', '')}\""
    ]
    for i, item in enumerate(results, 1):
        meta_parts = [f"domain={item.get('domain', 'GENERAL')}", f"score={item.get('score', 0):.4f}"]
        if item.get("source"):
            meta_parts.append(f"source={item['source']}")
        if item.get("heading"):
            meta_parts.append(f"heading={item['heading']}")
        lines.append(f"\n[{i}] " + " | ".join(meta_parts))
        lines.append(item.get("content", ""))
    return "\n".join(lines)


def _call_tool(name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
    try:
        health = _ensure_ready()
        if name == "loom_health":
            return json.dumps(health, ensure_ascii=False, indent=2), False
        if name == "loom_query":
            res = _http_post("/query", arguments, timeout=15.0)
            return _format_query_results(res), bool(res.get("error"))
        if name == "loom_solidify":
            res = _http_post("/solidify", arguments, timeout=20.0)
            return json.dumps(res, ensure_ascii=False, indent=2), res.get("status") == "error"
        if name == "loom_flywheel":
            res = _http_post("/flywheel", arguments, timeout=60.0)
            return json.dumps(res, ensure_ascii=False, indent=2), res.get("status") == "error"
        if name == "loom_relay":
            payload = dict(arguments)
            act = str(payload.get("action") or "peers").strip().lower()
            sid = str(payload.get("session_id") or "").strip() or _DEFAULT_SESSION_ID
            payload["session_id"] = sid
            if act == "send" and not payload.get("from_session"):
                payload["from_session"] = sid
            if act in ("register", "send", "poll") and not payload.get("host"):
                payload["host"] = _DEFAULT_HOST
            if act in ("register", "send", "poll", "ack"):
                _RELAY_SESSIONS_USED.add(sid)
            elif act == "close":
                _RELAY_SESSIONS_USED.discard(sid)
            wait_s = float(payload.get("wait_s") or 0.0)
            timeout = max(15.0, min(wait_s, 25.0) + 5.0)
            res = _http_post("/relay", payload, timeout=timeout)
            return json.dumps(res, ensure_ascii=False, indent=2), res.get("status") == "error"
        return f"Unknown tool: {name}", True
    except urllib.error.HTTPError as e:
        return f"LOOM HTTP error {e.code}: {e.reason}", True
    except Exception as e:  # noqa: BLE001
        return f"LOOM MCP error: {type(e).__name__}: {e}", True


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _handle_request(req: dict[str, Any]) -> None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized":
        return

    if method == "initialize":
        proto = params.get("protocolVersion") or "2024-11-05"
        _send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        })
        return

    if method == "ping":
        _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        return

    if method == "tools/list":
        _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        return

    if method == "tools/call":
        name = params.get("name", "")
        arguments = params.get("arguments") or {}
        text, is_error = _call_tool(name, arguments)
        _send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": text}],
                "isError": is_error,
            },
        })
        return

    if req_id is not None:
        _send({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        })


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(req, dict):
                _handle_request(req)
    finally:
        for sid in list(_RELAY_SESSIONS_USED):
            try:
                _http_post("/relay", {"action": "close", "session_id": sid}, timeout=0.4)
            except Exception:
                pass
        _RELAY_SESSIONS_USED.clear()


if __name__ == "__main__":
    main()
