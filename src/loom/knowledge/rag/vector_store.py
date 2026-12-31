"""
向量存储模块 — Chroma 封装。

提供增/删/查/统计接口。全部操作走 embedding 模型。
"""
from __future__ import annotations

import hashlib
import uuid
from typing import Any

import numpy as np

from loom import _msvc
from loom.config import get_config
from loom.knowledge.rag.embedding import embed_query, embed_texts

# Rows per Chroma get(); an unbounded get() exceeds SQLite's variable limit.
_PAGE = 5000
# Candidate windows search() opens, in order, to get past duplicated content.
_WIDE_WINDOWS = (256, 4096, 8192)
# Largest result set search() compares row by row when the index misses rows.
_SCAN_LIMIT = 8192


class VectorStore:
    """Chroma 持久化向量存储封装。多实例安全（共享单个 Chroma 客户端）。"""

    _shared_clients: dict[str, Any] = {}

    def __init__(self) -> None:
        cfg = get_config()
        chroma_path = str(cfg.chroma_path)
        if chroma_path not in self._shared_clients:
            import chromadb  # deferred: expensive import
            from chromadb.config import Settings as ChromaSettings

            self._shared_clients[chroma_path] = chromadb.PersistentClient(
                path=chroma_path,
                settings=ChromaSettings(anonymized_telemetry=False),
            )
        self._client = self._shared_clients[chroma_path]
        self._collection = self._client.get_or_create_collection(
            name=cfg.chroma_collection
        )
        # Chroma's default space is squared L2, which is 2 * (1 - cosine) for the
        # normalised vectors LOOM stores; in the cosine space it is 1 - cosine.
        hnsw = self._collection.configuration.get("hnsw") or {}
        self._distance_scale = 0.5 if hnsw.get("space", "l2") == "l2" else 1.0
        self._dim = cfg.embedding_dim
        self._config = cfg

    # ── 写入 ──────────────────────────────────────────────

    def add(self, texts: list[str], metadatas: list[dict[str, Any]],
            ids: list[str] | None = None) -> list[str]:
        """添加文档（自动嵌入）。返回 IDs。"""
        if ids is None:
            ids = [str(uuid.uuid4()) for _ in texts]
        embeddings = embed_texts(texts)
        _msvc.require()
        self._collection.add(
            ids=ids,
            embeddings=embeddings,
            documents=texts,
            metadatas=metadatas,
        )
        return ids

    def delete(self, ids: list[str]) -> None:
        """按 ID 删除文档。"""
        self._collection.delete(ids=ids)

    # ── 查询 ──────────────────────────────────────────────

    def search(self, query: str, top_k: int | None = None,
               where: dict[str, Any] | None = None,
               embedding: list[float] | None = None) -> list[dict]:
        """语义搜索。返回排序后的结果列表。``score`` is the cosine similarity.

        Results are unique by content (best score kept). When copies of the
        same text crowd out the first window, wider windows are scanned until
        top_k distinct documents are found or the last window is exhausted.
        Pass ``embedding`` to skip embedding ``query`` again.
        """
        cfg = get_config()
        top_k = top_k or cfg.top_k_default
        query_emb = embedding or embed_query(query)
        first = top_k * 4
        res = self._collection.query(
            query_embeddings=[query_emb], n_results=first, where=where,
        )
        ids = res["ids"][0] if res["ids"] else []
        if not ids:
            return []
        out = self._unique(ids, res["documents"][0], res["metadatas"][0],
                           res["distances"][0], top_k)
        if len(out) >= top_k or len(ids) < first:
            return out

        for window in _WIDE_WINDOWS:
            # Distances only: loading thousands of documents dominates latency,
            # and copies of one text share (near-)identical distances.
            res = self._collection.query(
                query_embeddings=[query_emb], n_results=window, where=where,
                include=["distances"],
            )
            ids = res["ids"][0]
            reps: dict[float, str] = {}
            for doc_id, distance in zip(ids, res["distances"][0]):
                reps.setdefault(round(distance, 5), doc_id)
            picked = list(reps.items())[:top_k * 8]
            rows = self._collection.get(ids=[doc_id for _, doc_id in picked],
                                        include=["documents", "metadatas"])
            by_id = {doc_id: (doc, meta) for doc_id, doc, meta in
                     zip(rows["ids"], rows["documents"], rows["metadatas"])}
            out = self._unique(
                [doc_id for _, doc_id in picked],
                [by_id[doc_id][0] for _, doc_id in picked],
                [by_id[doc_id][1] for _, doc_id in picked],
                [distance for distance, _ in picked],
                top_k,
            )
            if len(out) >= top_k or len(ids) < window:
                break

        if len(out) < top_k and len(ids) < window:
            # Either there are no more rows, or the index cannot reach them: many
            # copies of one vector can split Chroma's HNSW graph into parts.
            stored = len(self._get_paged(where, limit=_SCAN_LIMIT + 1, include=[])["ids"])
            if len(ids) < stored <= _SCAN_LIMIT:
                return self._scan(query_emb, where, top_k)
        return out

    def _scan(self, query_emb: list[float], where: dict[str, Any] | None, top_k: int) -> list[dict]:
        """Exact search: compares the query with every matching row."""
        rows = self._get_paged(where, include=["embeddings", "documents", "metadatas"])
        similarity = np.asarray(rows["embeddings"]) @ np.asarray(query_emb)
        order = np.argsort(-similarity, kind="stable")
        return self._unique(*([rows[key][i] for i in order] for key in ("ids", "documents", "metadatas")),
                            (1.0 - similarity[order]) / self._distance_scale, top_k)

    def _unique(self, ids, documents, metadatas, distances, top_k: int) -> list[dict]:
        """First (closest) hit per content hash, at most top_k."""
        out: list[dict] = []
        seen: set[bytes] = set()
        for doc_id, content, metadata, distance in zip(ids, documents,
                                                       metadatas, distances):
            content = content or ""
            digest = hashlib.sha1(content.encode("utf-8", "replace")).digest()
            if digest in seen:
                continue
            seen.add(digest)
            out.append({"id": doc_id, "content": content,
                        "metadata": metadata or {},
                        "score": 1.0 - distance * self._distance_scale})
            if len(out) == top_k:
                break
        return out

    # ── 统计 ──────────────────────────────────────────────

    def count(self) -> int:
        """总条目数。"""
        return self._collection.count()

    def count_by_domain(self, domain: str) -> int:
        """按域名统计条目数。"""
        return len(self._get_paged({"domain": domain}, include=[])["ids"])

    def get_all(self, limit: int = 10_000) -> dict:
        """批量读取（用于打包/导出）。"""
        return self._get_paged(None, limit=limit)

    def get_by_domain(self, domain: str, limit: int = 10_000) -> dict:
        """按域批量读取。"""
        return self._get_paged({"domain": domain}, limit=limit)

    def _get_paged(self, where: dict[str, Any] | None, limit: int | None = None,
                   include: list[str] | None = None) -> dict:
        """collection.get() in pages; returns the merged ids and included fields."""
        include = ["documents", "metadatas"] if include is None else include
        merged: dict[str, list] = {key: [] for key in ["ids", *include]}
        while limit is None or len(merged["ids"]) < limit:
            size = _PAGE if limit is None else min(_PAGE, limit - len(merged["ids"]))
            page = self._collection.get(where=where, limit=size,
                                        offset=len(merged["ids"]), include=include)
            for key, values in merged.items():
                values.extend(page[key])
            if len(page["ids"]) < size:
                break
        return merged

    # ── 领域列表 ──────────────────────────────────────────

    def list_domains(self) -> list[str]:
        """返回所有已知域名（分頁掃描，避免 SQLite 變量上限）。"""
        metas = self._get_paged(None, include=["metadatas"])["metadatas"]
        return sorted({m["domain"] for m in metas
                       if m and isinstance(m.get("domain"), str)})
