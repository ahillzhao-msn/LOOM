"""Ephemeral in-memory cross-session and cross-host relay hub.

Zero disk persistence, zero ChromaDB/flywheel side effects: all peer registrations
and queued messages live strictly in RAM inside the single-instance LOOM sidecar
and vanish cleanly when sessions close, expire by TTL, or the sidecar exits.

Delivery model (event-driven, no client-side schedules):

- Piggyback: lifecycle hooks drain the inbox (``poll``) whenever the host fires one.
- Wake: a host that can start a turn on an idle session keeps one blocking
  ``poll(wake_only=True)`` open. It returns the instant a wake-flagged message lands
  (Condition notify, no timer), with the messages *leased* rather than removed. The
  host acks after it really injected them; an unacked lease expires and the messages
  are offered again, up to ``_MAX_WAKE_ATTEMPTS`` times, then fall back to piggyback.
- Loop guard: every message carries a ``hop`` count. Replies default to no wake, a
  session woken by hop N sends at hop N+1 until a human turn resets it, hops at or
  above ``_MAX_WAKE_HOPS`` never wake, and each recipient has a wake rate limit.
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any


_DEFAULT_TTL_S = 1800.0
_MAX_QUEUE_LEN = 64
_MAX_WAIT_S = 25.0
_MAX_MSG_CHARS = 8000
_DEFAULT_LEASE_S = 30.0
_MAX_LEASE_S = 300.0
_MAX_WAKE_ATTEMPTS = 3
_MAX_WAKE_HOPS = 3
_WAKE_WINDOW_S = 60.0
_MAX_WAKES_PER_WINDOW = 6
_CAUSE_TTL_S = 900.0
_RECENT_IDS = 2048

RELAY_HEADER = "▎Ephemeral Peer Relay"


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
    waiting: int = 0
    waiter: str = ""
    wake_times: deque[float] = field(default_factory=deque)
    cause_hop: int | None = None
    cause_at: float = 0.0


def _norm_host(value: str) -> str:
    return (value or "").strip().lower().replace("_", "-")


def _public(msg: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in msg.items() if not k.startswith("_")}


class RelayHub:
    """Thread-safe ephemeral message router across heterogeneous local AI clients."""

    def __init__(self, default_ttl_s: float = _DEFAULT_TTL_S) -> None:
        self._default_ttl_s = float(default_ttl_s)
        self._lock = threading.RLock()
        self._sessions: dict[str, _SessionState] = {}
        self._recent: OrderedDict[str, int] = OrderedDict()  # msg_id -> hop

    # ── internals ────────────────────────────────────────────────────────────

    def _prune_locked(self, now: float) -> list[str]:
        # A session with a blocked waiter is alive by definition, whatever last_seen says.
        expired = [
            sid
            for sid, st in self._sessions.items()
            if st.waiting == 0 and (now - st.last_seen) > st.ttl_s
        ]
        for sid in expired:
            st = self._sessions.pop(sid)
            st.queue.clear()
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
    def _release_expired_locked(st: _SessionState, now: float) -> float | None:
        """Return expired leases to the inbox; give the nearest remaining lease deadline."""
        nearest: float | None = None
        for m in st.queue:
            until = m.get("_lease_until") or 0.0
            if not until:
                continue
            if until <= now:
                m["_lease_until"] = 0.0
                if m.get("_attempts", 0) >= _MAX_WAKE_ATTEMPTS:
                    m["_wake"] = False  # host never confirmed: leave it to piggyback delivery
            elif nearest is None or until < nearest:
                nearest = until
        return nearest

    def _wake_budget_locked(self, st: _SessionState, now: float) -> bool:
        while st.wake_times and now - st.wake_times[0] > _WAKE_WINDOW_S:
            st.wake_times.popleft()
        if len(st.wake_times) >= _MAX_WAKES_PER_WINDOW:
            return False
        st.wake_times.append(now)
        return True

    def _remember_locked(self, msg_id: str, hop: int) -> None:
        self._recent[msg_id] = hop
        self._recent.move_to_end(msg_id)
        while len(self._recent) > _RECENT_IDS:
            self._recent.popitem(last=False)

    @staticmethod
    def _peer_view(st: _SessionState, now: float) -> dict[str, Any]:
        return {
            "session_id": st.session_id,
            "host": st.host,
            "workspace": st.workspace,
            "role": st.role,
            "unread": sum(1 for m in st.queue if not m.get("_lease_until")),
            "wakeable": st.waiting > 0,
            "idle_s": round(max(0.0, now - st.last_seen), 1),
            "ttl_s": st.ttl_s,
        }

    # ── public API ───────────────────────────────────────────────────────────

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
        reply_to: str = "",
        wake: bool | None = None,
        hop: int | None = None,
        msg_id: str = "",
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
        reply_to = (reply_to or "").strip()
        new_id = (msg_id or "").strip()[:64]
        with self._lock:
            self._prune_locked(now)
            if new_id and new_id in self._recent:
                return {"status": "duplicate", "action": "send", "msg_id": new_id, "delivered_to": [], "count": 0}
            sender_st: _SessionState | None = None
            if sender_id:
                sender_st = self._upsert_locked(
                    sender_id, host=host, workspace=workspace, now=now
                )
                sender_host = sender_st.host
                sender_ws = sender_st.workspace
            else:
                sender_host = (host or "unknown").strip()
                sender_ws = (workspace or "").strip()

            if hop is not None:
                eff_hop = max(0, min(int(hop), 99))
            elif reply_to and reply_to in self._recent:
                eff_hop = self._recent[reply_to] + 1
            elif sender_st is not None and sender_st.cause_hop is not None and now - sender_st.cause_at < _CAUSE_TTL_S:
                eff_hop = sender_st.cause_hop + 1
            else:
                eff_hop = 0
            want_wake = bool(wake) if wake is not None else not reply_to

            recipients = self._resolve_targets_locked(target, exclude_sid=sender_id)
            if not recipients:
                return {
                    "status": "no_recipient",
                    "action": "send",
                    "to": target,
                    "delivered_to": [],
                    "active_peers": len(self._sessions),
                }

            new_id = new_id or uuid.uuid4().hex[:10]
            envelope = {
                "msg_id": new_id,
                "ts": round(now, 3),
                "from_session": sender_id or sender_host,
                "from_host": sender_host,
                "from_workspace": sender_ws,
                "to": target,
                "topic": (topic or "").strip(),
                "reply_to": reply_to,
                "hop": eff_hop,
                "message": msg_text,
            }
            self._remember_locked(new_id, eff_hop)
            delivered_to: list[str] = []
            woken: list[str] = []
            for st in recipients:
                w = want_wake and eff_hop < _MAX_WAKE_HOPS and self._wake_budget_locked(st, now)
                st.queue.append({**envelope, "wake": w, "_wake": w, "_lease_until": 0.0, "_attempts": 0})
                delivered_to.append(st.session_id)
                if w:
                    woken.append(st.session_id)
                st.cond.notify_all()

            return {
                "status": "delivered",
                "action": "send",
                "msg_id": new_id,
                "hop": eff_hop,
                "delivered_to": delivered_to,
                "woken": woken,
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
        wake_only: bool = False,
        lease_s: float | None = None,
        waiter: str = "",
    ) -> dict[str, Any]:
        """Read the inbox.

        Default: drain unleased messages (piggyback delivery). ``wake_only`` blocks until a
        wake-flagged message arrives and returns it leased (ack to remove). ``waiter`` names
        the blocking caller: a newer waiter on the same session supersedes the older one.
        """
        sid = (session_id or "").strip()
        if not sid:
            return {"status": "error", "action": "poll", "error": "missing session_id"}

        wait_cap = max(0.0, min(float(wait_s or 0.0), _MAX_WAIT_S))
        max_items = max(1, min(int(limit or 20), _MAX_QUEUE_LEN))
        deadline = time.monotonic() + wait_cap
        lease = None
        if wake_only or lease_s:
            lease = max(1.0, min(float(lease_s or _DEFAULT_LEASE_S), _MAX_LEASE_S))
        token = (waiter or "").strip()

        def _available(st: _SessionState) -> list[dict[str, Any]]:
            return [
                m for m in st.queue
                if not m.get("_lease_until") and (m.get("_wake") or not wake_only)
            ]

        with self._lock:
            now = time.time()
            self._prune_locked(now)
            st = self._upsert_locked(
                sid, host=host, workspace=workspace, role=role, now=now
            )
            if token:
                st.waiter = token
                st.cond.notify_all()  # tell an older waiter it has been replaced
            nearest = self._release_expired_locked(st, now)
            avail = _available(st)
            while not avail and wait_cap > 0.0:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._sessions.get(sid) is not st:
                    break
                if token and st.waiter != token:
                    break
                if nearest is not None:
                    remaining = min(remaining, max(0.05, nearest - time.time()))
                st.waiting += 1
                try:
                    st.cond.wait(timeout=remaining)
                finally:
                    st.waiting -= 1
                nearest = self._release_expired_locked(st, time.time())
                avail = _available(st)

            if self._sessions.get(sid) is not st:
                return {
                    "status": "closed",
                    "action": "poll",
                    "session_id": sid,
                    "count": 0,
                    "messages": [],
                }
            if token and st.waiter != token:
                return {
                    "status": "superseded",
                    "action": "poll",
                    "session_id": sid,
                    "count": 0,
                    "messages": [],
                }

            st.last_seen = time.time()
            picked = avail[:max_items]
            if lease is not None:
                until = time.time() + lease
                for m in picked:
                    m["_lease_until"] = until
                    m["_attempts"] = m.get("_attempts", 0) + 1
                msgs = [{**_public(m), "attempt": m["_attempts"]} for m in picked]
            elif mark_read:
                ids = {id(m) for m in picked}
                kept = [m for m in st.queue if id(m) not in ids]
                st.queue.clear()
                st.queue.extend(kept)
                msgs = [_public(m) for m in picked]
            else:
                msgs = [_public(m) for m in picked]

            return {
                "status": "ok",
                "action": "poll",
                "session_id": sid,
                "count": len(msgs),
                "remaining": sum(1 for m in st.queue if not m.get("_lease_until")),
                "leased": lease is not None,
                "messages": msgs,
            }

    def ack(self, session_id: str, msg_ids: list[str], *, consume: bool = True) -> dict[str, Any]:
        """Confirm leased messages: ``consume`` removes them; otherwise they stay for piggyback, unwoken."""
        sid = (session_id or "").strip()
        wanted = {str(x).strip() for x in (msg_ids or []) if str(x).strip()}
        if not sid or not wanted:
            return {"status": "error", "action": "ack", "error": "missing session_id or msg_ids"}
        with self._lock:
            st = self._sessions.get(sid)
            if st is None:
                return {"status": "closed", "action": "ack", "session_id": sid, "acked": 0}
            now = time.time()
            hit = [m for m in st.queue if m.get("msg_id") in wanted]
            if consume:
                for m in hit:
                    if m.get("_wake"):
                        hop = int(m.get("hop", 0))
                        st.cause_hop = hop if st.cause_hop is None else max(st.cause_hop, hop)
                        st.cause_at = now
                kept = [m for m in st.queue if m.get("msg_id") not in wanted]
                st.queue.clear()
                st.queue.extend(kept)
            else:
                for m in hit:
                    m["_lease_until"] = 0.0
                    m["_wake"] = False
                    m["wake"] = False
            st.last_seen = now
            st.cond.notify_all()
            return {
                "status": "ok",
                "action": "ack",
                "session_id": sid,
                "acked": len(hit),
                "consumed": bool(consume),
            }

    def note_user_turn(self, session_id: str) -> None:
        """A human started a turn in this session: the agent-to-agent chain starts over."""
        sid = (session_id or "").strip()
        with self._lock:
            st = self._sessions.get(sid)
            if st is not None:
                st.cause_hop = None
                st.cause_at = 0.0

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

    def waiting_count(self) -> int:
        """Blocked wake listeners right now (keeps the sidecar from idle-exiting)."""
        with self._lock:
            return sum(st.waiting for st in self._sessions.values())
