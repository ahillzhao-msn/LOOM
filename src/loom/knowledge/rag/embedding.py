"""嵌入模块 — 默认 ONNX Runtime 后端（无 torch），回退 sentence-transformers。

设计目标：每轮 pre_llm_call 的热路径要快、冷启动要轻。
  * 模型目录含 onnx/model_int8.onnx（或 model.onnx）→ onnxruntime + tokenizers（约 0.3s 导入，不导入 torch）
  * 否则回退 sentence-transformers（保持对旧配置如 BAAI/bge-small-en-v1.5 的兼容）
  * 模型名含 "e5" 时自动加 "query: " / "passage: " 前缀；向量均 L2 归一化
  * 完全离线：配置为本地目录，且强制 HF_HUB_OFFLINE=1，不访问 huggingface.co

接口：get_model().encode(texts, ...) 与 sentence-transformers 兼容（默认按"查询"前缀处理，对称任务适用）；
      embed_texts = 文档侧（passage）；embed_query = 查询侧（query）。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np

from loom.config import get_config

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

_model: Any = None


class OnnxEmbedder:
    """mean-pooling + L2 归一化的 ONNX 句向量模型。接口兼容 SentenceTransformer.encode。"""

    def __init__(self, model_dir: Path, onnx_file: Path, e5_prefix: bool, threads: int):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self._sess = ort.InferenceSession(str(onnx_file), so, providers=["CPUExecutionProvider"])
        self._input_names = {i.name for i in self._sess.get_inputs()}
        self._tok = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        self._tok.enable_truncation(max_length=512)
        pad_id = self._tok.token_to_id("<pad>")
        self._tok.enable_padding(pad_id=pad_id if pad_id is not None else 0, pad_token="<pad>")
        self.e5_prefix = e5_prefix
        self.dim = int(self._sess.get_outputs()[0].shape[-1])

    def _run(self, texts: list[str]) -> np.ndarray:
        enc = self._tok.encode_batch(texts)
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self._input_names:
            feed["token_type_ids"] = np.zeros_like(ids)
        hidden = self._sess.run(None, feed)[0]
        m = mask[..., None].astype(np.float32)
        pooled = (hidden * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-9, None)
        return pooled / np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12, None)

    def encode(self, texts, batch_size: int = 32, show_progress_bar: bool = False,
               normalize_embeddings: bool = True, prefix: str | None = None, **_: Any) -> np.ndarray:
        single = isinstance(texts, str)
        texts = [texts] if single else list(texts)
        if prefix is None:
            prefix = "query: " if self.e5_prefix else ""
        texts = [prefix + t for t in texts]
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))   # 同长度成批，减少 padding
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for s in range(0, len(order), batch_size):
            idx = order[s:s + batch_size]
            out[idx] = self._run([texts[i] for i in idx])
        return out[0] if single else out


def _resolve_local(name: str) -> Path | None:
    p = Path(name).expanduser()
    return p if p.is_dir() else None


def get_model() -> Any:
    """返回嵌入模型单例（首次调用加载）。"""
    global _model
    if _model is not None:
        return _model
    cfg = get_config()
    name = cfg.embedding_model
    local = _resolve_local(name)
    if local is not None:
        for fn in ("model_int8.onnx", "model.onnx"):
            f = local / "onnx" / fn
            if f.exists():
                _model = OnnxEmbedder(local, f, e5_prefix="e5" in local.name.lower(),
                                      threads=int(os.environ.get("LOOM_EMBED_THREADS", "4")))
                return _model
    from sentence_transformers import SentenceTransformer  # 回退：导入 torch

    _model = SentenceTransformer(str(local) if local else name)
    try:
        import torch
        if torch.cuda.is_available():
            _model = _model.to("cuda")
    except ImportError:
        pass
    return _model


def _is_prefixed(model: Any) -> bool:
    return bool(getattr(model, "e5_prefix", False))


def embed_texts(texts: list[str]) -> list[list[float]]:
    """文档侧嵌入（e5 加 "passage: "）。"""
    model = get_model()
    if isinstance(model, OnnxEmbedder):
        return model.encode(texts, prefix="passage: " if _is_prefixed(model) else "").tolist()
    return model.encode(texts, show_progress_bar=False).tolist()


def embed_query(text: str) -> list[float]:
    """查询侧嵌入（e5 加 "query: "）。"""
    model = get_model()
    if isinstance(model, OnnxEmbedder):
        return model.encode([text])[0].tolist()
    return model.encode([text], show_progress_bar=False)[0].tolist()
