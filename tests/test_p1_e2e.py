"""P1 daemon contract, end to end: a fresh interpreter, real model, real Chroma.

Each run uses a temporary data_dir and YICENET_HOME, so no user data is read
or written. Set LOOM_TEST_YICENET_HOME to a disposable YiCeNet home with a
checkpoint to exercise the hexagram section as well.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

PROBE = r'''
import json, os, sys, time

import loom
from loom.recommend import recommend

out = {
    "loom_file": loom.__file__,
    "heavy": [m for m in ("torch", "chromadb", "sentence_transformers") if m in sys.modules],
    "env": [os.environ.get(k) for k in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "TQDM_DISABLE")],
}

from sentence_transformers import SentenceTransformer
from loom.knowledge.rag.embedding import embed_query
from loom.knowledge.rag.vector_store import VectorStore

calls = []
_encode = SentenceTransformer.encode
SentenceTransformer.encode = lambda self, *a, **k: (calls.append(1), _encode(self, *a, **k))[1]

BOILER = "Purchasing request for quotation approval: help portal navigation menu."
OTHERS = [
    "SAP purchasing: request for quotation text determination and approval workflow.",
    "SAP release strategy configuration for purchase requisitions.",
    "Vendor master data maintenance in materials management.",
    "A sourdough starter needs flour and water every day.",
]
vs = VectorStore()
vs.add([BOILER] * 300, [{"domain": "SAP_PRESS"}] * 300)
vs.add(OTHERS, [{"domain": "SAP_PM"}] * len(OTHERS))

QUERY = "purchasing request for quotation approval help navigation"
SKIP = ["session"]
hits = vs.search(QUERY, top_k=5)
out["search"] = [[h["content"], h["score"]] for h in hits]

calls.clear()
t = time.perf_counter()
rec = recommend(QUERY, filters={"exclude_sources": SKIP})
out["first_ms"] = (time.perf_counter() - t) * 1000
out["encode_computed"] = len(calls)
out["embedding_dim"] = len(rec.embedding)
out["sections"] = rec.sections
out["text"] = rec.inject()

vector = embed_query(QUERY)
calls.clear()
t = time.perf_counter()
rec = recommend(QUERY, embedding=vector, filters={"exclude_sources": SKIP})
out["warm_ms"] = (time.perf_counter() - t) * 1000
out["encode_passed"] = len(calls)

def items(**extra):
    r = recommend(QUERY, embedding=vector, filters={"exclude_sources": SKIP, **extra})
    return [[i["content"], i["score"]] for i in r.knowledge_items], r

base, _ = items()
scores = [s for _, s in base]
out["base"] = base
out["min_score"] = items(min_score=scores[1])[0]
out["margin_keep"] = items(min_margin=0.0)[0]
out["margin_drop"] = items(min_margin=scores[0] - scores[-1] + 0.01)[0]
out["hub"] = items(hub_penalty=lambda i: 10.0 if i["content"] == BOILER else 0.0)[0]
dropped, r = items(exclude_sources=["session", "rag", "wiki"])
out["excluded"] = dropped
out["max_chars_len"] = len(items(max_chars=120)[1].inject())
r = items(chain_len=2)[1]
out["chains"] = [s["chain"] for s in r.sections if s["kind"] == "hexagram"]

errors = []
for kwargs in ({"filters": {"min_scor": 1}}, {"embedding": [0.0] * 3}):
    try:
        recommend(QUERY, **kwargs)
    except ValueError as e:
        errors.append(str(e))
out["errors"] = errors

vs.add([f"bulk row {i}" for i in range(10)], [{"domain": "BULK"}] * 10)
out["counts"] = [vs.count_by_domain("SAP_PRESS"), vs.count_by_domain("BULK"),
                 vs.count_by_domain("NONE"), vs.list_domains(),
                 len(vs.get_by_domain("SAP_PRESS", limit=7)["ids"])]
out["boiler"] = BOILER
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump(out, f)
'''


@pytest.fixture(scope="module")
def probe(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("p1")
    script, result = tmp / "probe.py", tmp / "result.json"
    script.write_text(PROBE, encoding="utf-8")
    config = tmp / "loom.yaml"
    config.write_text("{}\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "TQDM_DISABLE")}
    env.update({
        "PYTHONPATH": os.pathsep.join([str(SRC), env.get("PYTHONPATH", "")]),
        "PYTHONUTF8": "1",
        "LOOM_CONFIG_FILE": str(config),
        "LOOM_DATA_DIR": str(tmp / "data"),
        "LOOM_CONTEXT_DIR": str(tmp / "context"),
        "YICENET_HOME": os.environ.get("LOOM_TEST_YICENET_HOME", str(tmp / "yicenet")),
    })
    proc = subprocess.run(
        [sys.executable, str(script), str(result)], env=env, cwd=tmp,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=600, stdin=subprocess.DEVNULL, check=False,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    data = json.loads(result.read_text(encoding="utf-8"))
    print(f"\nfirst recommend {data['first_ms']:.0f} ms, warm {data['warm_ms']:.0f} ms")
    return data


def test_entry_sets_offline_env_and_defers_heavy_imports(probe):
    assert Path(probe["loom_file"]).is_relative_to(SRC)
    assert probe["heavy"] == []
    assert probe["env"] == ["1", "1", "1"]


def test_search_is_unique_by_content_before_top_k(probe):
    """300 identical copies must occupy one slot, not the whole top_k."""
    contents = [c for c, _ in probe["search"]]
    assert len(contents) == len(set(contents)) == 5
    assert probe["boiler"] in contents


def test_one_embedding_per_turn(probe):
    assert probe["encode_computed"] == 1
    assert probe["encode_passed"] == 0
    assert probe["embedding_dim"] == 384


def test_sections_are_structured_and_rendered(probe):
    knowledge = next(s for s in probe["sections"] if s["kind"] == "knowledge")
    assert all({"source", "score", "text"} <= set(i) for i in knowledge["items"])
    assert "知識召回" in probe["text"]


def test_noise_is_not_injected(probe):
    assert "memory_hint" not in probe["text"]
    assert "查詢嵌入向量" not in probe["text"]
    assert "難度" not in probe["text"]


def test_filters(probe):
    base = probe["base"]
    assert [c for c, _ in probe["min_score"]] == [c for c, _ in base[:2]]
    assert probe["margin_keep"] == base
    assert probe["margin_drop"] == []
    assert probe["boiler"] == base[0][0]
    assert probe["hub"][-1][0] == probe["boiler"]
    assert probe["excluded"] == []
    assert probe["max_chars_len"] <= 120
    assert len(probe["errors"]) == 2


def test_chain_len(probe):
    if not probe["chains"]:
        pytest.skip("no YiCeNet checkpoint (set LOOM_TEST_YICENET_HOME)")
    assert len(probe["chains"][0]) == 2


def test_domain_counts(probe):
    assert probe["counts"] == [300, 10, 0, ["BULK", "SAP_PM", "SAP_PRESS"], 7]
