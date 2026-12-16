"""Unit tests for the ephemeral in-memory LOOM cross-host RelayHub."""
from __future__ import annotations

import importlib.util
import sys
import threading
import time
from pathlib import Path

RELAY_PATH = Path(__file__).resolve().parent.parent / "integrations" / "sidecar" / "relay.py"


def _load_relay_cls():
    spec = importlib.util.spec_from_file_location("loom_sidecar_relay", RELAY_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.RelayHub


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
