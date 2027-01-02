"""Event-driven relay wake-up: hub semantics plus end-to-end runs against a real sidecar process.

The end-to-end tests start the real integrations/sidecar/server.py as its own process (LOOM's
heavy modules faked so it starts in a second), then drive it through the real Hermes plugin
module and a real Claude Code asyncRewake hook process, the way the hosts do.
"""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from loom.plugins import ClaudeCodePluginAdapter, HermesPluginAdapter, PluginSpec, RuntimeEnv
from loom.plugins.base import SidecarHookMixin

ROOT = Path(__file__).resolve().parents[1]
SIDECAR_SRC = ROOT / "integrations" / "sidecar"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _hub(**kw):
    return _load("loom_relay_wake_hub", SIDECAR_SRC / "relay.py").RelayHub(**kw)


# ── hub semantics ────────────────────────────────────────────────────────────


def test_wake_listener_returns_leased_and_ack_consumes():
    hub = _hub()
    hub.register("h1", host="hermes")
    t0 = time.monotonic()
    threading.Timer(0.05, lambda: hub.send(to="h1", message="ping", from_session="cc-1", host="claude-code")).start()
    res = hub.poll("h1", wake_only=True, wait_s=5)
    assert time.monotonic() - t0 < 1.0  # woken by the send, not by a timeout
    assert res["leased"] is True and res["messages"][0]["message"] == "ping"
    mid = res["messages"][0]["msg_id"]
    # Leased: hidden from piggyback drains, so it cannot be delivered twice
    assert hub.poll("h1")["count"] == 0
    assert hub.ack("h1", [mid])["acked"] == 1
    assert hub.peers()["peers"][0]["unread"] == 0


def test_unacked_lease_is_offered_again_then_left_to_piggyback():
    hub = _hub()
    hub.register("h1", host="hermes")
    hub.send(to="h1", message="retry me", from_session="x")
    for attempt in (1, 2, 3):
        res = hub.poll("h1", wake_only=True, wait_s=2, lease_s=1)
        assert res["messages"][0]["attempt"] == attempt
        time.sleep(1.05)
    # Three unconfirmed wake attempts: no more wake-ups, but the message is not lost
    assert hub.poll("h1", wake_only=True, wait_s=0.3)["count"] == 0
    drained = hub.poll("h1")
    assert [m["message"] for m in drained["messages"]] == ["retry me"]


def test_doorbell_ack_keeps_message_for_piggyback():
    hub = _hub()
    hub.register("cc", host="claude-code")
    hub.send(to="cc", message="keep me", from_session="x")
    mid = hub.poll("cc", wake_only=True, wait_s=1)["messages"][0]["msg_id"]
    hub.ack("cc", [mid], consume=False)
    assert hub.poll("cc", wake_only=True, wait_s=0.2)["count"] == 0
    assert hub.poll("cc")["messages"][0]["message"] == "keep me"


def test_replies_do_not_wake_and_hops_stop_agent_ping_pong():
    hub = _hub()
    hub.register("a", host="hermes")
    hub.register("b", host="claude-code")
    first = hub.send(to="b", message="q", from_session="a")
    assert first["hop"] == 0 and first["woken"] == ["b"]
    # A reply defaults to no wake-up; it waits for b's next turn
    reply = hub.send(to="a", message="answer", from_session="b", reply_to=first["msg_id"])
    assert reply["hop"] == 1 and reply["woken"] == []

    # Woken chain: each agent woken by hop N sends at hop N+1, wake-ups stop at hop 3
    hops = []
    sender, receiver = "a", "b"
    msg = hub.send(to=receiver, message="go", from_session=sender)
    for _ in range(5):
        hops.append((msg["hop"], bool(msg["woken"])))
        got = hub.poll(receiver, wake_only=True, wait_s=0.2)
        if not got["messages"]:
            break
        hub.ack(receiver, [m["msg_id"] for m in got["messages"]])
        sender, receiver = receiver, sender
        msg = hub.send(to=receiver, message="go", from_session=sender)
    assert hops == [(0, True), (1, True), (2, True), (3, False)]

    # A human turn restarts the chain
    hub.note_user_turn("b")
    assert hub.send(to="a", message="fresh", from_session="b")["hop"] == 0


def test_wake_rate_limit_and_duplicate_ids():
    hub = _hub()
    hub.register("t", host="hermes")
    woken = [bool(hub.send(to="t", message=f"m{i}", from_session="s")["woken"]) for i in range(8)]
    assert woken == [True] * 6 + [False] * 2
    assert hub.peers()["peers"][0]["unread"] == 8  # rate-limited messages are still queued
    assert hub.send(to="t", message="x", from_session="s", msg_id="fixed")["status"] == "delivered"
    assert hub.send(to="t", message="x", from_session="s", msg_id="fixed")["status"] == "duplicate"


def test_newer_waiter_supersedes_and_waiting_session_never_expires():
    hub = _hub(default_ttl_s=10.0)
    hub.register("cc", host="claude-code", ttl_s=10.0)
    out: dict = {}

    def old_waiter():
        out["old"] = hub.poll("cc", wake_only=True, wait_s=5, waiter="w1")

    th = threading.Thread(target=old_waiter)
    th.start()
    time.sleep(0.1)
    hub._sessions["cc"].last_seen -= 60  # past TTL, but a waiter is parked on it
    assert hub.active_count() == 1 and hub.waiting_count() == 1
    new = hub.poll("cc", wake_only=True, wait_s=0.1, waiter="w2")
    th.join(2)
    assert out["old"]["status"] == "superseded" and new["status"] == "ok"


# ── end to end against a real sidecar process ────────────────────────────────

_LAUNCHER = r'''
import json, runpy, sys, types
def fake(name, **attrs):
    mod = types.ModuleType(name); mod.__path__ = []; vars(mod).update(attrs); sys.modules[name] = mod
for pkg in ("loom", "loom.tools", "loom.knowledge", "loom.knowledge.rag", "loom.analyzer"):
    fake(pkg)
class Model:
    def encode(self, *a, **k): return [[0.0]]
class Store:
    import types as _t
    _collection = _t.SimpleNamespace(count=lambda: 0)
fake("loom.tools.hermes_tools", loom_recommend=lambda q: json.dumps({"inject_text": ""}))
fake("loom.knowledge.rag.embedding", get_model=lambda _m=Model(): _m)
fake("loom.knowledge.rag.vector_store", VectorStore=Store)
fake("loom.knowledge.rag.rag_engine", RAGEngine=lambda vs: None)
fake("loom.analyzer.solidifier", solidify=lambda **k: {})
fake("loom.config", get_config=lambda: types.SimpleNamespace(embedding_model="test"))
sys.modules["yicenet"] = None
runpy.run_path(sys.argv[1], run_name="__main__")
'''


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def live_sidecar(tmp_path: Path, monkeypatch):
    """Real sidecar process under an isolated home; yields (home, port, post)."""
    home = tmp_path / "home"
    sidecar = home / ".loom" / "sidecar"
    sidecar.mkdir(parents=True)
    for name in ("server.py", "relay.py", "hook_client.py", "mcp_server.py"):
        (sidecar / name).write_bytes((SIDECAR_SRC / name).read_bytes())
    port = _free_port()
    (sidecar / "config.json").write_text(json.dumps({"port": port, "python": sys.executable}), encoding="utf-8")
    launcher = tmp_path / "launch.py"
    launcher.write_text(_LAUNCHER, encoding="utf-8")
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "PYTHONUTF8": "1"}
    proc = subprocess.Popen([sys.executable, str(launcher), str(sidecar / "server.py")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def post(path: str, payload: dict, timeout: float = 10.0) -> dict:
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.5) as resp:
                if json.loads(resp.read()).get("ready"):
                    break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("sidecar did not start")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    try:
        yield home, port, post
    finally:
        proc.kill()
        proc.wait(5)


def test_hermes_plugin_wakes_idle_session_through_inject_message(tmp_path: Path, live_sidecar):
    home, _port, post = live_sidecar
    plugin = tmp_path / "loom_hooks_init.py"
    plugin.write_text(HermesPluginAdapter._render_init_py(PluginSpec()), encoding="utf-8")
    hmod = _load("hermes_loom_hooks_e2e", plugin)
    hmod._SIDECAR_DIR = home / ".loom" / "sidecar"
    sys.modules.pop("hook_client", None)  # import the copy in this test's sidecar dir
    injected: list[tuple[str, str]] = []

    class Ctx:
        def register_hook(self, *_a): pass
        def register_tool(self, **_k): pass
        def in_delegated_child(self): return False
        def inject_message(self, content, role="user", *, session_key=None, origin=None):
            injected.append((session_key, content))
            return True

    hmod.register(Ctx())
    hmod._bound_session_key = lambda: "ses_h1"
    try:
        hmod.on_session_start(session_id="h1", platform="cli")
        deadline = time.monotonic() + 5
        while not post("/relay", {"action": "peers"})["peers"] or not post("/relay", {"action": "peers"})["peers"][0]["wakeable"]:
            assert time.monotonic() < deadline, "watcher never parked on the hub"
            time.sleep(0.05)

        t0 = time.perf_counter()
        sent = post("/relay", {"action": "send", "to": "hermes", "message": "CC finished the build",
                               "from_session": "cc-7", "host": "claude-code"})
        assert sent["woken"] == ["h1"]
        while not injected:
            assert time.perf_counter() - t0 < 3, "idle Hermes session was not woken"
            time.sleep(0.005)
        latency_ms = (time.perf_counter() - t0) * 1000
        key, text = injected[0]
        assert key == "ses_h1"
        assert "CC finished the build" in text and f"reply_to={sent['msg_id']}" in text
        print(f"\nhermes wake latency: {latency_ms:.1f} ms")

        # Acked after the injection: nothing left to deliver twice
        deadline = time.monotonic() + 2
        while post("/relay", {"action": "peers"})["peers"][0]["unread"]:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        # The injected turn's pre_llm_call does not reset the hop chain; Hermes answering sends hop 1
        post("/pre_llm_call", {"user_message": text, "session_id": "h1", "host": "hermes"})
        post("/relay", {"action": "register", "session_id": "cc-7", "host": "claude-code"})
        assert post("/relay", {"action": "send", "to": "cc-7", "message": "ok", "from_session": "h1"})["hop"] == 1

        # Turn end keeps the session reachable; finalize closes it and stops the listener
        hmod.on_session_end(session_id="h1")
        assert any(p["session_id"] == "h1" for p in post("/relay", {"action": "peers"})["peers"])
        hmod.on_session_finalize(session_id="h1")
        assert not any(p["session_id"] == "h1" for p in post("/relay", {"action": "peers", "host": "hermes"})["peers"])
    finally:
        for sid in list(hmod._watchers):
            hmod._stop_watcher(sid)


def test_claude_code_async_rewake_hook_process_exits_2_on_peer_message(tmp_path: Path, live_sidecar):
    home, _port, post = live_sidecar
    hook = tmp_path / "loom_hook.py"
    hook.write_text(SidecarHookMixin.render_hook_dispatcher_py(PluginSpec(), hook_mode="claude-hook"), encoding="utf-8")
    assert any(h.get("asyncRewake") for h in json.loads(
        ClaudeCodePluginAdapter().render_bundle(PluginSpec(), RuntimeEnv(home=home))["hooks/hooks.json"]
    )["hooks"]["Stop"][0]["hooks"])
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}

    def start_waiter() -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, str(hook), "RelayWait"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        p.stdin.write(json.dumps({"session_id": "cc-9", "cwd": str(tmp_path / "GSI")}).encode())
        p.stdin.close()
        return p

    def wait_parked() -> None:
        deadline = time.monotonic() + 5
        while True:
            peers = post("/relay", {"action": "peers", "host": "claude-code"})["peers"]
            if peers and peers[0]["wakeable"]:
                return
            assert time.monotonic() < deadline, "rewake hook never parked"
            time.sleep(0.05)

    first = start_waiter()
    wait_parked()
    # The next Stop's waiter replaces the previous one: at most one stays parked per session
    second = start_waiter()
    assert first.wait(5) == 0
    wait_parked()

    # A reply does not wake the idle session; it waits for the next prompt
    post("/relay", {"action": "send", "to": "cc-9", "message": "fyi", "from_session": "h1", "reply_to": "zzz"})
    time.sleep(0.3)
    assert second.poll() is None

    t0 = time.perf_counter()
    post("/relay", {"action": "send", "to": "claude-code", "message": "Hermes needs a review", "from_session": "h1",
                    "host": "hermes"})
    assert second.wait(5) == 2
    latency_ms = (time.perf_counter() - t0) * 1000
    err = second.stderr.read().decode("utf-8")
    assert "Hermes needs a review" in err and "fyi" not in err
    print(f"\nclaude code rewake latency: {latency_ms:.1f} ms")

    # The reply is delivered with the next prompt (piggyback), the woken one is not repeated
    ctx = post("/pre_llm_call", {"user_message": "next", "session_id": "cc-9", "host": "claude-code"})["context"]
    assert "fyi" in ctx and "Hermes needs a review" not in ctx


def test_antigravity_wait_command_prints_the_next_message_once(live_sidecar):
    home, _port, post = live_sidecar
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    client = str(home / ".loom" / "sidecar" / "hook_client.py")

    def start(budget: float = 30) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, client, "agy-wait", "--session", "agy-r", "--budget", str(budget)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)

    def wait_parked() -> None:
        deadline = time.monotonic() + 5
        while not any(p["wakeable"] for p in post("/relay", {"action": "peers", "host": "antigravity"})["peers"]):
            assert time.monotonic() < deadline, "agy-wait never parked"
            time.sleep(0.05)

    first = start()
    wait_parked()
    t0 = time.perf_counter()
    # a reply carries no wake flag, and no hook drains this inbox: it has to arrive all the same
    post("/relay", {"action": "send", "to": "agy-r", "message": "r\u00e9ponse", "from_session": "cc-1", "reply_to": "x"})
    assert first.wait(5) == 0
    print(f"\nagy-wait latency with the end of the process: {(time.perf_counter() - t0) * 1000:.0f} ms")
    assert "r\u00e9ponse" in first.stdout.read().decode("utf-8")

    late = start(budget=2)  # delivered and acked: not offered again
    assert late.wait(10) == 3 and b"no message: timeout" in late.stdout.read()

    post("/relay", {"action": "send", "to": "agy-r", "message": "came before", "from_session": "cc-1"})
    early = start()
    assert early.wait(10) == 0 and b"came before" in early.stdout.read()

    old = start()
    wait_parked()
    new = start()
    assert old.wait(10) == 4
    new.kill()
    new.wait(5)
