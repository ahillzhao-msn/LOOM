"""Ephemeral in-memory cross-session and cross-host relay hub.

Zero disk persistence, zero ChromaDB/flywheel side effects: all peer registrations
and queued messages live strictly in RAM inside the single-instance LOOM sidecar
and vanish cleanly when sessions close, expire by TTL, or the sidecar exits.
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any


_DEFAULT_TTL_S = 1800.0
_MAX_QUEUE_LEN = 64
_MAX_WAIT_S = 25.0
_MAX_MSG_CHARS = 8000


@dataclass
class _SessionState:
    session_id: str
    host: str = "unknown"
    workspace: str = ""
    role: str = ""
    joined_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    ttl_s: float = _DEFAULT_TTL_S
    queue: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=_MAX_QUEUE_LEN))
    cond: threading.Condition = field(default_factory=threading.Condition)


def _norm_host(value: str) -> str:
    return (value or "").strip().lower().replace("_", "-")


class RelayHub:
    """Thread-safe ephemeral message router across heterogeneous local AI clients."""

    def __init__(self, default_ttl_s: float = _DEFAULT_TTL_S) -> None:
        self._default_ttl_s = float(default_ttl_s)
        self._lock = threading.RLock()
        self._sessions: dict[str, _SessionState] = {}

    def _prune_locked(self, now: float) -> list[str]:
        expired = [
            sid
            for sid, st in self._sessions.items()
            if (now - st.last_seen) > st.ttl_s
        ]
        for sid in expired:
            st = self._sessions.pop(sid)
            st.queue.clear()
            with st.cond:
                st.cond.notify_all()
        return expired

    def _upsert_locked(
        self,
        session_id: str,
        *,
        host: str = "",
        workspace: str = "",
        role: str = "",
        ttl_s: float | None = None,
        now: float | None = None,
    ) -> _SessionState:
        ts = now if now is not None else time.time()
        st = self._sessions.get(session_id)
        effective_ttl = max(10.0, min(float(ttl_s), 86400.0)) if ttl_s is not None else self._default_ttl_s
        if st is None:
            st = _SessionState(
                session_id=session_id,
                host=(host or "unknown").strip(),
                workspace=(workspace or "").strip(),
                role=(role or "").strip(),
                joined_at=ts,
                last_seen=ts,
                ttl_s=effective_ttl,
                cond=threading.Condition(self._lock),
            )
            self._sessions[session_id] = st
        else:
            st.last_seen = ts
            if host and host.strip() and (st.host in ("", "unknown") or host.strip() != "unknown"):
                st.host = host.strip()
            if workspace and workspace.strip():
                st.workspace = workspace.strip()
            if role and role.strip():
                st.role = role.strip()
            if ttl_s is not None:
                st.ttl_s = effective_ttl
        return st

    @staticmethod
    def _peer_view(st: _SessionState, now: float) -> dict[str, Any]:
        return {
            "session_id": st.session_id,
            "host": st.host,
            "workspace": st.workspace,
            "role": st.role,
            "unread": len(st.queue),
            "idle_s": round(max(0.0, now - st.last_seen), 1),
            "ttl_s": st.ttl_s,
        }

    def register(
        self,
        session_id: str = "",
        *,
        host: str = "unknown",
        workspace: str = "",
        role: str = "",
        ttl_s: float | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        sid = (session_id or "").strip()
        if not sid:
            prefix = _norm_host(host) or "peer"
            sid = f"{prefix}-{uuid.uuid4().hex[:8]}"
        with self._lock:
            self._prune_locked(now)
            st = self._upsert_locked(
                sid, host=host, workspace=workspace, role=role, ttl_s=ttl_s, now=now
            )
            peers = [self._peer_view(s, now) for s in self._sessions.values()]
            return {
                "status": "ok",
                "action": "register",
                "session": self._peer_view(st, now),
                "peers": peers,
            }

    def peers(self, *, host: str = "", workspace: str = "") -> dict[str, Any]:
        now = time.time()
        h_filter = _norm_host(host)
        w_filter = (workspace or "").strip().lower()
        with self._lock:
            self._prune_locked(now)
            out = []
            for st in self._sessions.values():
                if h_filter and _norm_host(st.host) != h_filter:
                    continue
                if w_filter and st.workspace.strip().lower() != w_filter:
                    continue
                out.append(self._peer_view(st, now))
            out.sort(key=lambda p: (p["host"], p["session_id"]))
            return {
                "status": "ok",
                "action": "peers",
                "count": len(out),
                "peers": out,
            }

    def send(
        self,
        *,
        to: str,
        message: str,
        from_session: str = "",
        host: str = "",
        workspace: str = "",
        topic: str = "",
    ) -> dict[str, Any]:
        msg_text = (message or "").strip()
        if not msg_text:
            return {"status": "error", "action": "send", "error": "empty message"}
        if len(msg_text) > _MAX_MSG_CHARS:
            msg_text = msg_text[:_MAX_MSG_CHARS]
        target = (to or "").strip()
        if not target:
            return {"status": "error", "action": "send", "error": "missing 'to' target"}

        now = time.time()
        sender_id = (from_session or "").strip()
        with self._lock:
            self._prune_locked(now)
            if sender_id:
                sender_st = self._upsert_locked(
                    sender_id, host=host, workspace=workspace, now=now
                )
                sender_host = sender_st.host
                sender_ws = sender_st.workspace
            else:
                sender_host = (host or "unknown").strip()
                sender_ws = (workspace or "").strip()

            recipients = self._resolve_targets_locked(target, exclude_sid=sender_id)
            if not recipients:
                return {
                    "status": "no_recipient",
                    "action": "send",
                    "to": target,
                    "delivered_to": [],
                    "active_peers": len(self._sessions),
                }

            envelope = {
                "msg_id": uuid.uuid4().hex[:10],
                "ts": round(now, 3),
                "from_session": sender_id or sender_host,
                "from_host": sender_host,
                "from_workspace": sender_ws,
                "to": target,
                "topic": (topic or "").strip(),
                "message": msg_text,
            }
            delivered_to: list[str] = []
            for st in recipients:
                st.queue.append(dict(envelope))
                delivered_to.append(st.session_id)
                st.cond.notify_all()

            return {
                "status": "delivered",
                "action": "send",
                "msg_id": envelope["msg_id"],
                "delivered_to": delivered_to,
                "count": len(delivered_to),
            }

    def _resolve_targets_locked(self, target: str, *, exclude_sid: str) -> list[_SessionState]:
        if target in self._sessions:
            return [self._sessions[target]]

        t_low = target.lower()
        if t_low in ("all", "*"):
            return [st for sid, st in self._sessions.items() if sid != exclude_sid]

        if t_low.startswith("workspace:"):
            ws_want = target.split(":", 1)[1].strip().lower()
            return [
                st for sid, st in self._sessions.items()
                if sid != exclude_sid and st.workspace.strip().lower() == ws_want
            ]

        host_want = _norm_host(target.split(":", 1)[1] if t_low.startswith("host:") else target)
        return [
            st for sid, st in self._sessions.items()
            if sid != exclude_sid and _norm_host(st.host) == host_want
        ]

    def poll(
        self,
        session_id: str,
        *,
        host: str = "",
        workspace: str = "",
        role: str = "",
        wait_s: float = 0.0,
        limit: int = 20,
        mark_read: bool = True,
    ) -> dict[str, Any]:
        sid = (session_id or "").strip()
        if not sid:
            return {"status": "error", "action": "poll", "error": "missing session_id"}

        wait_cap = max(0.0, min(float(wait_s or 0.0), _MAX_WAIT_S))
        max_items = max(1, min(int(limit or 20), _MAX_QUEUE_LEN))
        deadline = time.monotonic() + wait_cap

        with self._lock:
            now = time.time()
            self._prune_locked(now)
            st = self._upsert_locked(
                sid, host=host, workspace=workspace, role=role, now=now
            )
            while not st.queue and wait_cap > 0.0:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or sid not in self._sessions:
                    break
                st.cond.wait(timeout=remaining)

            if sid not in self._sessions:
                return {
                    "status": "closed",
                    "action": "poll",
                    "session_id": sid,
                    "count": 0,
                    "messages": [],
                }

            st.last_seen = time.time()
            if mark_read:
                msgs: list[dict[str, Any]] = []
                while st.queue and len(msgs) < max_items:
                    msgs.append(st.queue.popleft())
            else:
                msgs = list(st.queue)[:max_items]

            return {
                "status": "ok",
                "action": "poll",
                "session_id": sid,
                "count": len(msgs),
                "remaining": len(st.queue),
                "messages": msgs,
            }

    def close(self, session_id: str) -> dict[str, Any]:
        sid = (session_id or "").strip()
        if not sid:
            return {"status": "error", "action": "close", "error": "missing session_id"}
        with self._lock:
            st = self._sessions.pop(sid, None)
            if st is None:
                return {"status": "ok", "action": "close", "session_id": sid, "removed": False}
            dropped = len(st.queue)
            st.queue.clear()
            st.cond.notify_all()
            return {
                "status": "ok",
                "action": "close",
                "session_id": sid,
                "removed": True,
                "dropped_unread": dropped,
            }

    def active_count(self) -> int:
        with self._lock:
            self._prune_locked(time.time())
            return len(self._sessions)
