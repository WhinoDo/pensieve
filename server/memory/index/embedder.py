"""可选本地 CPU ONNX 向量编码器（零显存占用，缺失权重或依赖时静默退化）。"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any, Callable

EmbedderFn = Callable[[list[str]], list[list[float]]]

_EMBEDDER_CACHE: dict[str, tuple[Any, Any, str]] = {}
_DEFAULT_EMBEDDING_CANDIDATES: tuple[Path, ...] = (
    Path("data/models/bge-small-zh-v1.5-onnx"),
    Path.home() / "models" / "pensieve-sglang" / "bge-small-zh-v1.5-onnx",
)


def _resolve_onnx_files(path: Path) -> tuple[Path, Path] | None:
    """从目录或文件路径解析 (model.onnx, tokenizer.json)，兼容 INT8 量化文件名。"""
    if path.is_file():
        tok = path.parent / "tokenizer.json"
        if not tok.is_file():
            tok = path.parent.parent / "tokenizer.json"
        return (path, tok) if tok.is_file() else None
    if not path.is_dir():
        return None
    tok = path / "tokenizer.json"
    if not tok.is_file():
        return None
    for name in ("model_quantized.onnx", "model.onnx", "onnx/model_quantized.onnx", "onnx/model.onnx"):
        candidate = path / name
        if candidate.is_file():
            return (candidate, tok)
    return None


def probe_onnx_embedding_availability(
    model_path: str | Path | None = None,
) -> tuple[bool, str]:
    """轻量探测本地 CPU ONNX 向量模型是否就绪，避免在 capabilities 接口内同步初始化 InferenceSession。"""
    resolved = model_path or os.environ.get("PENSIEVE_EMBEDDING_MODEL_PATH")
    if resolved:
        pair = _resolve_onnx_files(Path(resolved))
    else:
        pair = None
        for default_dir in _DEFAULT_EMBEDDING_CANDIDATES:
            pair = _resolve_onnx_files(default_dir)
            if pair is not None:
                break
    if pair is None:
        return False, "none"
    model_file, tokenizer_file = pair
    cache_key = f"{model_file.resolve()}::{tokenizer_file.resolve()}"
    cached = _EMBEDDER_CACHE.get(cache_key)
    if cached is not None:
        return True, cached[2]
    has_deps = (
        importlib.util.find_spec("onnxruntime") is not None
        and importlib.util.find_spec("tokenizers") is not None
    )
    if not has_deps:
        return False, "none"
    return True, f"onnx:{model_file.parent.name}/{model_file.name}"


class OptionalOnnxEmbedder:
    """可选本地 CPU ONNX 向量编码器；缺少依赖或权重时自动静默退化，内置同路径会话缓存。"""

    def __init__(
        self,
        *,
        model_path: str | Path | None = None,
        embedder: EmbedderFn | None = None,
        model_id: str | None = None,
    ) -> None:
        self._custom_embedder = embedder
        self._session: Any = None
        self._tokenizer: Any = None
        self._available = False
        self._model_id = (model_id or "").strip() or "none"
        if embedder is not None:
            self._available = True
            # 未显式指定 model_id 时按函数对象隔离缓存命名空间，防止单测多个自定义闭包互串向量缓存
            self._model_id = (model_id or "").strip() or f"custom-embedder:{id(embedder)}"
            return
        resolved = model_path or os.environ.get("PENSIEVE_EMBEDDING_MODEL_PATH")
        if resolved:
            pair = _resolve_onnx_files(Path(resolved))
        else:
            pair = None
            for default_dir in _DEFAULT_EMBEDDING_CANDIDATES:
                pair = _resolve_onnx_files(default_dir)
                if pair is not None:
                    break
        if pair is None:
            return
        model_file, tokenizer_file = pair
        cache_key = f"{model_file.resolve()}::{tokenizer_file.resolve()}"
        cached = _EMBEDDER_CACHE.get(cache_key)
        if cached is not None:
            self._session, self._tokenizer, self._model_id = cached
            self._available = True
            return
        try:
            import onnxruntime as ort  # type: ignore[import-not-found]
            from tokenizers import Tokenizer  # type: ignore[import-not-found]

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            self._session = ort.InferenceSession(
                str(model_file),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            self._tokenizer = Tokenizer.from_file(str(tokenizer_file))
            self._tokenizer.enable_truncation(max_length=256)
            self._tokenizer.enable_padding(length=None)
            self._model_id = (model_id or "").strip() or f"onnx:{model_file.parent.name}/{model_file.name}"
            self._available = True
            _EMBEDDER_CACHE[cache_key] = (self._session, self._tokenizer, self._model_id)
        except Exception:
            # 缺少 onnxruntime/tokenizers 或模型损坏时优雅回退词法检索，绝不阻断主流程
            self._session = None
            self._tokenizer = None
            self._available = False
            self._model_id = "none"

    @property
    def available(self) -> bool:
        return self._available

    @property
    def model_id(self) -> str:
        return self._model_id

    def encode(self, texts: list[str]) -> list[list[float]] | None:
        if not self._available or not texts:
            return None
        if self._custom_embedder is not None:
            try:
                vectors = self._custom_embedder(texts)
                if len(vectors) == len(texts):
                    return vectors
            except Exception:
                return None
            return None
        if self._session is None or self._tokenizer is None:
            return None
        try:
            encodings = self._tokenizer.encode_batch(texts)
            input_ids = [enc.ids for enc in encodings]
            attention_mask = [enc.attention_mask for enc in encodings]
            input_names = {inp.name for inp in self._session.get_inputs()}
            feeds: dict[str, Any] = {}
            if "input_ids" in input_names:
                feeds["input_ids"] = input_ids
            if "attention_mask" in input_names:
                feeds["attention_mask"] = attention_mask
            if "token_type_ids" in input_names:
                feeds["token_type_ids"] = [[0] * len(ids) for ids in input_ids]
            outputs = self._session.run(None, feeds)
            if not outputs:
                return None
            first = outputs[0]
            vectors: list[list[float]] = []
            for idx, item in enumerate(first):
                if hasattr(item, "ndim") and item.ndim == 2:
                    mask = attention_mask[idx]
                    denom = max(1, sum(mask))
                    pooled = [
                        float(sum(item[t][d] * mask[t] for t in range(len(mask))) / denom)
                        for d in range(len(item[0]))
                    ]
                    vectors.append(pooled)
                else:
                    vectors.append([float(v) for v in item])
            return vectors
        except Exception:
            return None
