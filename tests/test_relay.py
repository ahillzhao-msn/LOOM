"""Unit tests for the ephemeral in-memory LOOM cross-host RelayHub."""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

RELAY_PATH = Path(__file__).resolve().parent.parent / "integrations" / "sidecar" / "relay.py"
HOOK_CLIENT_PATH = Path(__file__).resolve().parent.parent / "integrations" / "sidecar" / "hook_client.py"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_relay_cls():
    return _load_mod("loom_sidecar_relay", RELAY_PATH).RelayHub


def test_register_route_and_close():
    RelayHub = _load_relay_cls()
    hub = RelayHub(default_ttl_s=60.0)

    r1 = hub.register("ag-1", host="antigravity", workspace="LOOM", role="coordinator")
    r2 = hub.register("hermes-1", host="hermes", workspace="LOOM", role="reviewer")
    r3 = hub.register("cc-1", host="claude-code", workspace="SSRS", role="worker")
    assert len(r3["peers"]) == 3
    assert r1["session"]["host"] == "antigravity"
    assert r2["session"]["session_id"] == "hermes-1"

    # Host routing delivers to hermes without echoing to sender
    sent = hub.send(to="hermes", message="Audit health check?", from_session="ag-1", topic="audit")
    assert sent["status"] == "delivered"
    assert sent["delivered_to"] == ["hermes-1"]

    # Workspace routing targets only workspace=LOOM peers (excluding sender ag-1)
    ws_sent = hub.send(to="workspace:LOOM", message="LOOM context note", from_session="ag-1")
    assert ws_sent["delivered_to"] == ["hermes-1"]

    # Broadcast targets all active peers excluding sender
    all_sent = hub.send(to="all", message="Sync up", from_session="ag-1")
    assert set(all_sent["delivered_to"]) == {"hermes-1", "cc-1"}

    # Poll drains messages in FIFO order
    polled = hub.poll("hermes-1")
    assert polled["count"] == 3
    assert [m["message"] for m in polled["messages"]] == [
        "Audit health check?",
        "LOOM context note",
        "Sync up",
    ]
    assert hub.poll("hermes-1")["count"] == 0

    # Close removes session & discards any queued unread items ('Sync up' + 'One last ping')
    hub.send(to="cc-1", message="One last ping", from_session="ag-1")
    closed = hub.close("cc-1")
    assert closed["removed"] is True
    assert closed["dropped_unread"] == 2
    assert hub.active_count() == 2


def test_long_poll_wakes_immediately_on_send():
    RelayHub = _load_relay_cls()
    hub = RelayHub()
    hub.register("waiter", host="antigravity")

    def _delayed_reply():
        time.sleep(0.06)
        hub.send(to="waiter", message="Live instant reply", from_session="hermes-1", host="hermes")

    t0 = time.monotonic()
    th = threading.Thread(target=_delayed_reply, daemon=True)
    th.start()
    res = hub.poll("waiter", wait_s=5.0)
    elapsed = time.monotonic() - t0
    th.join(timeout=1.0)

    assert res["count"] == 1
    assert res["messages"][0]["message"] == "Live instant reply"
    assert elapsed < 1.0  # Woke on Condition rather than waiting 5s


def test_ttl_expiration_auto_prunes_sessions():
    RelayHub = _load_relay_cls()
    hub = RelayHub(default_ttl_s=10.0)
    hub.register("short-lived", host="claude-desktop", ttl_s=10.0)
    # Force last_seen past TTL
    hub._sessions["short-lived"].last_seen -= 20.0
    assert hub.active_count() == 0
    assert hub.peers()["count"] == 0


def test_claude_code_hook_lifecycle_with_live_relay_hub(monkeypatch):
    RelayHub = _load_relay_cls()
    hc = _load_mod("loom_sidecar_hook_client", HOOK_CLIENT_PATH)
    hub = RelayHub()

    class _Handler(BaseHTTPRequestHandler):
        def _reply(self, code: int, body: dict) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", 0))
            p = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            if self.path == "/relay":
                act = p.get("action")
                if act == "register":
                    self._reply(200, hub.register(p.get("session_id", ""), host=p.get("host", "unknown"), workspace=p.get("workspace", "")))
                elif act == "poll":
                    self._reply(200, hub.poll(p.get("session_id", ""), host=p.get("host", ""), workspace=p.get("workspace", "")))
                elif act == "close":
                    self._reply(200, hub.close(p.get("session_id", "")))
                else:
                    self._reply(200, hub.peers())
            elif self.path == "/pre_llm_call":
                polled = hub.poll(p.get("session_id", ""), host=p.get("host", ""), workspace=p.get("workspace", ""))
                ctx = hc._format_poll_messages(polled.get("messages") or [])
                self._reply(200, {"context": ctx or None, "ms": {"total": 1}})
            else:
                self._reply(404, {})

        def log_message(self, *args) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        monkeypatch.setattr(hc, "sidecar_port", lambda: port)

        # 1. SessionStart registers Claude Code session under workspace GSI
        ss = hc.handle_claude_code_event("SessionStart", {"session_id": "cc-42", "cwd": "/tmp/GSI"})
        # The session start note tells the agent its relay identity so peers can reply to it
        assert "session_id=cc-42" in ss["hookSpecificOutput"]["additionalContext"]
        peers = hub.peers(host="claude-code")["peers"]
        assert len(peers) == 1 and peers[0]["session_id"] == "cc-42" and peers[0]["workspace"] == "GSI"

        # 2. Peer (e.g. Antigravity) sends a live question to claude-code
        hub.send(to="claude-code", message="Can you pause soon?", from_session="ag-main", host="antigravity", topic="sync")

        # 3. UserPromptSubmit receives the peer relay message automatically in hookSpecificOutput
        out = hc.handle_claude_code_event("UserPromptSubmit", {"session_id": "cc-42", "cwd": "/tmp/GSI", "prompt": "continue"})
        assert out is not None
        hook_out = out["hookSpecificOutput"]
        assert hook_out["hookEventName"] == "UserPromptSubmit"
        assert "Can you pause soon?" in hook_out["additionalContext"]

        # 3b. Mid-turn PostToolUse receives newly arrived peer instruction without user prompt
        hub.send(to="claude-code", message="Switch to read-only check", from_session="ag-main", host="antigravity")
        ptu = hc.handle_claude_code_event("PostToolUse", {"session_id": "cc-42", "cwd": "/tmp/GSI"})
        assert ptu is not None
        assert ptu["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
        assert "Switch to read-only check" in ptu["hookSpecificOutput"]["additionalContext"]
        # Second PostToolUse with empty inbox is silent
        assert hc.handle_claude_code_event("PostToolUse", {"session_id": "cc-42", "cwd": "/tmp/GSI"}) is None

        # 3c. Stop blocks premature idle only while unread peer message is present (no infinite loop)
        hub.send(to="claude-code", message="Run final audit before stopping", from_session="ag-main", host="antigravity")
        stop1 = hc.handle_claude_code_event("Stop", {"session_id": "cc-42", "cwd": "/tmp/GSI"})
        assert stop1 is not None and stop1["decision"] == "block"
        assert "Run final audit before stopping" in stop1["reason"]
        assert hc.handle_claude_code_event("Stop", {"session_id": "cc-42", "cwd": "/tmp/GSI"}) is None

        # 3d. PreCompact preserves unread peer instruction as systemMessage
        hub.send(to="claude-code", message="Preserve X check", from_session="ag-main", host="antigravity")
        pc = hc.handle_claude_code_event("PreCompact", {"session_id": "cc-42", "cwd": "/tmp/GSI"})
        assert pc is not None and "Preserve X check" in pc["systemMessage"]

        # 4. SessionEnd closes cc-42; peer ag-main stays open until it closes too
        hc.handle_claude_code_event("SessionEnd", {"session_id": "cc-42"})
        assert hub.peers(host="claude-code")["count"] == 0
        hub.close("ag-main")
        assert hub.active_count() == 0
    finally:
        srv.shutdown()
        srv.server_close()


def test_antigravity_hook_lifecycle_with_live_relay_hub(monkeypatch):
    RelayHub = _load_relay_cls()
    hc = _load_mod("loom_sidecar_hook_client", HOOK_CLIENT_PATH)
    hub = RelayHub()
    rag_calls: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def _reply(self, code: int, body: dict) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", 0))
            p = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            if self.path == "/relay":
                act = p.get("action")
                if act == "register":
                    self._reply(200, hub.register(p.get("session_id", ""), host=p.get("host", "unknown"), workspace=p.get("workspace", "")))
                elif act == "poll":
                    self._reply(200, hub.poll(p.get("session_id", ""), host=p.get("host", ""), workspace=p.get("workspace", "")))
                else:
                    self._reply(200, hub.peers())
            elif self.path == "/pre_llm_call":
                rag_calls.append(p)
                polled = hub.poll(p.get("session_id", ""), host=p.get("host", ""), workspace=p.get("workspace", ""))
                ctx = hc._format_poll_messages(polled.get("messages") or [])
                if p.get("user_message"):
                    ctx = (ctx + "\n\nRAG: hit" if ctx else "RAG: hit")
                self._reply(200, {"context": ctx or None, "ms": {"total": 2}})
            else:
                self._reply(404, {})

        def log_message(self, *args) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        monkeypatch.setattr(hc, "sidecar_port", lambda: port)

        # 1. SessionStart registers Antigravity conversationId under workspace LOOM
        ag_ss = hc.handle_antigravity_event("SessionStart", {"conversationId": "conv-99", "workspacePaths": ["C:/work/LOOM"]})
        assert "session_id=conv-99" in ag_ss["injectSteps"][0]["systemMessage"]["systemMessage"]
        peers = hub.peers(host="antigravity")["peers"]
        assert len(peers) == 1 and peers[0]["session_id"] == "conv-99" and peers[0]["workspace"] == "LOOM"

        # 2. PreInvocation invocationNum=0 triggers RAG + Relay in strict camelCase injectSteps shape
        hub.send(to="antigravity", message="CC finished SSRS deploy", from_session="cc-42", host="claude-code", topic="done")
        pre0 = hc.handle_antigravity_event(
            "PreInvocation",
            {"conversationId": "conv-99", "workspacePaths": ["C:/work/LOOM"], "invocationNum": 0, "lastUserInput": "check"},
        )
        assert len(rag_calls) == 1
        step_text = pre0["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "CC finished SSRS deploy" in step_text and "RAG: hit" in step_text

        # 3. PreInvocation invocationNum=2 skips RAG and still delivers mid-turn peer message
        hub.send(to="antigravity", message="Urgent follow-up from CC", from_session="cc-42", host="claude-code")
        pre2 = hc.handle_antigravity_event(
            "PreInvocation",
            {"conversationId": "conv-99", "workspacePaths": ["C:/work/LOOM"], "invocationNum": 2},
        )
        assert len(rag_calls) == 1  # RAG NOT called on mid-turn tool follow-up
        assert "Urgent follow-up from CC" in pre2["injectSteps"][0]["systemMessage"]["systemMessage"]

        # 4. Stop returns {"decision": "continue"} on NO_TOOL_CALL when unread message arrives, skips USER_CANCELED
        hub.send(to="antigravity", message="Wait, verify metric!", from_session="cc-42", host="claude-code")
        assert hc.handle_antigravity_event(
            "Stop", {"conversationId": "conv-99", "terminationReason": "USER_CANCELED"}
        ) == {}
        stop1 = hc.handle_antigravity_event(
            "Stop", {"conversationId": "conv-99", "terminationReason": "NO_TOOL_CALL"}
        )
        assert stop1["decision"] == "continue" and "Wait, verify metric!" in stop1["reason"]
        assert hc.handle_antigravity_event(
            "Stop", {"conversationId": "conv-99", "terminationReason": "NO_TOOL_CALL"}
        ) == {}

        # 5. DeepSeek Harness (dsh-hook) reuses Claude-Code dialect under host="deepseek-harness" without systemMessage warning
        assert "session_id=dsh-7" in hc.handle_claude_code_event(
            "SessionStart", {"session_id": "dsh-7", "cwd": "/tmp/LOOM"}, host="deepseek-harness"
        )["hookSpecificOutput"]["additionalContext"]
        dsh_peers = hub.peers(host="deepseek-harness")["peers"]
        assert len(dsh_peers) == 1 and dsh_peers[0]["session_id"] == "dsh-7"
        hub.send(to="deepseek-harness", message="Steer DSH to check lint", from_session="cc-42", host="claude-code")
        dsh_stop = hc.handle_claude_code_event("Stop", {"session_id": "dsh-7"}, host="deepseek-harness")
        assert dsh_stop == {"decision": "block", "reason": dsh_stop["reason"]}
        assert "Steer DSH to check lint" in dsh_stop["reason"]
        assert "systemMessage" not in dsh_stop
    finally:
        srv.shutdown()
        srv.server_close()
