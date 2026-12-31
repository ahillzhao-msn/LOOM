"""VectorStore scores are cosine similarities, whatever space the collection uses."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from loom.knowledge.rag import vector_store as v

DOCS = {"same": [1.0, 0.0], "close": [0.8, 0.6], "unrelated": [0.0, 1.0]}


def _store(space, tmp_path, monkeypatch):
    import chromadb
    from chromadb.config import Settings

    path = tmp_path / "chroma"
    client = chromadb.PersistentClient(path=str(path), settings=Settings(anonymized_telemetry=False))
    if space:
        client.create_collection("scores", configuration={"hnsw": {"space": space}})
    monkeypatch.setattr(v.VectorStore, "_shared_clients", {str(path): client})
    monkeypatch.setattr(v, "get_config", lambda: SimpleNamespace(
        chroma_path=path, chroma_collection="scores", embedding_dim=2, top_k_default=5))
    monkeypatch.setattr(v, "embed_texts", lambda texts: [DOCS[t] for t in texts])

    return v.VectorStore()


@pytest.mark.parametrize("space", [None, "l2", "cosine"])
def test_score_is_cosine_similarity(space, tmp_path, monkeypatch):
    store = _store(space, tmp_path, monkeypatch)
    store.add(list(DOCS), [{"domain": "TEST"}] * len(DOCS))

    hits = store.search("query", embedding=[1.0, 0.0])
    assert [h["content"] for h in hits] == ["same", "close", "unrelated"]
    assert [h["score"] for h in hits] == pytest.approx([1.0, 0.8, 0.0], abs=1e-5)


@pytest.mark.parametrize("space", ["l2", "cosine"])
def test_search_finds_rows_the_index_cannot_reach(space, tmp_path, monkeypatch):
    """Copies of one text can split the HNSW graph; the other documents must still be found."""
    store = _store(space, tmp_path, monkeypatch)
    copies = store.add(["same"] * 300, [{"domain": "COPIES"}] * 300)
    store.add(["close", "unrelated"], [{"domain": "TEST"}] * 2)

    # The split depends on chance while the graph is built, so it is simulated here.
    real = store._collection

    class SplitIndex:
        def __getattr__(self, name):
            return getattr(real, name)

        def query(self, n_results, where=None, **kwargs):
            return real.query(n_results=min(n_results, 200), where={"domain": "COPIES"}, **kwargs)

    store._collection = SplitIndex()
    hits = store.search("query", embedding=[1.0, 0.0])
    assert [h["content"] for h in hits] == ["same", "close", "unrelated"]
    assert [h["score"] for h in hits] == pytest.approx([1.0, 0.8, 0.0], abs=1e-5)
    assert hits[0]["id"] in copies

    # A larger collection keeps the index's answer instead of reading every row.
    monkeypatch.setattr(v, "_SCAN_LIMIT", 100)
    assert [h["content"] for h in store.search("query", embedding=[1.0, 0.0])] == ["same"]
