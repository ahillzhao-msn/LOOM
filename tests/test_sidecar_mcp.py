"""Hermetic contract tests for the stdlib LOOM MCP stdio bridge."""
from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

MCP_PATH = Path(__file__).resolve().parent.parent / "integrations" / "sidecar" / "mcp_server.py"


def _load_mcp_module():
    spec = importlib.util.spec_from_file_location("loom_mcp_server", MCP_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeSidecarHandler(BaseHTTPRequestHandler):
    def _reply(self, code: int, body: dict) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._reply(200, {
                "ready": True,
                "pid": 1234,
                "warm_s": 1.2,
                "requests": 3,
                "entries": 42,
                "model": "multilingual-e5-small",
                "endpoints": ["/health", "/pre_llm_call", "/query", "/solidify", "/flywheel", "/relay"],
                "relay_sessions": 0,
                "error": None,
            })
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if self.path == "/query":
            self._reply(200, {
                "query": payload.get("query", ""),
                "count": 1,
                "ms": 12,
                "results": [
                    {
                        "score": 0.8812,
                        "domain": payload.get("domain") or "PROJECT_LOOM",
                        "source": "unit_test",
                        "heading": "Sidecar",
                        "content": "Single-instance LOOM sidecar over loopback HTTP.",
                    }
                ],
            })
        elif self.path == "/solidify":
            self._reply(200, {
                "status": "ok",
                "entries_added": 1,
                "total_entries": 43,
                "detail": "ok",
                "ms": 18,
            })
        elif self.path == "/flywheel":
            self._reply(200, {
                "status": "ok",
                "action": payload.get("action", "status"),
                "total_entries": 43,
                "centroids_count": 2,
                "ms": 25,
            })
        elif self.path == "/relay":
            self._reply(200, {
                "status": "ok",
                "action": payload.get("action", "peers"),
                "session_id": payload.get("session_id", ""),
                "count": 1,
                "peers": [{"session_id": "hermes-1", "host": "hermes"}],
                "ms": 1,
            })
        else:
            self._reply(404, {"error": "not found"})

    def log_message(self, *args) -> None:
        pass


@pytest.fixture()
def fake_sidecar():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeSidecarHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        srv.shutdown()
        srv.server_close()


def test_mcp_protocol_and_tools(fake_sidecar, monkeypatch):
    mod = _load_mcp_module()
    monkeypatch.setattr(mod, "_load_cfg", lambda: {"port": fake_sidecar})

    sent: list[dict] = []
    monkeypatch.setattr(mod, "_send", sent.append)

    mod._handle_request({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2024-11-05"},
    })
    assert sent[-1]["result"]["serverInfo"]["name"] == "loom-rag"

    mod._handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = {t["name"]: t for t in sent[-1]["result"]["tools"]}
    assert list(tools.keys()) == ["loom_query", "loom_solidify", "loom_health", "loom_flywheel", "loom_relay"]
    q_props = tools["loom_query"]["inputSchema"]["properties"]
    assert q_props["top_k"]["default"] == 5
    assert q_props["min_score"]["default"] == 0.76

    mod._handle_request({
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "loom_flywheel", "arguments": {"action": "status"}},
    })
    assert sent[-1]["result"]["isError"] is False
    assert '"centroids_count": 2' in sent[-1]["result"]["content"][0]["text"]

    mod._handle_request({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "loom_health", "arguments": {}},
    })
    assert sent[-1]["result"]["isError"] is False
    assert '"entries": 42' in sent[-1]["result"]["content"][0]["text"]

    mod._handle_request({
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {"name": "loom_query", "arguments": {"query": "sidecar", "domain": "PROJECT_LOOM"}},
    })
    assert sent[-1]["result"]["isError"] is False
    assert "score=0.8812" in sent[-1]["result"]["content"][0]["text"]

    mod._handle_request({
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {"name": "loom_solidify", "arguments": {"insight": "Test note", "domain": "PROJECT_LOOM"}},
    })
    assert sent[-1]["result"]["isError"] is False
    assert '"entries_added": 1' in sent[-1]["result"]["content"][0]["text"]

    mod._handle_request({
        "jsonrpc": "2.0",
        "id": 8,
        "method": "tools/call",
        "params": {"name": "loom_relay", "arguments": {"action": "peers"}},
    })
    assert sent[-1]["result"]["isError"] is False
    assert '"hermes-1"' in sent[-1]["result"]["content"][0]["text"]

    mod._handle_request({"jsonrpc": "2.0", "id": 6, "method": "nonexistent/method"})
    assert sent[-1]["error"]["code"] == -32601
