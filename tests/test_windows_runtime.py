"""Regression tests for running LOOM and its sidecar on a stock Windows PC."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from loom.plugins.cli import main as plugins_main

ROOT = Path(__file__).resolve().parent.parent


def _run(code: str, tmp_path: Path, *flags: str) -> str:
    """Run code in a fresh interpreter whose home directory is tmp_path."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    env.update({
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "LOOM_DATA_DIR": str(tmp_path / "data"),
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONIOENCODING": "utf-8",
    })
    proc = subprocess.run(
        [sys.executable, *flags, "-c", code], env=env, cwd=tmp_path, check=False,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, f"exit {proc.returncode}\n{proc.stderr[-3000:]}"
    return proc.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Windows C++ runtime")
def test_chroma_write_does_not_crash_the_process(tmp_path):
    out = _run(
        "import loom\n"
        "from loom import _msvc\n"
        "from loom.knowledge.rag import vector_store as v\n"
        "v.embed_texts = lambda texts: [[1.0] + [0.0] * 383 for _ in texts]\n"
        "store = v.VectorStore()\n"
        "store.add(['hello'], [{'domain': 'TEST'}])\n"
        "print(_msvc.runtime_version() >= _msvc.MIN_VERSION, store._collection.count())\n",
        tmp_path,
    )
    assert out.split() == ["True", "1"]


def test_old_msvc_runtime_is_a_readable_error(monkeypatch):
    from loom import _msvc

    monkeypatch.setattr(_msvc, "runtime_version", lambda: (14, 29))
    _msvc.require.cache_clear()
    with pytest.raises(RuntimeError, match="14.29 is too old"):
        _msvc.require()
    monkeypatch.setattr(_msvc, "runtime_version", lambda: None)
    _msvc.require()
    _msvc.require.cache_clear()


def test_audit_log_and_config_do_not_use_the_locale_encoding(tmp_path):
    """Python reports every text file LOOM opens without an explicit encoding."""
    config = tmp_path / ".loom" / "loom.yaml"
    config.parent.mkdir()
    config.write_text("# 知識庫\nchroma:\n  collection: test_utf8\n", encoding="utf-8")
    out = _run(
        "import warnings\n"
        "warnings.filterwarnings('error', category=EncodingWarning, module=r'loom(\\.|$)')\n"
        "from loom.analyzer.knowledge_audit import KbAuditor\n"
        "from loom.config import get_config\n"
        "from loom.knowledge.flywheel_events import EventChecker\n"
        "from loom.knowledge.rag.vector_store import VectorStore\n"
        "store = VectorStore()\n"
        "KbAuditor(store=store).audit()\n"
        "EventChecker(store, None)._save_state()\n"
        "EventChecker(store, None)\n"
        "print(get_config().chroma_collection)\n",
        tmp_path, "-X", "warn_default_encoding",
    )
    assert out.split()[-1] == "test_utf8"
    logs = list((tmp_path / "data" / "kb_audit_logs").glob("*.jsonl"))
    assert len(logs) == 1
    assert json.loads(logs[0].read_text(encoding="utf-8"))["summary"]


def test_sidecar_serves_without_yicenet(tmp_path):
    """YiCeNet is optional: warm-up must succeed and turns must not log attend errors."""
    code = f"""
import json, runpy, sys, types

class Model:
    def encode(self, *a, **k): return [[0.0]]
class Store:
    _collection = types.SimpleNamespace(count=lambda: 0)

def fake(name, **attrs):
    mod = types.ModuleType(name)
    mod.__path__ = []
    vars(mod).update(attrs)
    sys.modules[name] = mod

for pkg in ("loom", "loom.tools", "loom.knowledge", "loom.knowledge.rag", "loom.analyzer"):
    fake(pkg)
fake("loom.tools.hermes_tools", loom_recommend=lambda q: json.dumps({{"inject_text": "context for " + q}}))
fake("loom.knowledge.rag.embedding", get_model=lambda _m=Model(): _m)
fake("loom.knowledge.rag.vector_store", VectorStore=Store)
fake("loom.knowledge.rag.rag_engine", RAGEngine=lambda vs: None)
fake("loom.analyzer.solidifier", solidify=lambda **k: {{}})
fake("loom.config", get_config=lambda: types.SimpleNamespace(embedding_model="test"))
sys.modules["yicenet"] = None

stdout = sys.stdout
ns = runpy.run_path({str(ROOT / "integrations" / "sidecar" / "server.py")!r}, run_name="sidecar")
ns["warm"]()
turn = ns["pre_llm_call"]({{"user_message": "hello", "session_id": "s1"}})
print(json.dumps([ns["STATE"]["ready"], ns["STATE"]["error"], turn["context"]]), file=stdout)
"""
    ready, error, context = json.loads(_run(code, tmp_path))
    assert (ready, error, context) == (True, None, "context for hello")
    log = (tmp_path / ".loom" / "sidecar" / "sidecar.log").read_text(encoding="utf-8")
    assert "YiCeNet unavailable" in log
    assert "attend failed" not in log


def test_install_dry_run_leaves_the_sidecar_alone(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    server = tmp_path / ".loom" / "sidecar" / "server.py"
    server.parent.mkdir(parents=True)
    server.write_text("# local\n", encoding="utf-8")

    assert plugins_main(["install", "--platform", "claude-code", "--dry-run"]) == 0

    assert str(server) in json.loads(capsys.readouterr().out)["sidecar_synced"]
    assert server.read_text(encoding="utf-8") == "# local\n"
    assert [p.name for p in server.parent.iterdir()] == ["server.py"]
    assert not (tmp_path / ".claude").exists()
