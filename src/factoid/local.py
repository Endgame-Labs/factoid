"""Embeddings and NLI on this machine: a model named `local/<model>`, such as `local/BAAI/bge-small-en-v1.5` for
embeddings or `local/Xenova/nli-deberta-v3-base` for NLI entailment, runs with ONNX on the CPU, with no key and no
network after its first download. Install it with `pip install "factoid[local]"`.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import numpy as np

__all__ = ["embed", "installed", "nli"]

_models: dict[str, Any] = {}
_nli_models: dict[str, tuple[Any, Any, dict[str, int], set[str]]] = {}
_lock = threading.Lock()

_ONNX_CANDIDATES = (
    "onnx/model_quantized.onnx",
    "onnx/model.onnx",
    "model_quantized.onnx",
    "model.onnx",
)


def installed() -> bool:
    try:
        import fastembed  # noqa: F401
    except ImportError:
        return False
    return True


def _model(name: str) -> Any:
    with _lock:
        if name not in _models:
            try:
                from fastembed import TextEmbedding
            except ImportError:
                raise RuntimeError(f"local/{name} needs fastembed: pip install \"factoid[local]\"") from None
            _models[name] = TextEmbedding(model_name=name)
        return _models[name]


def embed(name: str, texts: list[str]) -> list[list[float]]:
    """One vector per text, in order."""
    model = _model(name)
    with _lock:  # one ONNX session, shared: it uses every core already
        return [[float(x) for x in vector] for vector in model.embed(texts)]


def _nli_model(name: str) -> tuple[Any, Any, dict[str, int], set[str]]:
    with _lock:
        if name not in _nli_models:
            try:
                import onnxruntime as ort
                from huggingface_hub import hf_hub_download
                from tokenizers import Tokenizer
            except ImportError:
                raise RuntimeError(f'local/{name} needs factoid[local]: pip install "factoid[local]"') from None
            cfg = json.loads(Path(hf_hub_download(name, "config.json")).read_text())
            tok = Tokenizer.from_file(hf_hub_download(name, "tokenizer.json"))
            tok.enable_truncation(max_length=min(int(cfg.get("max_position_embeddings", 512)), 512))
            onnx_path = None
            last_err: Exception | None = None
            for candidate in _ONNX_CANDIDATES:
                try:
                    onnx_path = hf_hub_download(name, candidate)
                    break
                except Exception as err:
                    last_err = err
            if onnx_path is None:
                raise RuntimeError(f"local/{name}: could not find an ONNX model file ({last_err})") from last_err
            session = ort.InferenceSession(onnx_path, providers=["CPUExecutionProvider"])
            id2label = {int(k): str(v).lower() for k, v in cfg.get("id2label", {}).items()}
            labels: dict[str, int] = {}
            for idx, lbl in id2label.items():
                if "entail" in lbl and "not" not in lbl:
                    labels["entailment"] = idx
                elif "contra" in lbl:
                    labels["contradiction"] = idx
                elif "neutr" in lbl:
                    labels["neutral"] = idx
            if "entailment" not in labels:
                raise RuntimeError(f"local/{name}: config.json id2label has no entailment class: {id2label}")
            input_names = {inp.name for inp in session.get_inputs()}
            _nli_models[name] = (session, tok, labels, input_names)
        return _nli_models[name]


def nli(name: str, premise: str, hypothesis: str) -> dict[str, float]:
    """Entailment, neutral, and contradiction probabilities for `(premise, hypothesis)`."""
    session, tok, labels, input_names = _nli_model(name)
    with _lock:
        enc = tok.encode(premise, hypothesis)
        feed: dict[str, Any] = {"input_ids": np.array([enc.ids], dtype=np.int64)}
        if "attention_mask" in input_names:
            feed["attention_mask"] = np.array([enc.attention_mask], dtype=np.int64)
        if "token_type_ids" in input_names:
            feed["token_type_ids"] = np.array([enc.type_ids], dtype=np.int64)
        logits = np.asarray(session.run(None, feed)[0][0], dtype=np.float64)
    logits = logits - np.max(logits)
    probs = np.exp(logits) / np.sum(np.exp(logits))
    entail = float(probs[labels["entailment"]])
    contra = float(probs[labels["contradiction"]]) if "contradiction" in labels else 0.0
    neutral = float(probs[labels["neutral"]]) if "neutral" in labels else max(0.0, 1.0 - entail - contra)
    return {"entailment": entail, "neutral": neutral, "contradiction": contra}
