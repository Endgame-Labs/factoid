"""Embeddings on this machine: a model named `local/<model>`, such as `local/BAAI/bge-small-en-v1.5`, runs with
fastembed (ONNX, on the CPU), with no key and no network after its first download. Install it with
`pip install "factoid[local]"`.
"""

from __future__ import annotations

import threading
from typing import Any

__all__ = ["embed", "installed"]

_models: dict[str, Any] = {}
_lock = threading.Lock()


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
