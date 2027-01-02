"""LOOM + YiCeNet sidecar — resident process that serves Hermes' pre_llm_call.

Why: Hermes 1.0.0 runs plugins in a managed venv (py3.14) that has neither loom nor
yicenet (torch / chromadb / sentence-transformers). Importing them in-process costs
~14 s cold, which blows any sub-second budget. This process pays that once, warm.

  GET  /health        -> {"ready": bool, "pid": n, "warm_s": x, "requests": n}
  POST /pre_llm_call  -> {"context": str|None, "skipped": str|None, "ms": {...}}

Runs under the interpreter in ~/.loom/sidecar/config.json ("python").
Single instance: first process to bind the port wins. Exits after idle_exit_s.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from relay import RELAY_HEADER, RelayHub  # noqa: E402

RELAY = RelayHub()

HOME = Path.home() / ".loom" / "sidecar"
HOME.mkdir(parents=True, exist_ok=True)
CFG = {"port": 7790, "idle_exit_s": 7200, "knowledge_min_score": 0.60,
       "max_inject_chars": 1800, "lock_wait_s": 0.4}
try:
    CFG.update(json.loads((HOME / "config.json").read_text(encoding="utf-8")))
except Exception:
    pass

# pythonw has no stdio: give every writer (LOOM's flow chain goes to stderr) a log file.
_log = open(HOME / "sidecar.log", "a", encoding="utf-8", buffering=1)
sys.stdout = sys.stderr = _log

# Offline + quiet BEFORE transformers is imported (otherwise bge-small load = 33 s of HF retries).
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("TQDM_DISABLE", "1")
os.environ.setdefault("LOOM_CONFIG_FILE", str(Path.home() / ".loom" / "loom.yaml"))
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

STATE = {"ready": False, "error": None, "warm_s": None, "requests": 0,
         "entries": None, "model": None,
         "last": time.monotonic(), "t0": time.monotonic()}
LOCK = threading.Lock()          # LOOM manager / MemoryBank are not thread-safe
_loom_recommend = None
_attend = None
_get_model = None
_rag_engine = None
_solidify = None


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ── warm-up ──────────────────────────────────────────────────────────────────

def _cache_encode(model) -> None:
    """LOOM embeds the same query 2-4x per turn (different slicing, same text). LRU the
    encoder so repeats cost ~0. Runtime wrapper only — LOOM source untouched."""
    orig = model.encode
    cache: dict = {}

    def encode(sentences, *a, **kw):
        if isinstance(sentences, list) and len(sentences) == 1 and not a:
            key = sentences[0]
            hit = cache.get(key)
            if hit is not None:
                return hit
            out = orig(sentences, *a, **kw)
            if len(cache) > 64:
                cache.clear()
            cache[key] = out
            return out
        return orig(sentences, *a, **kw)

    model.encode = encode


def warm() -> None:
    global _loom_recommend, _attend, _get_model, _rag_engine, _solidify
    t = time.perf_counter()
    try:
        from loom.tools.hermes_tools import loom_recommend
        from loom.knowledge.rag.embedding import get_model
        from loom.knowledge.rag.vector_store import VectorStore
        from loom.knowledge.rag.rag_engine import RAGEngine
        from loom.analyzer.solidifier import solidify
        from loom.config import get_config
        _loom_recommend, _get_model = loom_recommend, get_model
        _cache_encode(get_model())
        vs = VectorStore()
        _rag_engine = RAGEngine(vs)
        _solidify = solidify
        STATE["model"] = str(get_config().embedding_model)
        try:
            STATE["entries"] = vs._collection.count()
        except Exception:
            STATE["entries"] = None
        # YiCeNet is optional: without it LOOM still serves recall, only no hexagram attendance.
        try:
            from yicenet.engine_provider import EngineProvider
            _attend = EngineProvider.get_engine().attend
        except Exception as e:  # noqa: BLE001
            _attend = None
            log(f"YiCeNet unavailable, continuing without it: {type(e).__name__}: {e}")
        # Touch the HNSW segments with varied queries so the first real turn is not a cold page-in.
        for q in ("warmup", "SAP PM 维护工单", "继续", "review the code in this repository",
                  "为什么系统变慢", "你好"):
            _loom_recommend(q)
        STATE["warm_s"] = round(time.perf_counter() - t, 2)
        STATE["ready"] = True
        log(f"READY in {STATE['warm_s']}s entries={STATE['entries']}")
    except Exception as e:  # noqa: BLE001
        import traceback
        STATE["error"] = f"{type(e).__name__}: {e}"
        log("WARM FAILED\n" + traceback.format_exc())


# ── context assembly ─────────────────────────────────────────────────────────

_ENTRY = re.compile(r"^\s*\[(\w+)\]\s+score=([0-9.]+)")


def gate_inject(text: str) -> str:
    """Drop what is measured noise, keep the rest of LOOM's own output verbatim:
       * 知識召回 entries with source memory_hint (it is a raw embedding-vector dump) or score < min
       * 難度 section (EVAL returned the identical Tier1/Score1 for every probe query)"""
    if not text:
        return ""
    min_score = float(CFG["knowledge_min_score"])
    parts = re.split(r"(?m)^(?=▎)", text)
    out = []
    for p in parts:
        if p.startswith("▎難度") or p.startswith("▎难度"):
            continue
        if p.startswith("▎知識召回") or p.startswith("▎知识召回"):
            lines = p.rstrip().split("\n")
            kept, cur, keep = [], None, False
            for ln in lines[1:]:
                m = _ENTRY.match(ln)
                if m:
                    if cur and keep:
                        kept.append(cur)
                    keep = m.group(1) != "memory_hint" and float(m.group(2)) >= min_score
                    cur = [ln]
                elif cur is not None:
                    cur.append(ln)
            if cur and keep:
                kept.append(cur)
            if not kept:
                continue
            body = "\n".join("\n".join(e).rstrip() for e in kept)
            out.append(f"▎知識召回: {len(kept)} 條 (score≥{min_score})\n{body}\n")
            continue
        out.append(p)
    res = "".join(out).strip()
    # LOOM's 卦链 grows without bound (18 hexagrams seen) — keep the last N
    def _cap(m):
        items = [x for x in re.split(r"\s*→\s*", m.group(2)) if x]
        tail = m.group(3)
        return m.group(1) + " → ".join((["…"] if len(items) > 6 else []) + items[-6:]) + tail
    res = re.sub(r"(?m)^(\s*卦链:\s*)(.+?)((?:\s·.*)?)$", _cap, res)
    res = re.sub(r"\n{3,}", "\n\n", res)
    cap = int(CFG["max_inject_chars"])
    return res if len(res) <= cap else res[:cap].rstrip() + "…"


def compressed_history(user_turns: list[str], rx: dict) -> str:
    retain, summ = set(rx.get("retain_turns", [])), set(rx.get("summarize_turns", []))
    if not retain and not summ:
        return ""
    lines = []
    for tid in range(max(list(retain) + list(summ) + [-1]) + 1):
        if tid >= len(user_turns):
            break
        msg = user_turns[tid].strip()
        if not msg:
            continue
        if tid in retain:
            lines.append(f"[{tid}] {msg[:600]}{'…' if len(msg) > 600 else ''}")
        elif tid in summ:
            lines.append(f"[{tid}:摘要] {msg[:120]}{'…' if len(msg) > 120 else ''}")
    if not lines:
        return ""
    return f"〈歷史摘要 | {rx.get('mode', '?')} | {rx.get('key_insight', '')}〉\n" + "\n".join(lines)


def _format_relay_messages(sid: str, host: str, workspace: str) -> str:
    """Drain any unread ephemeral peer messages for this active session without blocking RAG."""
    if not sid:
        return ""
    res = RELAY.poll(sid, host=host, workspace=workspace, wait_s=0.0)
    msgs = res.get("messages") or []
    if not msgs:
        return ""
    lines = [f"{RELAY_HEADER} (in-memory only, session-scoped):"]
    for m in msgs:
        ts_str = time.strftime("%H:%M:%S", time.localtime(float(m.get("ts", time.time()))))
        sender = f"{m.get('from_host', 'peer')}:{m.get('from_session', '?')}"
        ws = f" ({m['from_workspace']})" if m.get("from_workspace") else ""
        topic = f" [{m['topic']}]" if m.get("topic") else ""
        mid = f" #{m['msg_id']}" if m.get("msg_id") else ""
        lines.append(f"- [{ts_str}]{mid} from {sender}{ws}{topic}: {m.get('message', '')}")
    return "\n".join(lines)


def pre_llm_call(p: dict) -> dict:
    msg = (p.get("user_message") or "").strip()
    sid = p.get("session_id") or ""
    host = (p.get("host") or "").strip()
    workspace = (p.get("workspace") or "").strip()
    if not msg:
        return {"context": None, "skipped": "empty"}
    if sid and not msg.lstrip().startswith(RELAY_HEADER):
        # A human turn (not a relay-injected one) restarts the agent-to-agent hop chain.
        RELAY.note_user_turn(sid)
    relay_ctx = _format_relay_messages(sid, host, workspace)
    if not STATE["ready"]:
        return {"context": relay_ctx or None, "skipped": "warming" if not relay_ctx else None}
    if not LOCK.acquire(timeout=float(CFG["lock_wait_s"])):
        return {"context": relay_ctx or None, "skipped": "busy" if not relay_ctx else None}
    ms = {}
    try:
        t = time.perf_counter()
        inject = ""
        try:
            rec = json.loads(_loom_recommend(msg))
            inject = gate_inject(rec.get("inject_text") or rec.get("context") or "")
        except Exception as e:  # noqa: BLE001
            log(f"recommend failed: {type(e).__name__}: {e}")
        ms["loom"] = round((time.perf_counter() - t) * 1000)

        t = time.perf_counter()
        hist = ""
        turns = [s for s in (p.get("user_turns") or []) if isinstance(s, str)]
        try:
            import numpy as np
            if sid and _attend is not None:
                # history already holds the current message iff its last user turn matches
                cur_in = bool(turns) and turns[-1][:50] == msg[:50]
                turn_id = len(turns) - 1 if cur_in else len(turns)
                emb = np.asarray(_get_model().encode([msg[:512]], show_progress_bar=False)[0], dtype=np.float32)
                rx = _attend(text=msg, session_id=sid, turn_id=max(turn_id, 0),
                             turn_summary=msg[:80], embedding=emb).get("context_prescription", {})
                if rx and rx.get("mode") != "full":
                    hist = compressed_history(turns, rx)
        except Exception as e:  # noqa: BLE001
            log(f"attend failed: {type(e).__name__}: {e}")
        ms["attend"] = round((time.perf_counter() - t) * 1000)
    finally:
        LOCK.release()
    ctx = "\n\n".join(x for x in (relay_ctx, inject if len(inject) > 10 else "", hist) if x) or None
    return {"context": ctx, "skipped": None, "ms": ms}


def _as_bool(value, default: bool | None = None) -> bool | None:
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def handle_relay(p: dict) -> dict:
    """Ephemeral in-memory cross-session / cross-host conversation relay."""
    t = time.perf_counter()
    action = str(p.get("action") or "peers").strip().lower()
    sid = str(p.get("session_id") or "").strip()
    host = str(p.get("host") or "")
    workspace = str(p.get("workspace") or "")
    role = str(p.get("role") or "")
    if action == "register":
        out = RELAY.register(sid, host=host or "unknown", workspace=workspace, role=role, ttl_s=p.get("ttl_s"))
    elif action == "peers":
        out = RELAY.peers(host=host, workspace=workspace)
    elif action == "send":
        hop = p.get("hop")
        out = RELAY.send(
            to=str(p.get("to") or ""),
            message=str(p.get("message") or ""),
            from_session=str(p.get("from_session") or sid),
            host=host,
            workspace=workspace,
            topic=str(p.get("topic") or ""),
            reply_to=str(p.get("reply_to") or ""),
            wake=_as_bool(p.get("wake")),
            hop=int(hop) if hop not in (None, "") else None,
            msg_id=str(p.get("msg_id") or ""),
        )
    elif action == "poll":
        lease = p.get("lease_s")
        out = RELAY.poll(
            sid,
            host=host,
            workspace=workspace,
            role=role,
            wait_s=float(p.get("wait_s") or 0.0),
            limit=int(p.get("limit") or 20),
            mark_read=bool(_as_bool(p.get("mark_read"), True)),
            wake_only=bool(_as_bool(p.get("wake_only"), False)),
            lease_s=float(lease) if lease not in (None, "") else None,
            waiter=str(p.get("waiter") or ""),
        )
    elif action == "ack":
        ids = p.get("msg_ids") or p.get("msg_id") or []
        if isinstance(ids, str):
            ids = [x for x in ids.replace(",", " ").split() if x]
        out = RELAY.ack(sid, list(ids), consume=bool(_as_bool(p.get("consume"), True)))
    elif action == "close":
        out = RELAY.close(sid)
    else:
        out = {"status": "error", "error": f"Unknown relay action: {action}"}
    out["ms"] = round((time.perf_counter() - t) * 1000)
    return out


def handle_query(p: dict) -> dict:
    """Direct RAG search for active agent queries (MCP / CLI)."""
    q = (p.get("query") or p.get("text") or "").strip()
    if not q:
        return {"query": "", "count": 0, "results": [], "error": "empty query"}
    if not STATE["ready"] or _rag_engine is None:
        return {"query": q, "count": 0, "results": [], "error": "warming"}
    top_k = max(1, min(int(p.get("top_k", 5)), 10))
    domain = p.get("domain") or None
    min_score = float(p.get("min_score", 0.76))
    soft = bool(p.get("soft", False))
    max_content = max(200, min(int(p.get("max_content_chars", 900)), 3000))
    if not LOCK.acquire(timeout=5.0):
        return {"query": q, "count": 0, "results": [], "error": "busy"}
    t = time.perf_counter()
    try:
        raw = _rag_engine.query(q, top_k=top_k, domain=domain, soft=soft)
        items = []
        for r in raw.get("results", []):
            score = round(float(r.get("score", 0.0)), 4)
            if score < min_score:
                continue
            meta = r.get("metadata") or {}
            content = (r.get("content") or "").strip()
            if len(content) > max_content:
                content = content[:max_content].rstrip() + "..."
            items.append({
                "score": score,
                "domain": meta.get("domain", "GENERAL"),
                "source": meta.get("source", ""),
                "heading": meta.get("heading", ""),
                "content": content,
            })
        ms = round((time.perf_counter() - t) * 1000)
        return {"query": q, "count": len(items), "results": items, "ms": ms}
    finally:
        LOCK.release()


def handle_solidify(p: dict) -> dict:
    """Persist a verified insight into LOOM ChromaDB via the single-instance sidecar."""
    insight = (p.get("insight") or "").strip()
    if not insight:
        return {"status": "error", "error": "empty insight"}
    if not STATE["ready"] or _solidify is None:
        return {"status": "error", "error": "warming"}
    domain = (p.get("domain") or "GENERAL").strip() or "GENERAL"
    source = (p.get("source") or "antigravity").strip() or "antigravity"
    title = (p.get("title") or "").strip()
    if not LOCK.acquire(timeout=10.0):
        return {"status": "error", "error": "busy"}
    t = time.perf_counter()
    try:
        res = _solidify(insight=insight, domain=domain, source=source, title=title)
        try:
            if _rag_engine is not None:
                STATE["entries"] = _rag_engine._vs._collection.count()
        except Exception:
            pass
        ms = round((time.perf_counter() - t) * 1000)
        return {
            "status": res.get("status", "ok"),
            "entries_added": int(res.get("entries", 0)),
            "total_entries": STATE["entries"],
            "detail": res.get("detail", ""),
            "ms": ms,
        }
    finally:
        LOCK.release()


def handle_flywheel(p: dict) -> dict:
    """Expose LOOM's E1-E5 flywheel, domain stats, KB audit, and centroid rebuild over HTTP."""
    action = (p.get("action") or "status").strip().lower()
    if action not in ("status", "audit", "rebuild_centroids", "trigger"):
        return {"status": "error", "error": f"unknown flywheel action: {action}"}
    if not STATE["ready"] or _rag_engine is None:
        return {"status": "error", "error": "warming"}
    if not LOCK.acquire(timeout=30.0):
        return {"status": "error", "error": "busy"}
    t = time.perf_counter()
    try:
        import numpy as np
        from loom.config import get_config
        from loom.knowledge.classify.domain_registry import DomainRegistry
        from loom.knowledge.flywheel_events import EventChecker

        cfg = get_config()
        vs = _rag_engine._vs
        ec = EventChecker(vs, _rag_engine)
        centroids_path = cfg.data_dir / cfg.centroids_filename

        def _all_domain_counts() -> dict[str, int]:
            metas = vs._get_paged(None, include=["metadatas"]).get("metadatas") or []
            counts: dict[str, int] = {}
            for m in metas:
                dom = str(m.get("domain") or "GENERAL") if isinstance(m, dict) else "GENERAL"
                counts[dom] = counts.get(dom, 0) + 1
            return dict(sorted(counts.items(), key=lambda kv: -kv[1]))

        if action == "status":
            counts = _all_domain_counts()
            centroids = {}
            if centroids_path.exists():
                try:
                    centroids = json.loads(centroids_path.read_text(encoding="utf-8"))
                except Exception:
                    centroids = {}
            dr = DomainRegistry.instance()
            return {
                "status": "ok",
                "action": "status",
                "total_entries": sum(counts.values()),
                "domain_counts": counts,
                "centroids_count": len(centroids),
                "registered_domains": dr.count,
                "event_state": ec._state,
                "ms": round((time.perf_counter() - t) * 1000),
            }

        if action == "audit":
            from loom.analyzer.knowledge_audit import KbAuditor

            report = KbAuditor(store=vs).audit()
            issues = [
                {
                    "category": i.category,
                    "severity": i.severity,
                    "domain": i.domain,
                    "description": i.description,
                    "suggestion": i.suggestion,
                }
                for i in report.issues[:25]
            ]
            return {
                "status": "ok",
                "action": "audit",
                "total_chunks": report.total_chunks,
                "total_domains": report.total_domains,
                "health_score": round(report.health_score, 3),
                "summary": report.summary,
                "issue_count": len(report.issues),
                "issues": issues,
                "ms": round((time.perf_counter() - t) * 1000),
            }

        if action == "rebuild_centroids":
            col = vs._collection
            total = col.count()
            sums: dict[str, np.ndarray] = {}
            counts: dict[str, int] = {}
            offset = 0
            batch_size = 2000
            while offset < total:
                batch = col.get(offset=offset, limit=batch_size, include=["embeddings", "metadatas"])
                ids = batch.get("ids") or []
                if not ids:
                    break
                embs = batch.get("embeddings")
                metas = batch.get("metadatas") or []
                for idx in range(len(ids)):
                    meta = metas[idx] if idx < len(metas) and isinstance(metas[idx], dict) else {}
                    dom = str(meta.get("domain") or "GENERAL")
                    vec = np.asarray(embs[idx], dtype=np.float32)
                    if dom not in sums:
                        sums[dom] = vec.copy()
                        counts[dom] = 1
                    else:
                        sums[dom] += vec
                        counts[dom] += 1
                offset += len(ids)

            centroids_out: dict[str, dict] = {}
            dr = DomainRegistry.instance()
            for dom, vec_sum in sorted(sums.items(), key=lambda kv: -counts[kv[0]]):
                norm_v = float(np.linalg.norm(vec_sum))
                unit = (vec_sum / norm_v) if norm_v > 1e-12 else vec_sum
                c_list = [round(float(x), 6) for x in unit.tolist()]
                centroids_out[dom] = {"centroid": c_list, "count": counts[dom]}
                dr.register_from_centroid(dom, c_list, count=counts[dom])
            dr._save()
            centroids_path.parent.mkdir(parents=True, exist_ok=True)
            centroids_path.write_text(
                json.dumps(centroids_out, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            ec._state["last_centroid_domains"] = list(centroids_out.keys())
            ec._state["chunk_totals"] = dict(counts)
            ec._save_state()
            return {
                "status": "ok",
                "action": "rebuild_centroids",
                "total_chunks": total,
                "domains_updated": len(centroids_out),
                "domain_counts": dict(sorted(counts.items(), key=lambda kv: -kv[1])),
                "ms": round((time.perf_counter() - t) * 1000),
            }

        # action == "trigger"
        target_domain = (p.get("domain") or "").strip()
        events: list[dict] = []
        if target_domain:
            cnt = vs.count_by_domain(target_domain)
            events.extend(ec.after_ingest(target_domain, cnt))
        else:
            for dom, cnt in _all_domain_counts().items():
                events.extend(ec.after_ingest(dom, cnt))
        if p.get("include_e5"):
            e5 = ec.check_e5()
            if e5:
                events.append(e5)
        return {
            "status": "ok",
            "action": "trigger",
            "events": events,
            "ms": round((time.perf_counter() - t) * 1000),
        }
    finally:
        LOCK.release()


# ── HTTP ─────────────────────────────────────────────────────────────────────

class H(BaseHTTPRequestHandler):
    def _send(self, code: int, obj: dict) -> None:
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send(200, {
                "ready": STATE["ready"],
                "pid": os.getpid(),
                "warm_s": STATE["warm_s"],
                "requests": STATE["requests"],
                "entries": STATE["entries"],
                "relay_sessions": RELAY.active_count(),
                "relay_waiting": RELAY.waiting_count(),
                "model": STATE["model"],
                "endpoints": ["/health", "/pre_llm_call", "/query", "/solidify", "/flywheel", "/relay"],
                "error": STATE["error"],
            })
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        STATE["last"] = time.monotonic()
        if self.path not in ("/pre_llm_call", "/query", "/solidify", "/flywheel", "/relay"):
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return self._send(400, {"error": "bad request"})
        t = time.perf_counter()
        if self.path == "/relay":
            try:
                out = handle_relay(payload)
            except Exception as e:  # noqa: BLE001
                out = {"status": "error", "error": f"{type(e).__name__}: {e}"}
                log(f"relay error: {e}")
            STATE["requests"] += 1
            total = round((time.perf_counter() - t) * 1000)
            log(f"relay {total}ms action={payload.get('action', 'peers')} status={out.get('status')}")
            return self._send(200, out)
        if self.path == "/query":
            try:
                out = handle_query(payload)
            except Exception as e:  # noqa: BLE001
                out = {"query": "", "count": 0, "results": [], "error": f"{type(e).__name__}: {e}"}
                log(f"query error: {e}")
            STATE["requests"] += 1
            total = round((time.perf_counter() - t) * 1000)
            log(f"query {total}ms count={out.get('count', 0)} err={out.get('error')}")
            return self._send(200, out)
        if self.path == "/solidify":
            try:
                out = handle_solidify(payload)
            except Exception as e:  # noqa: BLE001
                out = {"status": "error", "error": f"{type(e).__name__}: {e}"}
                log(f"solidify error: {e}")
            STATE["requests"] += 1
            total = round((time.perf_counter() - t) * 1000)
            log(f"solidify {total}ms status={out.get('status')} added={out.get('entries_added', 0)}")
            return self._send(200, out)
        if self.path == "/flywheel":
            try:
                out = handle_flywheel(payload)
            except Exception as e:  # noqa: BLE001
                out = {"status": "error", "error": f"{type(e).__name__}: {e}"}
                log(f"flywheel error: {e}")
            STATE["requests"] += 1
            total = round((time.perf_counter() - t) * 1000)
            log(f"flywheel {total}ms action={payload.get('action', 'status')} status={out.get('status')}")
            return self._send(200, out)
        try:
            out = pre_llm_call(payload)
        except Exception as e:  # noqa: BLE001
            out = {"context": None, "skipped": f"error:{type(e).__name__}"}
            log(f"pre_llm_call error: {e}")
        STATE["requests"] += 1
        total = round((time.perf_counter() - t) * 1000)
        out.setdefault("ms", {})["total"] = total
        log(f"pre_llm_call {total}ms {out.get('ms')} skipped={out.get('skipped')} ctx={len(out.get('context') or '')}ch")
        self._send(200, out)

    def log_message(self, *a) -> None:
        pass


def _idle_watchdog() -> None:
    while True:
        time.sleep(30)
        if RELAY.waiting_count() > 0:
            # A host is parked on a wake listener: exiting would drop every relay session.
            STATE["last"] = time.monotonic()
            continue
        if time.monotonic() - STATE["last"] >= float(CFG["idle_exit_s"]):
            log("idle timeout, exiting")
            for f in ("port", "pid"):
                (HOME / f).unlink(missing_ok=True)
            os._exit(0)


class _ExclusiveServer(ThreadingHTTPServer):
    """Single-instance guarantee. Python's default SO_REUSEADDR lets a *second process bind the
    same port on Windows* (opposite of POSIX), which silently produced two sidecars sharing one
    Chroma store. Refuse the bind instead; the loser exits in main()."""
    allow_reuse_address = False

    def server_bind(self) -> None:
        if os.name == "nt":
            import socket
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main() -> None:
    try:
        srv = _ExclusiveServer(("127.0.0.1", int(CFG["port"])), H)
    except OSError:
        log("port busy — another sidecar owns it, exiting")
        sys.exit(0)
    (HOME / "port").write_text(str(srv.server_address[1]), encoding="utf-8")
    (HOME / "pid").write_text(str(os.getpid()), encoding="utf-8")
    log(f"sidecar pid={os.getpid()} port={srv.server_address[1]} py={sys.version.split()[0]}")
    threading.Thread(target=warm, daemon=True, name="warm").start()
    threading.Thread(target=_idle_watchdog, daemon=True, name="idle").start()
    try:
        srv.serve_forever()
    finally:
        for f in ("port", "pid"):
            (HOME / f).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
