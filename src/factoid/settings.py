"""Project-wide settings: models, store, search, and budgets.

A project subclasses `Settings` in its `settings.py`. Because it is Python, a project can compute its settings.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

from .models import Model

__all__ = ["DEFAULT_MODELS", "Settings"]

DEFAULT_MODELS: dict[str, Model] = {
    "choose": Model("typesafe/jev-1.14.0"),
    "generate": Model("fireworks/glm-5p3-flash", reasoning_effort="low"),
    "embed": Model("fireworks/qwen3-embedding-8b"),
}


class Settings:
    """Defaults for a project. Override any attribute on a subclass."""

    #: Where data lives. Relative paths are relative to the project folder.
    data_dir: ClassVar[str] = ".factoid"
    #: The model for each workload: choose, generate, embed, and (optional) rerank. A generation step can have its
    #: own model (situate, extract, repair, or discover); a step without one uses generate.
    models: ClassVar[dict[str, Model]] = DEFAULT_MODELS
    #: The system of record: `Sqlite(path)` or `Postgres()` from `factoid.stores`. `None` means `.factoid/store.db`
    #: under `data_dir`. A run given its own data folder (an eval, or `--data-dir`) uses a SQLite file there.
    store: ClassVar[Any] = None
    #: The search backend. `None` means the built-in local index in the project's SQLite store.
    search: ClassVar[Any] = None
    #: How many hybrid matches search weighs for freshness and hands to the reranker. A fact that names a document
    #: only by a short name ("the Financing Agreement as amended") can rank below many sibling facts that name it
    #: in full, so the pool is wider than the results.
    search_candidates: ClassVar[int] = 150
    #: How many model calls run at once.
    concurrency: ClassVar[int] = 8
    #: Reuse stored responses for identical model requests.
    replay: ClassVar[bool] = True
    #: What `.factoid/calls.db` keeps of each model call: "full" (requests and responses, so identical calls replay,
    #: with embedding vectors packed as binary float32), "metadata" (model, step, and tokens, with no document text;
    #: nothing replays), "none", a per-workload dict (such as `{"embed": "metadata"}`), or a `CallLog` subclass or
    #: instance.
    call_log: ClassVar[Any] = "full"
    #: Keep each document's text in the store. False keeps no document, chunk, revision, or quote text: offsets, a
    #: hash of each quote, vectors, facts, and entities stay, and `Document.fetch_text` can supply the text on a read.
    #: A change applies to documents saved after it.
    keep_document_text: ClassVar[bool] = True
    #: How many times one model call is tried. Rate limits during a big eval can last minutes, so the default is
    #: generous; an app that answers people may want 3.
    model_attempts: ClassVar[int] = 12
    #: Seconds to wait for one response to arrive.
    model_timeout: ClassVar[float] = 180.0
    #: Seconds one call may take in all, tries and waits included. `None` means no limit beyond the tries.
    model_deadline: ClassVar[float | None] = None
    #: Where facts go for other systems, by name: `Parquet` and `Turbopuffer` from `factoid.exports`. `factoid export`
    #: sends each one what changed since its last export.
    exports: ClassVar[dict[str, Any]] = {}
    #: Run every export after each `factoid ingest`. A failed export then warns, and the next one catches up.
    export_after_ingest: ClassVar[bool] = False

    @classmethod
    def data_path(cls, project_root: Path) -> Path:
        path = Path(cls.data_dir)
        return path if path.is_absolute() else project_root / path

    @classmethod
    def all_models(cls) -> dict[str, Model]:
        merged = dict(DEFAULT_MODELS)
        merged.update(cls.models)
        return merged
