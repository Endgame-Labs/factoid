"""The Factoid app: classes, settings, a store, an index, and the model client, in one object.

    factoid = Factoid(settings=Settings, documents=[DealMemo], entities=[Company])
    factoid.ingest_text("Orion's lease in Austin ends in March 2027.", document_type=DealMemo)
    hits = Fact.search("Orion lease")
"""

from __future__ import annotations

import contextvars
import copy
import hashlib
import json
import re
import sys
from collections import Counter
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from .dates import format_datetime, now, parse_datetime, parse_query_datetime
from .document import Document, ProseDocument, Raw, Replacement, UnclaimedDocument, classify_raw
from .entity import Entity, join_by_name
from .fact import Fact, Mention, Quote
from .fact_evals import EvalResult
from .judge import Noul
from .models import CallLog, Meter, ModelClient
from .runtime import activates, stored_name, use
from .runtime import active as _active
from .search import Index, LocalIndex
from .settings import Settings
from .steps import SKIPPED, labelled, run_step
from .store import Store, text_hash
from .structured import StructuredDocument, header_of
from .validity import LIFETIME_RANGES

__all__ = ["Confirmed", "Contradiction", "Factoid", "IngestResult", "Rejected", "SearchHit"]

T = TypeVar("T")
R = TypeVar("R")


@dataclass
class Rejected:
    text: str
    reasons: list[str]
    scores: dict[str, Any] = field(default_factory=dict)
    document_id: str | None = None
    quotes: list[str] = field(default_factory=list)
    repairs: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Confirmed:
    """A candidate fact judged a duplicate of a stored fact."""

    text: str
    fact_id: str
    document_id: str | None = None
    confidence: float | None = None
    quotes: list[str] = field(default_factory=list)
    other_outcomes: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class IngestResult:
    document: Document
    facts: list[Fact]
    rejected: list[Rejected]
    duplicates: int = 0
    unchanged: bool = False  # the document was stored already with the same text, class, and metadata; skipped
    confirmed: list[Confirmed] = field(default_factory=list)


@dataclass
class SearchHit:
    fact: Fact
    score: float
    validity: float
    contradictions: list[Fact] = field(default_factory=list)
    contradiction_ids: list[str] = field(default_factory=list)

    def __repr__(self) -> str:
        return f"<SearchHit {self.score:.3f} {self.fact.text!r}>"


@dataclass
class Contradiction:
    """Two stored facts that cannot both be true, not yet settled. `stale` is true when either has passed its
    `valid_until`."""

    fact: Fact
    other: Fact
    at: str
    stale: bool = False


class Factoid:
    """One project's classes, settings, store, index, and models."""

    placeholder_floor = 0.5

    def __init__(
        self,
        settings: type[Settings] = Settings,
        *,
        documents: Iterable[type[Document]] | None = None,
        entities: Iterable[type[Entity]] | None = None,
        facts: Iterable[type[Fact]] | None = None,
        root: Path | str | None = None,
        project_id: str | None = None,
        in_memory: bool = False,
        replay: bool | None = None,
        data_dir: Path | str | None = None,
        calls_path: Path | str | None = None,
    ):
        self.settings = settings
        self.root = Path(root) if root else Path.cwd()
        self.project_id = project_id or self.root.name or "factoid"
        data = Path(data_dir) if data_dir else settings.data_path(self.root)
        self.data_dir = None if in_memory else data
        self.store = _store(settings.store, self.root, data, in_memory=in_memory, data_dir_given=data_dir is not None)
        log_path = Path(calls_path) if calls_path else None if in_memory else data / "calls.db"
        self.calls = _call_log(settings.call_log, log_path)
        keeps_bodies = (settings.call_log == "full" or (
            isinstance(settings.call_log, dict) and any(v == "full" for v in settings.call_log.values())))
        if not settings.keep_document_text and keeps_bodies:
            print("warning: keep_document_text is False, but call_log keeps full bodies, so .factoid/calls.db still "
                  "keeps the text of every model request. Set call_log to \"metadata\" or \"none\" to keep no document "
                  "text.", file=sys.stderr)
        self.meter = Meter()
        self.client = ModelClient(settings.all_models(), self.calls, self.meter,
                                  replay=settings.replay if replay is None else replay,
                                  timeout=settings.model_timeout, attempts=settings.model_attempts,
                                  deadline=settings.model_deadline)
        self.index: Index = settings.search or LocalIndex(None if in_memory else data / "index.db")
        getattr(self.index, "_share", lambda store: None)(self.store)  # a backend need not subclass Index
        self.document_classes = list(documents) if documents is not None else list(Document.registered())
        self.entity_classes = list(entities) if entities is not None else list(Entity.registered())
        fact_classes = list(facts) if facts is not None else list(Fact.registered())
        self.fact_classes: list[type[Fact]] = fact_classes or [Fact]
        for kind, classes in (("document", self.document_classes), ("entity", self.entity_classes),
                              ("fact", self.fact_classes)):
            named: dict[str, type] = {}
            for klass in classes:
                other = named.setdefault(stored_name(klass), klass)
                if other is not klass:
                    raise ValueError(
                        f"two {kind} classes are named {stored_name(klass)!r}: {other.__module__}.{other.__qualname__} "
                        f"and {klass.__module__}.{klass.__qualname__}. Pass this app its own list of classes, or set "
                        f"class_name on one of them.")
        self.document_entities: dict[str, dict[str, str]] = {}
        self.placeholders: set[str] = set()
        self._name_checks: dict[str, bool] = {}
        self.rejected: list[Rejected] = []
        self._duplicates: Counter[str] = Counter()
        self._confirmed: dict[str, list[Confirmed]] = {}
        self.skipped_evals: Counter[str] = Counter()  # fact evals that did not run, such as nli with no model, by note
        self._revising: dict[str, dict[str, str]] = {}  # by document: the old revision's standing fact ids by text
        # By document being revised: standing facts its earlier version confirmed, with this version's confirmations.
        self._witnessed: dict[str, dict[str, list[tuple[Fact, list[Mention]]]]] = {}
        # By document being ingested: its new facts, saved as `pending`, and the changes they make to stored facts,
        # which land together when the ingest ends (`_commit`), or never when it fails (`_roll_back`).
        self._pending: dict[str, list[Fact]] = {}
        self._later_changes: dict[str, list[Callable[[], Any]]] = {}
        self._pool = ThreadPoolExecutor(max_workers=max(1, settings.concurrency))
        use(self)

    # -- plumbing -------------------------------------------------------------------------------------------

    @property
    def store(self) -> Any:
        return self._store

    @store.setter
    def store(self, value: Any) -> None:
        """Any store the app uses keeps document text or not as the settings say, one swapped in later too."""
        value.keep_text = bool(self.settings.keep_document_text)
        self._store = value

    def ns(self, name: str) -> str:
        if isinstance(self.index, LocalIndex):
            return name
        return f"{self.project_id}-{name}"

    def active(self) -> AbstractContextManager[Factoid]:
        """Make this app the active one inside a `with` block, in this thread. Needed only with several apps in one
        process, around calls such as `Fact.get` or `Entity.find` that are not app methods."""
        return _active(self)

    def map(self, fn: Callable[[T], R], items: Iterable[T]) -> list[R]:
        return list(self.imap(fn, items))

    def imap(self, fn: Callable[[T], R], items: Iterable[T]) -> Generator[R]:
        """Like `map`, but it starts every item now and yields each result, in order, as soon as it is ready."""
        items = list(items)

        def run(item: T) -> R:
            with _active(self):
                return fn(item)

        if len(items) <= 1:
            done = [run(item) for item in items]
            return (result for result in done)
        # Pool threads do not inherit the caller's context: the active app, and the step that labels model calls.
        futures = [self._pool.submit(contextvars.copy_context().run, run, item) for item in items]

        def results() -> Generator[R]:
            try:
                for future in futures:
                    yield future.result()
            finally:
                for future in futures:
                    future.cancel()

        return results()

    def entity_class(self, name: str) -> type[Entity]:
        for klass in self.entity_classes:
            if stored_name(klass) == name:
                return klass
        return Entity  # a class this app does not list: never another project's class of the same name

    def fact_class(self, name: str) -> type[Fact]:
        for klass in self.fact_classes:
            if stored_name(klass) == name:
                return klass
        return Fact

    def document_class(self, name: str) -> type[Document]:
        for klass in self.document_classes:
            if stored_name(klass) == name or klass.__name__ == name:
                return klass
        raise KeyError(f"no document class named {name!r}")

    def close(self) -> None:
        self._pool.shutdown(wait=True)

    # -- ingest ---------------------------------------------------------------------------------------------

    @activates
    def classify(self, raw: Raw) -> tuple[type[Document] | None, dict[str, Any]]:
        """A tabular file goes to the structured class whose columns its header has, with no model call. Otherwise,
        or when several classes match equally, the decision model picks."""
        classes = [k for k in self.document_classes if k not in (Document, ProseDocument, StructuredDocument)]
        structured = [k for k in classes if issubclass(k, StructuredDocument)]
        header = header_of(raw.text) if structured else None
        if header:
            matched = [k for k in structured if k.matches_header(header)]
            if matched:
                widest = max(len(k.columns) for k in matched)
                best = [k for k in matched if len(k.columns) == widest]
                if len(best) == 1:
                    return best[0], {"header": best[0].__name__}
        return classify_raw(raw, classes, self.client.ask)

    @activates
    def ingest(self, item: Document | Raw | str | Path, *, document_type: type[Document] | None = None,
               metadata: dict[str, Any] | None = None, again: bool = False) -> IngestResult:
        """Ingest a document instance, a raw document, or a file path.

        A document stored already with the same text, class, and metadata is skipped, unless `again` is true."""
        if isinstance(item, (str, Path)) and Path(item).exists():
            path = Path(item)
            meta = dict(metadata or {})
            sidecar = path.with_name(path.name + ".meta.json")
            if sidecar.is_file():
                meta = {**json.loads(sidecar.read_text()), **meta}
            item = Raw(path.read_text(errors="replace"), meta, uri=str(path), title=meta.get("title", path.stem))
        if isinstance(item, Raw):
            klass = document_type
            if klass is None:
                klass, _ = self.classify(item)
                if klass is None:
                    if len(self.document_classes) == 0:
                        klass = ProseDocument
                    else:
                        raise UnclaimedDocument(f"no document class claims {item.uri or 'this document'}")
            item = klass(item.text, metadata=item.metadata, uri=item.uri, title=item.title)
        if not isinstance(item, Document):
            raise TypeError(f"cannot ingest {item!r}")
        if not again and self.store.has_document(item.id, item.content_hash, stored_name(type(item)),
                                                 item.metadata):
            current = self.store.fact_ids(document_id=item.id, status="current")
            facts = self.load_facts(current)
            return IngestResult(item, facts, [], 0, unchanged=True)
        # Documents can ingest in parallel threads, so rejects and duplicates are kept by document.
        before = len(self.rejected)
        self._duplicates.pop(item.id, None)
        self._confirmed.pop(item.id, None)
        self._pending[item.id], self._later_changes[item.id] = [], []
        try:
            self._drop_pending(item.id, "an earlier ingest of its document did not finish")
            self.begin_revision(item)
            facts = run_step(item, "ingest", self)
            facts = [] if facts is SKIPPED else facts
        except BaseException:
            self._roll_back(item.id)
            raise
        self._commit(item.id)
        self.finish_revision(item)
        self.store.finish_document(item.id, item.content_hash)
        rejected = [r for r in self.rejected[before:] if r.document_id == item.id]
        return IngestResult(item, facts, rejected, self._duplicates.pop(item.id, 0),
                            confirmed=self._confirmed.pop(item.id, []))

    @activates
    def ingest_text(self, text: str, *, document_type: type[Document] | None = None,
                    metadata: dict[str, Any] | None = None, uri: str | None = None,
                    title: str | None = None) -> IngestResult:
        return self.ingest(Raw(text, dict(metadata or {}), uri=uri, title=title), document_type=document_type)

    def _later(self, document_id: str | None, change: Callable[[], Any]) -> None:
        """Make a change to stored facts when the ingest of `document_id` ends, so its facts and what they change land
        together, or now when that document is not being ingested."""
        changes = self._later_changes.get(document_id or "")
        if changes is None:
            change()
        else:
            changes.append(change)

    def _commit(self, document_id: str) -> None:
        """The ingest ended: its changes to stored facts are made, in order, and each new fact still `pending` takes
        the status it was saved with, `current` or `contradicted`."""
        for change in self._later_changes.pop(document_id, []):
            change()
        pending = self._pending.pop(document_id, [])
        if not pending:
            return
        with self.store.tx():
            rows = {r["id"]: r for r in self.store.fact_rows([f.id for f in pending])}
            for fact in pending:
                if fact.id in rows and rows[fact.id]["status"] == "pending":  # a later fact may have changed it
                    self.store.set_fields(fact.id, status=fact.status)

    def _roll_back(self, document_id: str) -> None:
        """The ingest failed or was stopped: its new facts are replaced, none of their changes is made, and a document
        read again keeps its earlier facts as they were."""
        self._later_changes.pop(document_id, None)
        self._pending.pop(document_id, None)
        self._revising.pop(document_id, None)
        self._witnessed.pop(document_id, None)
        self._drop_pending(document_id, "its ingest did not finish")

    def _drop_pending(self, document_id: str, reason: str) -> None:
        for fact_id in self.store.fact_ids(document_id=document_id, status="pending"):
            self.store.replace_fact(fact_id, None, reason, _fmt(now()))

    def index_chunks(self, document: Document, chunks: list[Any]) -> None:
        if not chunks:
            return
        texts = [(f"{c.situation}\n\n" if c.situation else "") + c.text for c in chunks]
        keep = self.settings.keep_document_text  # without text, chunks are found by vector only
        if self.index.server_embeds and keep:
            self.index.upsert(self.ns("chunks"), [
                {"id": c.id, "text": t, "document_id": document.id}
                for c, t in zip(chunks, texts)
            ])
            return
        if self.index.server_embeds and self.client.models.get("embed") is None:
            raise ValueError("keep_document_text = False needs a client-side embed model in Settings.models, "
                             "because chunk text is not sent to the search index")
        vectors = self.client.embed(texts)
        self.index.upsert(self.ns("chunks"), [
            {"id": c.id, "text": t if keep else "", "vector": v, "document_id": document.id}
            for c, t, v in zip(chunks, texts, vectors)
        ])

    def process_candidates(self, document: Document, candidates: list[Fact]) -> list[Fact]:
        """Classify, validate, evaluate, repair, assess, link, resolve, and save each candidate fact."""
        if not candidates:
            return []
        classes = list(getattr(document, "fact_classes", None) or self.fact_classes)
        candidates = self.map(lambda f: self._classify_fact(f, classes), candidates)
        kept = []
        for fact in candidates:
            if fact is SKIPPED:
                continue
            problems = run_step(fact, "validate")
            if problems:
                klass = type(fact)
                if (problems == ["too long for one fact"] and klass.repair_enabled
                        and len(fact.text) <= klass.hard_max_length):
                    kept.append(fact)
                    continue
                self.rejected.append(Rejected(fact.text, [f"validate: {p}" for p in problems],
                                              document_id=document.id))
                continue
            kept.append(fact)
        vectors: list[list[float] | None] = ([None] * len(kept) if self.index.server_embeds
                                             else (self.client.embed([f.text for f in kept]) if kept else []))
        for fact, vector in zip(kept, vectors):
            fact.vector = vector
            fact.similar = self._similar_facts(fact, vector, limit=3)

        if document.id in self._revising:  # reusing old ids needs every checked fact at once
            firsts = self.map(self._first_check, kept)
            repairs = self._repair_all(kept, firsts)
            passed = [f for group in self.map(lambda n: self._after_repair(kept[n], *firsts[n], repairs[n]),
                                              range(len(kept))) for f in group]
            self.map(lambda f: run_step(f, "assess"), passed)
            self._reuse_ids(document, passed)
            checked: Any = (group for group in [passed])
        else:  # each fact is linked, resolved, and saved, in order, once it and every fact before it is checked
            checked = self._check_in_windows(kept)
        saved = []
        context = self._context_mentions(document)
        with closing(checked):  # a failure here cancels the checks not yet started
            for fact in (f for group in checked for f in group):
                run_step(fact, "link")
                _add_context(fact, context)
                if self._resolve(fact, context):
                    run_step(fact, "save")
                    saved.append(fact)
        return saved

    def _context_mentions(self, document: Document) -> list[Mention]:
        """The document's `context_entities`, linked by key, then by exact name, or created: no model call. One with
        keys joins a same-named entity only when that entity has no value for them (`join_by_name`)."""
        hook = getattr(document, "context_entities", None)
        out = []
        for given in (hook() if hook else []):
            klass = self.entity_class(given.kind) if given.kind else Entity
            keys = {k: str(v) for k, v in given.keys.items()}
            entity_id = next((found for key, value in keys.items() if (found := self.store.entity_by_key(key, value))),
                             None)
            if entity_id is None and keys:
                entity_id = join_by_name(klass, given.text, keys)
            elif entity_id is None:
                entity_id = next((r["id"] for r in self.store.entities_named(given.text)
                                  if r["name"].lower() == given.text.lower()
                                  and (klass is Entity or r["class"] == stored_name(klass))), None)
            if entity_id is None:
                kind = given.kind if klass is Entity else None
                entity_id = klass.create(given.text, kind=kind, keys=keys).id
            # the name in the document's own text is this entity, not another of the same name
            self.document_entities.setdefault(document.id, {})[" ".join(given.text.lower().split())] = entity_id
            out.append(Mention(text=given.text, kind=given.kind, role="context", entity_id=entity_id,
                               method="context", confidence=1.0, document_id=document.id))
        return out

    def _resolve(self, fact: Fact, context: list[Mention]) -> bool:
        """Run resolve and apply its answers. False when the fact is a duplicate, which confirms the stored one with
        its quotes and `context`, the document's context mentions."""
        outcome = run_step(fact, "resolve")
        outcome = [] if outcome is SKIPPED else outcome
        old = set(self._revising.get(fact.document_id or "", {}).values())
        if old:  # the document's earlier version: the decision model judges what it still states, and what changed
            # An old fact that another document also states is not this document's to replace: its answer applies.
            shared = self._quoted_elsewhere([o.id for _, o, _ in outcome if o.id in old], fact.document_id or "")
            replaced = []
            for answer, other, _ in outcome:
                if other.id not in old:
                    continue
                if answer == "duplicate" and not getattr(fact, "restated", False):
                    self._restate_by_judge(fact, other)
                elif answer != "duplicate" and other.id not in shared:
                    replaced.append(other)
            for other in replaced:
                self._revising[fact.document_id or ""] = {
                    t: i for t, i in self._revising.get(fact.document_id or "", {}).items() if i != other.id}
            fact.replaces = [o.id for o in replaced]
            outcome = [o for o in outcome if o[1].id not in old or (o[1].id in shared and o[0] != "duplicate")]
        duplicate_entry = next(((other, score) for answer, other, score in outcome if answer == "duplicate"), None)
        if duplicate_entry is not None:
            duplicate, score = duplicate_entry
            other_outcomes = [(ans, other.id) for ans, other, _ in outcome
                              if ans != "duplicate" and other.id != duplicate.id]
            self._duplicates[fact.document_id] += 1
            self._confirmed.setdefault(fact.document_id or "", []).append(Confirmed(
                text=fact.text, fact_id=duplicate.id, document_id=fact.document_id, confidence=score,
                quotes=[q.text for q in fact.quotes if q.text], other_outcomes=other_outcomes))
            self._later(fact.document_id, lambda: self._confirm_as(duplicate, fact, context, outcome, score,
                                                                   other_outcomes))
            return False
        self._later(fact.document_id, lambda: self._apply(fact, outcome))
        return True

    def _confirm_as(self, duplicate: Fact, fact: Fact, context: list[Mention],
                    outcome: list[tuple[str, Fact, float]], confidence: float | None = None,
                    other_outcomes: list[tuple[str, str]] | None = None) -> None:
        self._confirm(duplicate, fact, context, confidence=confidence, other_outcomes=other_outcomes)
        if type(fact).duplicate_applies_changes:
            self._apply_changes_as(duplicate, fact, outcome)

    def _apply(self, fact: Fact, outcome: list[tuple[str, Fact, float]]) -> None:
        """Resolve's answers for a new fact: it supersedes, ends, corrects, or contradicts each stored fact."""
        for answer, other, _ in outcome:
            step = {"supersedes": "supersede", "ends": "end", "corrects": "correct",
                    "contradicts": "contradict"}[answer]
            run_step(fact, step, other)
            if answer != "contradicts":
                self._settle_pairs(other.id, how="evidence", by=fact.id, answer=answer)

    def _apply_changes_as(self, confirmed: Fact, fact: Fact, outcome: list[tuple[str, Fact, float]]) -> None:
        """A duplicate's other changes, made by the stored fact it confirms, dated at the duplicate's date."""
        by = copy.copy(confirmed)
        by.valid_from = fact.valid_from or fact.source_datetime
        for answer, other, _ in outcome:
            step = {"supersedes": "supersede", "ends": "end", "corrects": "correct"}.get(answer)
            if step is None or other.id == confirmed.id:
                continue
            theirs = other.valid_from or other.source_datetime
            if by.valid_from is not None and theirs is not None and by.valid_from < theirs:
                continue
            run_step(by, step, other)
            self._settle_pairs(other.id, how="evidence", by=by.id, answer=answer)

    def _restate_by_judge(self, fact: Fact, other: Fact) -> None:
        document = self._revising.get(fact.document_id or "")
        if document is not None and other.id in document.values():
            fact.id, fact.restated = other.id, True
            self._revising[fact.document_id or ""] = {t: i for t, i in document.items() if i != other.id}

    def _settle_pairs(self, fact_id: str, **data: Any) -> None:
        """A fact was retired, by new evidence or a retract, so each open contradiction it is in is settled: the
        other side stands."""
        for r in self.store.relations(fact_id):
            if r["relation"] == "contradicts":
                other_id = r["other_id"] if r["fact_id"] == fact_id else r["fact_id"]
                self.store.settle(fact_id, other_id, **data)

    def save_cell_facts(self, document: Document, facts: list[Fact]) -> list[Fact]:
        """Save facts from structured cells. They come from the data, not a model, so they skip the fact evals, and
        resolve unless the class sets `resolve_cells`. A cell whose row key and column already have a current fact
        keeps that fact when the text is the same, with the context of the document as it is now, and supersedes it by
        rule when the value changed."""
        if not facts:
            return []
        classes = list(getattr(document, "fact_classes", None) or self.fact_classes)
        facts = [f for f in self.map(lambda f: self._classify_fact(f, classes), facts) if f is not SKIPPED]
        kept = []
        for fact in facts:
            problems = run_step(fact, "validate")
            if problems:
                self.rejected.append(Rejected(fact.text, [f"validate: {p}" for p in problems],
                                              document_id=document.id))
                continue
            kept.append(fact)
        context = self._context_mentions(document)
        stored: dict[tuple[str, str], Fact] = {}
        for old in self.list_facts(document_id=document.id):
            cell = old.scores.get("cell")
            if old.status == "current" and isinstance(cell, dict):
                stored[(str(cell.get("key")), str(cell.get("column")))] = old
        fresh, replaces = [], {}
        for fact in kept:
            cell = fact.scores["cell"]
            old = stored.get((str(cell["key"]), str(cell["column"])))
            if old is not None and old.text == fact.text:
                self._duplicates[fact.document_id] += 1
                self._later(document.id, lambda old=old: self._add_stored_context(old, context, replace=True))
                continue
            fresh.append(fact)
            if old is not None:
                replaces[fact.id] = old
        self.map(lambda f: run_step(f, "assess"), fresh)
        vectors: list[list[float] | None] = ([None] * len(fresh) if self.index.server_embeds
                                             else (self.client.embed([f.text for f in fresh]) if fresh else []))
        resolving = bool(getattr(type(document), "resolve_cells", False))
        saved = []
        for fact, vector in zip(fresh, vectors):
            run_step(fact, "link")
            if fact.id in replaces:
                self._later(document.id, lambda fact=fact: run_step(fact, "supersede", replaces[fact.id]))
            elif resolving and not self._resolve(fact, context):
                continue
            _add_context(fact, context)  # after resolve: every row shares it, so it would make each row a candidate
            if vector is not None:
                fact.vector = vector  # after resolve too, which looks up a cell's candidates by its words alone
            run_step(fact, "save")
            if hasattr(fact, "vector"):
                del fact.vector  # indexed: a table's facts can be many, and each vector is large
            saved.append(fact)
        return saved

    def replace_sections(self, document: Document, replaced: list[Replacement], facts: list[Fact]) -> int:
        """Retire the older facts that a section replaced as a whole made out of date.

        Scope: earlier documents that share an entity with the facts quoting the replacing passage (or, when none was
        kept, with the new section's facts), and older facts that quote the named section. Within that scope, the
        decision model confirms each one: an older fact is superseded only by a new fact from the same section that
        it judges replaces what the older fact says, so a sibling clause the amendment did not touch stays current.
        A section deleted with no replacement text ends its older facts."""
        mine = document.dated()
        retired = 0

        def in_section(fact: Fact, section: str) -> bool:
            return any(q.section and (q.section == section or q.section.startswith(section + "."))
                       for q in fact.quotes)

        for replacement in replaced:
            passage, sections = replacement.passage, replacement.sections
            instruction = [f for f in facts if any(q.passage_n == passage.n for q in f.quotes)]
            deleted_only, partial = replacement.deleted, replacement.partial
            # A whole section replaced: every older clause in it is gone, however the new text is organized. A
            # partial replacement: each older fact is checked before it is retired.
            for section in sections:
                same = [f for f in facts if f.status == "current" and in_section(f, section) and f not in instruction]
                candidates = same or instruction
                scope = instruction or same
                entity_ids = sorted({m.entity_id for f in scope for m in f.mentions if m.entity_id})
                if not entity_ids:
                    continue
                for old_id in self.store.standing_fact_ids_about(entity_ids, outside=document.id):
                    old = self.load_fact(old_id)
                    if old is None or not in_section(old, section):
                        continue
                    theirs = old.valid_from or old.source_datetime
                    if mine is not None and theirs is not None and theirs >= mine:
                        continue
                    if deleted_only and instruction:
                        self._later(document.id, lambda new=instruction[0], old=old: run_step(new, "end", old))
                        retired += 1
                        continue
                    best = self._replacing_fact(old, candidates, section, require=partial)
                    if best is not None:
                        self._later(document.id, lambda new=best, old=old: run_step(new, "supersede", old))
                        retired += 1
                    elif not partial and instruction:
                        self._later(document.id, lambda new=instruction[0], old=old: run_step(new, "end", old))
                        retired += 1
        return retired

    def _replacing_fact(self, old: Fact, candidates: list[Fact], section: str, require: bool = True) -> Fact | None:
        """The new fact that best replaces `old`. With `require`, only one the decision model judges replaces it."""
        if not candidates:
            return None
        candidates = candidates[:12]
        keys = [f"N{i + 1}" for i in range(len(candidates))]
        state = {"section": section, "old_fact": old.text, "new_facts": {k: f.text for k, f in zip(keys, candidates)}}
        questions = {k: Noul(f"Section {section} was replaced as a whole. Does new fact {k} replace what the old fact "
                             "says: the same term, right, duty, amount, or rule, now worded or set differently?")
                     for k in keys}
        with labelled("replace_sections"):
            judgments = self.client.ask(state, questions)
        best = max(keys, key=lambda k: judgments[k])
        if require and judgments[best] < type(old).replace_threshold:
            return None
        return candidates[keys.index(best)]

    def _classify_fact(self, fact: Fact, classes: list[type[Fact]]) -> Fact:
        if len(classes) == 1:
            chosen = classes[0]
        else:
            questions = classes[0].class_question(classes)
            for klass in classes:
                questions.update(_judge_questions(klass.classify))
            with labelled("fact_class"):
                judgments = self.client.ask(fact.state(), questions)
            scores = {}
            for klass in classes:
                answer = run_step(klass, "classify", fact, judgments)
                scores[klass] = 1.0 if answer is True else 0.0 if answer in (False, None, SKIPPED) else float(answer)
            chosen = max(scores, key=scores.get)
        if type(fact) is chosen:
            return fact
        return _recast(fact, chosen)

    def _evaluate(self, fact: Fact) -> list[Fact]:
        """The facts to keep from one candidate: itself, its repair (a rewording or a split), or none.

        A failed candidate that a rewording can fix gets one repair, and is dropped if the repair fails. A passing
        candidate below a target gets one repair too, and keeps its own wording if the repair misses the target.
        """
        result, asked = self._first_check(fact)
        texts = run_step(fact, "repair", asked) if asked is not None else None
        return self._after_repair(fact, result, asked, texts)

    def _first_check(self, fact: Fact) -> tuple[Any, EvalResult | None]:
        """The fact's checks, and what to ask its repair: its failures, or the targets it fell short of. None when it
        needs no repair."""
        if len(fact.text) > type(fact).max_length:
            too_long = EvalResult(passed=False, failed=["validate.too_long"], near_miss=True)
            return too_long, too_long if type(fact).repair_enabled else None
        result = run_step(fact, "evaluate")
        if result is SKIPPED:
            return result, None
        polish = result.passed and bool(result.short)
        if (polish or (not result.passed and result.near_miss)) and type(fact).repair_enabled:
            return result, EvalResult(passed=False, scores=result.scores, failed=result.short) if polish else result
        return result, None

    def _check_in_windows(self, facts: list[Fact]) -> Generator[list[Fact]]:
        """Check, repair, and assess each fact, and yield what to keep from each, in order. Near misses close together
        in the document share a repair call (issue #38), so a fact's repair waits for the facts in its window (see
        `_windows`) to be checked, and nothing else does: earlier facts are still saved while later ones are checked.
        """
        if len(facts) <= 1:
            for fact in facts:
                group = self._evaluate(fact)
                for one in group:
                    run_step(one, "assess")
                yield group
            return
        windows = _windows(facts)
        window_of = {n: w for w, members in enumerate(windows) for n in members}
        firsts: list[Any] = [None] * len(facts)
        repairs: list[Any] = [None] * len(facts)

        def submit(fn: Callable[[Any], Any], item: Any) -> Any:
            def run(item: Any) -> Any:
                with _active(self):
                    return fn(item)
            return self._pool.submit(contextvars.copy_context().run, run, item)

        # Submitted in this order, so a task only ever waits on tasks submitted before it: the pool runs them first.
        first = [submit(self._first_check, fact) for fact in facts]

        def repair(w: int) -> None:
            members = windows[w]
            for n in members:
                firsts[n] = first[n].result()
            fixed = self._repair_all([facts[n] for n in members], [firsts[n] for n in members], parallel=False)
            for n, texts in zip(members, fixed):
                repairs[n] = texts

        repaired = [submit(repair, w) for w in range(len(windows))]

        def finish(n: int) -> list[Fact]:
            result, asked = first[n].result()
            if asked is not None:
                repaired[window_of[n]].result()
            group = self._after_repair(facts[n], result, asked, repairs[n])
            for one in group:
                run_step(one, "assess")
            return group

        done = [submit(finish, n) for n in range(len(facts))]
        try:
            for future in done:
                yield future.result()
        finally:
            for future in [*done, *repaired, *first]:
                future.cancel()

    def _repair_all(self, facts: list[Fact], firsts: list[tuple[Any, EvalResult | None]],
                    parallel: bool = True) -> list[Any]:
        """Each fact's repair, or None when it needs none. Near misses of one class in one window (see `_windows`)
        share one call, up to the class's `repair_batch`; any other repair, and any fact the shared answer leaves out,
        gets its own call."""
        out: list[Any] = [None] * len(facts)
        needed = [n for n, (_, asked) in enumerate(firsts) if asked is not None]
        groups: list[list[int]] = []
        for window in _windows([facts[n] for n in needed]):
            open_groups: dict[type[Fact], list[int]] = {}
            for n in (needed[k] for k in window):
                fact = facts[n]
                klass, doc = type(fact), fact.document
                if not klass.repairs_together() or doc is None or getattr(type(doc), "repair_prompt", None) is not None:
                    groups.append([n])
                    continue
                group = open_groups.get(klass)
                if group is None or len(group) >= klass.repair_batch:
                    group = open_groups[klass] = []
                    groups.append(group)
                group.append(n)

        def repair(group: list[int]) -> None:
            if len(group) > 1:
                with labelled("repair"):
                    answers = type(facts[group[0]]).repair_together([facts[n] for n in group],
                                                                    [firsts[n][1] for n in group])
                for n, texts in zip(group, answers):
                    out[n] = texts
            for n in group:
                if out[n] is None:
                    out[n] = run_step(facts[n], "repair", firsts[n][1])

        if parallel:
            self.map(repair, groups)
        else:
            for group in groups:
                repair(group)
        return out

    def _after_repair(self, fact: Fact, result: Any, asked: EvalResult | None, texts: Any) -> list[Fact]:
        """Check the repair's sentences and choose what to keep: see `_evaluate`."""
        if result is SKIPPED:
            return [fact]
        polish = result.passed and bool(result.short)
        attempts: list[dict[str, Any]] = []
        if asked is not None:
            raw_texts = [] if texts is SKIPPED else list(texts or [])
            was_split = len(raw_texts) > 1 or any(n.endswith((".atomic", ".too_long")) for n in asked.failed)
            repaired: list[tuple[Fact, bool, Any, list[dict[str, Any]]]] = []
            seen_kept: set[str] = set()

            def check_part(text: str) -> tuple[Fact, bool, Any]:
                candidate = fact.copy(" ".join(text.split()))
                problems = run_step(candidate, "validate")
                if problems:
                    failed = EvalResult(passed=False, failed=[f"validate: {p}" for p in problems])
                    candidate.scores["repaired_from"] = fact.text
                    return candidate, False, failed
                second = run_step(candidate, "evaluate")
                # Below a target, a repair counts when it passes and scores higher on each question it fell short on.
                ok = second is SKIPPED or (second.passed and not (polish and any(
                    second.scores.get(n, 0.0) <= result.scores.get(n, 0.0)
                    for n in result.short)))
                if second is not SKIPPED:
                    self._record(candidate, second)
                candidate.scores["repaired_from"] = fact.text
                return candidate, ok, second

            for text in raw_texts:
                candidate, ok, second = check_part(text)
                part_attempts: list[dict[str, Any]] = []
                attempts.append({"text": candidate.text, "failed": [] if second is SKIPPED else
                                 second.failed or [f"short: {n}" for n in second.short]})
                if ok:
                    if candidate.text in seen_kept:
                        continue
                    seen_kept.add(candidate.text)
                elif (not polish and was_split and second is not SKIPPED and second.near_miss
                        and not any(n.endswith(".atomic") for n in second.failed) and type(candidate).repair_enabled):
                    retry = run_step(candidate, "repair", second)
                    retry_texts = [] if retry is SKIPPED else list(retry or [])
                    recovered = []
                    for rtext in retry_texts:
                        rcand, rok, rsecond = check_part(rtext)
                        part_attempts.append({"text": rcand.text, "failed": [] if rsecond is SKIPPED else
                                              rsecond.failed or [f"short: {n}" for n in rsecond.short]})
                        if rok and rcand.text not in seen_kept:
                            seen_kept.add(rcand.text)
                            recovered.append((rcand, True, rsecond, []))
                    if recovered:
                        repaired.extend(recovered)
                        continue
                repaired.append((candidate, ok, second, part_attempts))
            # A failed fact keeps the repaired sentences that pass. A passing fact takes its repair only when every
            # sentence improves on it, so a split never drops part of a fact that was good enough.
            kept = [c for c, ok, _, _ in repaired if ok] if not polish else (
                [c for c, _, _, _ in repaired] if repaired and all(ok for _, ok, _, _ in repaired) else [])
            if kept:
                if not polish:
                    for candidate, ok, second, part_attempts in repaired:
                        if not ok and second is not SKIPPED:
                            self.rejected.append(Rejected(candidate.text, second.failed, second.scores,
                                                          candidate.document_id, [q.text for q in candidate.quotes],
                                                          part_attempts))
                if not self.index.server_embeds:
                    vectors = self.client.embed([c.text for c in kept])
                    for candidate, vector in zip(kept, vectors):
                        candidate.vector = vector
                return kept
        self._record(fact, result)
        if result.passed:
            if attempts:
                fact.scores["repair_missed"] = attempts
            return [fact]
        self.rejected.append(Rejected(fact.text, result.failed, result.scores, fact.document_id,
                                      [q.text for q in fact.quotes], attempts))
        return []

    def _record(self, fact: Fact, result: Any) -> None:
        fact.scores.update(result.scores)
        if result.note:
            fact.scores["note"] = result.note

    def _confirm(self, existing: Fact, new: Fact, context: list[Mention], *, confidence: float | None = None,
                 other_outcomes: list[tuple[str, str]] | None = None) -> None:
        """A duplicate confirms a stored fact: its quotes are added, which restarts the clock, a `fact.confirmed`
        event is recorded, and the context of its document is added. A document being revised that confirmed the fact
        before swaps its quotes and context when it finishes."""
        again = self._witnessed.get(new.document_id or "", {})
        if existing.id in again:
            again[existing.id].append((new, context))
            return
        self.store.confirm_fact(existing.id, [vars(q) for q in new.quotes], document_id=new.document_id,
                                text=new.text, confidence=confidence, other_outcomes=other_outcomes)
        self._add_stored_context(existing, context)

    def _add_stored_context(self, fact: Fact, context: list[Mention], replace: bool = False) -> None:
        """Give a stored fact each `context` mention whose entity it does not link yet, and with `replace` take off
        the context its own document gave that `context` leaves out, as a restated fact loses it. The index filters
        facts by entity, so the fact is indexed again, with the vector the index has for it."""
        kept = {m.entity_id for m in context}
        gone = [m for m in fact.mentions if replace and m.role == "context" and m.entity_id not in kept
                and m.document_id in (None, fact.document_id)]
        fact.mentions = [m for m in fact.mentions if m not in gone]
        added = _add_context(fact, context)
        if added or gone:
            self.store.drop_context(fact.id, fact.document_id, sorted({m.entity_id for m in gone}))
            self.store.add_mentions([{**vars(m), "fact_id": fact.id} for m in added])
            fact.vector = getattr(fact, "vector", None) or self.index.vectors(self.ns("facts"), [fact.id]).get(fact.id)
            self._index_fact(fact)

    # -- saving and loading ---------------------------------------------------------------------------------

    def fingerprint(self, fact: Fact) -> str:
        klass = type(fact)
        doc_class = type(fact.document) if fact.document is not None else None
        parts = [
            json.dumps({k: v.wire() for k, v in klass.assess_questions().items()}, sort_keys=True),
            repr(fact.fact_eval_chain()),
            str(getattr(getattr(doc_class, "extract_prompt", None), "source", getattr(doc_class, "extract_prompt",
                                                                                      ""))),
            str(getattr(doc_class, "guidance", "")) + klass.guidance,
            str(getattr(doc_class, "evidence_context", "")),
        ]
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]

    def save_fact(self, fact: Fact) -> None:
        # Counted here, not in evaluate, so a candidate that a repair replaced is not counted as well.
        self.skipped_evals.update(getattr(fact, "skipped_evals", []))
        fact.skipped_evals = []
        row = {
            "id": fact.id, "class": stored_name(type(fact)), "text": fact.text, "document_id": fact.document_id,
            "chunk_id": fact.chunk_id, "status": fact.status, "traits": fact.trait_names,
            "trait_scores": fact.trait_scores, "valid_from": _fmt(fact.valid_from), "expires": fact.expires,
            "valid_until": _fmt(fact.valid_until), "lifetime": fact.lifetime,
            "source_datetime": _fmt(fact.source_datetime), "extracted_at": _fmt(fact.extracted_at),
            "scores": fact.scores, "fingerprint": self.fingerprint(fact),
        }
        if getattr(fact, "restated", False):
            row["restated"] = "the same fact in a new version of its document"
        pending = self._pending.get(fact.document_id or "")
        if pending is not None and "restated" not in row:  # current when its document's ingest ends
            row["status"] = "pending"
        quotes = [vars(q) for q in fact.quotes]
        mentions = [{k: v for k, v in vars(m).items() if k != "keys"} for m in fact.mentions]
        self.store.save_fact(row, quotes, mentions)
        stored = self.load_fact(fact.id) if "restated" in row else None
        if stored is not None:  # a restated fact keeps other documents' quotes and context
            fact.quotes, fact.mentions = stored.quotes, stored.mentions
        if row["status"] == "pending":
            pending.append(fact)
        self._index_fact(fact)
        for old_id in getattr(fact, "replaces", []):
            self._later(fact.document_id, lambda old_id=old_id: self.store.replace_fact(
                old_id, fact.id, "changed in a new version of its document", _fmt(fact.source_datetime or now())))
        fact.replaces = []

    #: How alike (cosine) a re-extracted fact and an old one must be for the new one to take the old id.
    reuse_similarity = 0.85  # same facts reworded scored 0.87 to 0.92 with qwen3-embedding-8b; others below 0.7

    def _reuse_ids(self, document: Document, facts: list[Fact]) -> None:
        """When a document is re-ingested, a fact that says what one of its old facts said takes the old id,
        so ids saved elsewhere keep working. Same sentence, or the same traits, a shared quote, a close embedding, and
        every number the old fact states. Extraction rewords sentences from run to run, so matching on the sentence
        alone keeps few ids. A piece of a split old fact ("80" of "80 of 118") embeds close to it and shares its quote,
        and the numbers keep this match from giving it the id; resolve's "duplicate" verdict still can. Quotes match
        by the hash of their text, which the store keeps whether or not it keeps the text."""
        previous = self._revising.get(document.id, {})
        if not previous or not facts:
            return
        old = {row["id"]: row for row in self.store.fact_rows(list(previous.values()))}
        quotes: dict[str, set[str]] = {}
        for row in self.store.quotes_of(list(old)):
            digest = row["text_hash"] or (text_hash(row["text"]) if row["text"] else None)
            if digest:
                quotes.setdefault(row["fact_id"], set()).add(digest)
        free = dict(old)
        for fact in facts:
            if fact.text in previous and previous[fact.text] in free:
                self._restate(document, fact, previous[fact.text])
                free.pop(fact.id)
        rest = [f for f in facts if not getattr(f, "restated", False)
                and (self.index.server_embeds or getattr(f, "vector", None))]
        if not free or not rest:
            return
        ids = list(free)
        vectors = {} if self.index.server_embeds else dict(zip(ids, self.client.embed([free[i]["text"] for i in ids])))
        pairs = []
        for fact in rest:
            mine = {text_hash(q.text) for q in fact.quotes if q.text}
            numbers = _numbers(fact.text)
            eligible = [
                old_id for old_id in ids
                if sorted(json.loads(free[old_id]["traits"] or "[]")) == sorted(fact.trait_names)
                and (mine & quotes.get(old_id, set()))
                and _numbers(free[old_id]["text"]) <= numbers
            ]
            if not eligible:
                continue
            if self.index.server_embeds:
                scores = self.index.similarities(self.ns("facts"), fact.text, eligible)
                for old_id, score in scores.items():
                    if score >= self.reuse_similarity:
                        pairs.append((score, id(fact), fact, old_id))
            else:
                for old_id in eligible:
                    score = _cosine(fact.vector, vectors[old_id])
                    if score >= self.reuse_similarity:
                        pairs.append((score, id(fact), fact, old_id))
        taken: set[int] = set()
        for _, key, fact, old_id in sorted(pairs, key=lambda p: -p[0]):
            if key in taken or old_id not in free:
                continue
            self._restate(document, fact, old_id)
            free.pop(old_id)
            taken.add(key)

    def _restate(self, document: Document, fact: Fact, old_id: str) -> None:
        """The new revision states an old fact again: the new fact takes its id, quotes, and place."""
        fact.id, fact.restated = old_id, True
        old = self._revising.get(document.id, {})
        for text, fact_id in list(old.items()):
            if fact_id == old_id:
                del old[text]

    def begin_revision(self, document: Document) -> None:
        """Before a stored document is ingested again: keep its text as a revision, and note the facts that stand on
        it and the facts it confirmed, whatever their status. They stay as they are while the new version is read, and
        `finish_revision` settles what the new version no longer states."""
        if document.id in self._revising or getattr(type(document), "key", None) is not None:
            return  # begun already, or a keyed table, whose rows update in place
        standing = self.store.standing_facts(document.id)
        if self.store.archive_revision(document.id) or standing:
            self._revising[document.id] = standing
            confirmed = [r["id"] for r in self.store.facts_quoting(document.id) if r["document_id"] != document.id]
            self._witnessed[document.id] = {fact_id: [] for fact_id in confirmed}

    def retire_document_facts(self, document: Document) -> None:
        """Kept for document classes written before revisions; same as `begin_revision`."""
        self.begin_revision(document)

    def finish_revision(self, document: Document) -> None:
        """After the new version's facts are saved. An old fact that nothing restated or replaced is replaced, unless
        another document states it: then only this document's quotes and context leave it. A fact the earlier version
        confirmed loses that version's quotes and context, and gets this version's if it confirmed the fact again."""
        reason, at = "not in the new version of its document", _fmt(document.dated() or now())
        old = list(self._revising.pop(document.id, {}).values())
        shared = self._quoted_elsewhere(old, document.id)
        for fact_id in old:  # another document may drop it at the same time, so what the withdrawal leaves decides
            if fact_id not in shared or not self._withdraw(fact_id, document.id, reason):
                self.store.replace_fact(fact_id, None, reason, at)
        for fact_id, confirmations in self._witnessed.pop(document.id, {}).items():
            if self._confirms_as_before(fact_id, document.id, confirmations):
                continue
            left = self._withdraw(fact_id, document.id, "replaced by a new version of the document")
            if not left and not confirmations:
                self.store.replace_fact(fact_id, None, reason, at)
            fact = self.load_fact(fact_id)
            for new, context in confirmations:
                self._confirm(fact, new, context)

    def _confirms_as_before(self, fact_id: str, document_id: str,
                            confirmations: list[tuple[Fact, list[Mention]]]) -> bool:
        """A new version that confirms a fact with the same quotes and context as before changes nothing."""
        quotes = {(q["passage_n"], q["start"], q["end"], q["text_hash"]) for q in self.store.quotes(fact_id)
                  if q["document_id"] == document_id}
        again = {(q.passage_n, q.start, q.end, text_hash(q.text) if q.text else q.text_hash)
                 for new, _ in confirmations for q in new.quotes}
        mentions = self.store.mentions(fact_id)
        own = {m["entity_id"] for m in mentions if m["document_id"] is None}  # what `_add_context` would not add
        linked = {m["entity_id"] for m in mentions if m["document_id"] == document_id}
        given = {m.entity_id for _, context in confirmations for m in context} - own
        return bool(confirmations) and quotes == again and linked == given

    @activates
    def withdraw_document(self, document_id: str, reason: str = "") -> list[str]:
        """Take a document back. Its quotes and `context` mentions leave every fact, and a fact it owned passes to
        the other document that quotes it that Factoid read first. A fact that no other document quotes is replaced,
        unless a person retracted it, so it does not come back when what retired it is retracted. What a fact that
        stood superseded, ended, or corrected is restored, as when a fact is retracted, and so is what a replaced fact
        did once its last quote leaves. Its chunks leave the store and the index, so chunk search no longer finds them.
        Returns the ids of the facts it replaced. The document stays stored: ingest it with `again=True` to read it
        again, which makes new facts for what only it stated."""
        if self.store.document_row(document_id) is None:
            raise LookupError(f"no document {document_id} is stored; `factoid read FACT_ID` shows a fact's document")
        reason = reason or "its document was withdrawn"
        replaced = []
        for row in self.store.facts_quoting(document_id):
            if self._withdraw(row["id"], document_id, reason):
                continue
            status = self.store.fact_row(row["id"])["status"]  # an earlier fact's undo may have restored it
            if status not in ("retracted", "replaced"):  # no document states it now
                self.store.replace_fact(row["id"], None, reason, _fmt(now()))
                replaced.append(row["id"])
            if status in ("current", "contradicted", "replaced"):  # what it did while it stood
                self._undo_changes(row["id"])
        self.index.delete(self.ns("chunks"), self.store.delete_chunks(document_id))
        return replaced

    def _withdraw(self, fact_id: str, document_id: str, reason: str) -> list[str]:
        """Take one document's quotes and context off a fact, and index it again. Returns the documents left."""
        left = self.store.withdraw(fact_id, document_id, reason)
        fact = self.load_fact(fact_id)
        fact.vector = self.index.vectors(self.ns("facts"), [fact_id]).get(fact_id)
        self._index_fact(fact)
        return left

    def _quoted_elsewhere(self, fact_ids: list[str], document_id: str) -> set[str]:
        """Those of the facts that a document other than this one quotes."""
        return {q["fact_id"] for q in self.store.quotes_of(fact_ids) if q["document_id"] != document_id}

    def _index_fact(self, fact: Fact) -> None:
        vector = getattr(fact, "vector", None)
        if vector is None and not self.index.server_embeds:
            vector = self.client.embed([fact.text])[0]
        row: dict[str, Any] = {
            "id": fact.id, "text": fact.text, "class": stored_name(type(fact)),
            "entity_ids": sorted({m.entity_id for m in fact.mentions if m.entity_id}) or ["-"],
            "traits": fact.trait_names or ["-"], "document_id": fact.document_id,
        }
        if vector is not None:
            row["vector"] = vector
        self.index.upsert(self.ns("facts"), [row])

    @activates
    def load_fact(self, fact_id: str) -> Fact | None:
        return next(iter(self.load_facts([fact_id])), None)

    @activates
    def load_facts(self, ids: Iterable[str]) -> list[Fact]:
        """The stored facts with these ids, in their order, read together by the store's `fact_parts`: one round trip
        on Postgres, however many. An id with no fact is left out."""
        ids = list(ids)
        # A store that does not subclass Store may lack fact_parts, and is read as Store reads it.
        read = getattr(self.store, "fact_parts", None) or (lambda unique: Store.fact_parts(self.store, unique))
        found, quoted, mentioned = read(list(dict.fromkeys(ids)))
        rows = {r["id"]: r for r in found}
        quotes: dict[str, list[Quote]] = {i: [] for i in rows}
        mentions: dict[str, list[Mention]] = {i: [] for i in rows}
        for r in sorted(quoted, key=lambda r: r["passage_n"]):  # then in the order saved
            quotes[r["fact_id"]].append(Quote(
                r["document_id"], r["passage_n"], r["start"], r["end"], r["text"] or None, r["speaker"], r["said_at"],
                r["section"], json.loads(r["attrs"]) if r["attrs"] else {}, r["text_hash"]))
        for r in mentioned:
            mentions[r["fact_id"]].append(Mention(r["text"], r["kind"], r["role"], r["entity_id"], r["method"],
                                                  r["confidence"], document_id=r["document_id"]))
        facts = {}
        for id_, row in rows.items():
            klass = self.fact_class(row["class"])
            fact = facts[id_] = klass.__new__(klass)
            Fact.__init__(
                fact, row["text"], id=row["id"], document_id=row["document_id"], chunk_id=row["chunk_id"],
                status=row["status"], traits=json.loads(row["traits"]), trait_scores=json.loads(row["trait_scores"]),
                valid_from=_parse(row["valid_from"]), expires=row["expires"], valid_until=_parse(row["valid_until"]),
                lifetime=json.loads(row["lifetime"]) if row["lifetime"] else None,
                source_datetime=_parse(row["source_datetime"]), extracted_at=_parse(row["extracted_at"]),
                scores=json.loads(row["scores"]), quotes=quotes[id_], mentions=mentions[id_],
            )
        return [facts[i] for i in ids if i in facts]

    def fill_quotes(self, facts: Fact | Iterable[Fact]) -> None:
        """Fill in the text of quotes the store keeps none for, from each document class's `fetch_text`. A document's
        text is used only when its hash matches the stored document's, and a quote only when its own hash matches;
        any other quote keeps text None and its offsets. Each document is fetched at most once per call."""
        texts: dict[str, str | None] = {}
        for fact in [facts] if isinstance(facts, Fact) else facts:
            for quote in fact.quotes:
                if quote.text is not None:
                    continue
                if quote.document_id not in texts:
                    texts[quote.document_id] = self._fetched_text(quote.document_id)
                text = texts[quote.document_id]
                if text is None or quote.start is None or quote.end is None or \
                        not 0 <= quote.start <= quote.end <= len(text):
                    continue
                cut = text[quote.start:quote.end]
                if quote.text_hash is None or text_hash(cut) == quote.text_hash:
                    quote.text = cut

    def _fetched_text(self, document_id: str) -> str | None:
        """A stored document's text from its class's `fetch_text`, when its hash matches the stored content hash."""
        row = self.store.document_row(document_id)
        if row is None or not row["uri"] or not row["content_hash"]:
            return None
        try:
            klass = self.document_class(row["class"])
        except KeyError:
            return None
        text = klass.fetch_text(row["uri"])
        if not isinstance(text, str) or hashlib.sha256(text.encode()).hexdigest() != row["content_hash"]:
            return None
        return text

    def save_entity(self, entity: Entity, keys: dict[str, str]) -> None:
        self.store.save_entity({"id": entity.id, "class": stored_name(type(entity)), "kind": entity.kind,
                                "name": entity.name, "aliases": entity.aliases, "props": entity.props}, keys)
        self.index.upsert(self.ns("entities"), [{"id": entity.id, "text": " ".join([entity.name, *entity.aliases]),
                                                 "class": stored_name(type(entity))}])

    def add_alias(self, entity_id: str, alias: str) -> None:
        """Record another name for an entity, and make it findable by that name.

        Only a specific name becomes an alias of the entity. A generic defined term, such as "the Agreement" or
        "Amendment", stays an alias within its own document, or it would link other documents' mentions here."""
        if not self.is_specific_name(alias):
            return
        self.store.add_alias(entity_id, alias)
        row = self.store.entity_row(entity_id)
        if row is not None:
            names = [row["name"], *json.loads(row["aliases"])]
            self.index.upsert(self.ns("entities"), [{"id": row["id"], "text": " ".join(names), "class": row["class"]}])

    def is_specific_name(self, name: str) -> bool:
        key = " ".join(name.lower().split())
        if key not in self._name_checks:
            from .entity import PLACEHOLDER_QUESTION

            with labelled("specific_name"):
                answer = self.client.ask({"mention": name}, {"named": PLACEHOLDER_QUESTION})["named"]
            self._name_checks[key] = answer >= self.placeholder_floor
        return self._name_checks[key]

    # -- following an outside system of record --------------------------------------------------------------

    @activates
    def upsert_entity(self, klass: type[Entity], name: str, *, keys: dict[str, Any], aliases: list[str] | None = None,
                      props: dict[str, Any] | None = None) -> Entity:
        """The entity with any of these keys, renamed and updated to match; or a new one. No model call."""
        if not keys:
            raise ValueError("upsert needs at least one key, such as keys={'crm_id': '001A'}")
        found = next((i for k, v in keys.items() if (i := self.store.entity_by_key(k, str(v)))), None)
        entity = self.load_entity(found) if found else None
        if entity is None:
            return klass.create(name, aliases=aliases, props=props, keys={k: str(v) for k, v in keys.items()})
        names = [a for a in [*(aliases or []), *entity.aliases, entity.name] if a.lower() != name.lower()]
        merged_aliases = list(dict.fromkeys(names))  # a renamed entity keeps its old name as an alias
        for key, value in (props or {}).items():
            entity.set(key, value)
        entity.name, entity.aliases = name, merged_aliases
        self.store.update_entity(entity.id, name=name, aliases=merged_aliases, props=entity.props, reason="upsert")
        for key, value in keys.items():
            self.store.save_entity_key(key, str(value), entity.id)
        self.index.upsert(self.ns("entities"), [{"id": entity.id, "text": " ".join([name, *merged_aliases]),
                                                 "class": stored_name(type(entity))}])
        return entity

    @activates
    def merge_entities(self, keep: Entity, gone: Entity, reason: str = "") -> Entity:
        """Fold `gone` into `keep`: mentions, keys, and names move; facts are indexed under `keep`."""
        if keep.id == gone.id:
            return keep
        moved = self.store.merge_entities(keep.id, gone.id, reason)
        aliases = list(dict.fromkeys(a for a in [*keep.aliases, gone.name, *gone.aliases]
                                     if a.lower() != keep.name.lower()))
        props = {**gone.props, **keep.props}
        self.store.update_entity(keep.id, name=keep.name, aliases=aliases, props=props, reason=f"merged {gone.id}")
        keep.aliases, keep.props = aliases, props
        self.index.upsert(self.ns("entities"), [{"id": keep.id, "text": " ".join([keep.name, *aliases]),
                                                 "class": stored_name(type(keep))}])
        self.index.delete(self.ns("entities"), [gone.id])
        self._reindex(moved)
        return keep

    @activates
    def split_entity(self, entity: Entity, facts: list[Fact | str], name: str, *, keys: dict[str, Any] | None = None,
                     props: dict[str, Any] | None = None, reason: str = "") -> Entity:
        """A new entity of the same class takes the given facts' links from `entity`."""
        klass = type(entity)
        new = klass.create(name, kind=entity.kind if klass is Entity else None, props=props,
                           keys={k: str(v) for k, v in (keys or {}).items()})
        moved = self.store.move_mentions(entity.id, new.id, [f if isinstance(f, str) else f.id for f in facts],
                                         reason)
        self._reindex(moved)
        return new

    def _reindex(self, fact_ids: list[str]) -> None:
        """Index facts again after their entity links changed, so search filters by entity stay right."""
        for fact in self.load_facts(fact_ids):
            self._index_fact(fact)

    @activates
    def load_entity(self, entity_id: str) -> Entity | None:
        row = self.store.entity_row(entity_id)
        if row is None:
            return None
        klass = self.entity_class(row["class"])
        entity = klass.__new__(klass)
        entity.id, entity.name, entity.kind = row["id"], row["name"], row["kind"]
        entity.aliases = json.loads(row["aliases"])
        entity.props = json.loads(row["props"])
        return entity

    def document(self, document_id: str) -> dict[str, Any] | None:
        """A stored document's id, class, uri, title, date, metadata, and how many earlier revisions it has."""
        row = self.store.document_row(document_id)
        if row is None:
            return None
        revisions = self.store.revision_count(document_id)
        return {**dict(row), "metadata": json.loads(row["metadata"] or "{}"), "revisions": revisions}

    def document_text(self, document_id: str, revision: int | None = None) -> str | None:
        """A stored document's text: the current version, or an earlier revision by number (0 is the first, and a
        fact's `revision` names the one it was read from). None for an unknown document or revision, or when no text
        is kept for it. When the store keeps no current text, the document class's `fetch_text` supplies it if its
        hash matches."""
        if self.store.document_row(document_id) is None:
            return None
        count = self.store.revision_count(document_id)
        if revision is not None and not 0 <= revision <= count:
            return None
        if revision is not None and revision < count:
            return self.store.document_text(document_id, revision)
        return self.store.document_text(document_id) or self._fetched_text(document_id)

    def fact_revision(self, fact_id: str) -> int | None:
        """The revision of its document a fact was read from, for `document_text`. None for facts stored before
        revisions were kept."""
        row = self.store.one("select revision from facts where id = ?", (fact_id,))
        return row["revision"] if row is not None else None

    def events(self, after: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        """Events after sequence number `after`, oldest first: pass the last `seq` back to read on."""
        rows = self.store.events_after(int(after), limit=max(1, min(int(limit), 1000)))
        return [{**dict(r), "data": json.loads(r["data"] or "{}")} for r in rows]

    def document_title(self, document_id: str | None) -> str | None:
        return self.document_titles([document_id]).get(document_id)

    def document_titles(self, ids: Iterable[str | None]) -> dict[str, str | None]:
        """Each stored document's title, or its uri when it has none, by id, read together."""
        ids = list(dict.fromkeys(i for i in ids if i))
        batch = getattr(self.store, "document_titles", None)  # a store that does not subclass Store may lack it
        if batch:
            return batch(ids)
        rows = [self.store.document_row(i) for i in ids]
        return {r["id"]: r["title"] or r["uri"] for r in rows if r is not None}

    @activates
    def similar_entities(self, text: str, limit: int = 5) -> list[Any]:
        ids = self.index.bm25(self.ns("entities"), text, limit)
        rows = [self.store.entity_row(i) for i in ids]
        seen, out = set(), []
        for row in rows:
            if row is not None and row["id"] not in seen:
                seen.add(row["id"])
                out.append(row)
        return out

    @activates
    def claim(self, entity: Entity, limit: int = 8) -> int:
        """Search stored facts for a new entity's names, and confirm each hit with the decision model."""
        ids = self.index.bm25(self.ns("facts"), entity.name, limit)
        linked = set(self.store.linked_fact_ids(entity.id))
        facts = [f for f in self.load_facts(i for i in ids if i not in linked)
                 if f.status not in ("retracted", "corrected", "replaced")]
        if not facts:
            return 0
        keys = [f"F{i + 1}" for i in range(len(facts))]
        state = {"entity": {"name": entity.name, "kind": entity.kind},
                 "facts": {k: f.text for k, f in zip(keys, facts)}}
        questions = {k: Noul(f"Is fact {k} about {entity.name}?") for k in keys}
        with labelled("claim"):
            judgments = self.client.ask(state, questions)
        claimed = 0
        bar = type(entity).link_bar(self)
        links = [{"fact_id": fact.id, "text": entity.name, "kind": entity.kind, "role": "about",
                  "entity_id": entity.id, "method": "claim", "confidence": round(judgments[key], 4)}
                 for key, fact in zip(keys, facts) if judgments[key] >= bar]
        self.store.add_mentions(links)
        for key, fact in zip(keys, facts):
            if judgments[key] >= bar:
                claimed += 1
                fact.mentions.append(Mention(entity.name, kind=entity.kind, entity_id=entity.id, method="claim"))
        # The index filters facts by entity, so a claimed fact must be indexed under its new entity too, or
        # `related_facts` and `search_facts(about=...)` never find it there.
        for key, fact in zip(keys, facts):
            if judgments[key] >= bar:
                self._index_fact(fact)
        return claimed

    # -- reads ----------------------------------------------------------------------------------------------

    def _similar_facts(self, fact: Fact, vector: list[float] | None, limit: int) -> list[Fact]:
        # Only the fact's own document's facts: resolve judges a fact against other documents' facts, so a
        # restatement confirms the fact it repeats. A revision's old facts are left to resolve too.
        revising = set(self._revising.get(fact.document_id or "", {}).values())
        hits = self.index.hybrid(self.ns("facts"), fact.text, vector, limit, filters={"document_id": fact.document_id})
        out = []
        for other in self.load_facts(fact_id for fact_id, _ in hits if fact_id not in revising):
            if other.status in ("current", "contradicted", "pending"):  # its own document's
                out.append(other)
                if len(out) == limit:
                    break
        return out

    @activates
    def related_facts(self, fact: Fact, limit: int = 5) -> list[Fact]:
        """Stored current facts that share an entity with `fact`, most similar first. For a fact that links no
        entity, the most similar stored facts."""
        entity_ids = sorted({m.entity_id for m in fact.mentions if m.entity_id})
        vector = getattr(fact, "vector", None)
        hits = self.index.hybrid(self.ns("facts"), fact.text, vector, limit * 3,
                                 filters={"entity_ids": entity_ids} if entity_ids else None)
        out = []
        same_document = 0
        for other in self.load_facts(fact_id for fact_id, _ in hits if fact_id != fact.id):
            if other.status not in ("current", "contradicted", "pending"):
                continue
            if other.status == "pending" and other.document_id != fact.document_id:  # another ingest's, not yet in
                continue
            revising = other.id in self._revising.get(fact.document_id or "", {}).values()
            if other.document_id == fact.document_id and not revising:
                # Most changes come from other documents, so a document's own facts get at most half the slots.
                if same_document >= limit // 2:
                    continue
                same_document += 1
            out.append(other)
            if len(out) >= limit:
                break
        return out

    @activates
    def search_facts(self, query: str, *, about: Entity | list[Entity] | None = None,
                     traits: list[Any] | None = None, as_of: str | datetime | None = None,
                     valid_at: str | datetime | None = None, freshness: bool | str = True,
                     contradictions: int | bool = 3, top_k: int = 10, include_retired: bool = False,
                     fact_class: type[Fact] | None = None, min_score: float | None = None) -> list[SearchHit]:
        """`min_score` drops hits the reranker scores below it (0 to 1, weighted by validity unless freshness is
        off). It needs a rerank model: without one, a score is a fused rank, which means nothing across queries."""
        if min_score is not None and not self.client.models.get("rerank"):
            raise ValueError("min_score needs a rerank model; set models['rerank'] in settings.py")
        filters: dict[str, Any] = {}
        if about is not None:
            about_list = about if isinstance(about, list) else [about]
            filters["entity_ids"] = [e.id for e in about_list]
        if traits:
            filters["traits"] = [t if isinstance(t, str) else t.key() for t in traits]
        if fact_class is not None:
            filters["class"] = [stored_name(k) for k in self.fact_classes if issubclass(k, fact_class)] or \
                [stored_name(fact_class)]
        vector = None if self.index.server_embeds else self.client.embed([query])[0]
        pool = max(self.settings.search_candidates, top_k)
        fused = self.index.hybrid(self.ns("facts"), query, vector, pool, filters or None)
        moment = parse_query_datetime(as_of) if as_of is not None else now()
        hits: list[SearchHit] = []
        loaded = {f.id: f for f in self.load_facts(fact_id for fact_id, _ in fused)}
        for fact_id, score in fused:
            fact = loaded.get(fact_id)
            if fact is None:
                continue
            # with as_of, a superseded or ended fact still counts if it was valid then
            if fact.status == "pending":  # its document's ingest has not ended
                continue
            if not include_retired and fact.status not in ("current", "contradicted") and (
                    as_of is None or fact.status not in ("superseded", "ended") or fact.valid_until is None):
                continue
            p = fact.valid_at(moment)
            if valid_at is not None and fact.valid_at(parse_query_datetime(valid_at)) < 0.5:
                continue
            weight = 1.0 if freshness in (False, "any") else (0.25 + 0.75 * p)
            hits.append(SearchHit(fact, score * weight, p))
        hits.sort(key=lambda h: -h.score)
        if self.client.models.get("rerank") and hits:
            head = hits[:pool]
            scores = self.client.rerank(query, [h.fact.text for h in head])
            if scores:
                for hit, s in zip(head, scores):
                    weight = 1.0 if freshness in (False, "any") else (0.25 + 0.75 * hit.validity)
                    hit.score = s * weight
                hits = sorted(head, key=lambda h: -h.score)  # reranked scores are not comparable to the rest
                if min_score is not None:
                    hits = [h for h in hits if h.score >= min_score]
        hits = hits[:top_k]
        if contradictions is not False:
            limit = int(contradictions)
            batch = getattr(self.store, "relations_of", None)  # a store that does not subclass Store may lack it
            relations = batch([hit.fact.id for hit in hits]) if batch else None
            for hit in hits:
                mine = self.store.relations(hit.fact.id) if relations is None else \
                    [r for r in relations if hit.fact.id in (r["fact_id"], r["other_id"])]
                hit.contradiction_ids = [r["other_id"] if r["fact_id"] == hit.fact.id else r["fact_id"]
                                         for r in mine if r["relation"] == "contradicts"]
            others = {f.id: f for f in self.load_facts(i for hit in hits for i in hit.contradiction_ids[:limit])}
            for hit in hits:
                hit.contradictions = [others[i] for i in hit.contradiction_ids[:limit] if i in others]
        return hits

    @activates
    def search_chunks(self, query: str, *, about: Entity | None = None, top_k: int = 10) -> list[dict[str, Any]]:
        filters = None
        if about is not None:
            docs = self.store.documents_mentioning(about.id)
            if not docs:
                return []
            filters = {"document_id": docs}
        vector = None if self.index.server_embeds else self.client.embed([query])[0]
        out = []
        for chunk_id, score in self.index.hybrid(self.ns("chunks"), query, vector, top_k, filters):
            row = self.store.chunk_row(chunk_id)
            if row is not None:
                out.append({"id": row["id"], "document_id": row["document_id"], "text": row["text"] or None,
                            "situation": row["situation"], "score": score})
        return out

    @activates
    def entity_facts(self, entity: Entity, *, traits: list[Any] | None = None, since: str | None = None,
                     role: str | None = None, include_retired: bool = False) -> list[Fact]:
        ids = self.store.fact_ids_about(entity.id, role=role, include_retired=include_retired,
                                        since=_since(since) if since else None)
        facts = self.load_facts(ids)
        if traits:
            keys = {t if isinstance(t, str) else t.key() for t in traits}
            facts = [f for f in facts if keys & set(f.trait_names)]
        return facts

    @activates
    def related_entities(self, entity: Entity) -> list[dict[str, Any]]:
        rows = self.store.co_mentions(entity.id)
        by_other: dict[str, set[str]] = {}
        for row in rows:
            by_other.setdefault(row["other"], set()).add(row["fact_id"])
        loaded = {f.id: f for f in self.load_facts({i for fact_ids in by_other.values() for i in fact_ids})}
        out = []
        for other_id, fact_ids in by_other.items():
            other = self.load_entity(other_id)
            if other is None:
                continue
            facts = [loaded[i] for i in fact_ids if i in loaded]
            relation = [f for f in facts if _durable(f)]
            weight = sum(f.valid_at() for f in facts)
            out.append({"entity": other, "co_mentions": len(facts), "relation_facts": relation,
                        "weight": round(weight, 4)})
        out.sort(key=lambda r: -r["weight"])
        return out

    @activates
    def unlinked_facts(self, since: str | None = None) -> list[Fact]:
        ids = self.store.unlinked_fact_ids(_since(since) if since else None)
        return self.load_facts(ids)

    @activates
    def list_facts(self, *, fact_class: type[Fact] | None = None, document_id: str | None = None,
                   status: str | None = None) -> list[Fact]:
        names = None
        if fact_class is not None:
            names = [stored_name(k) for k in self.fact_classes if issubclass(k, fact_class)] or \
                [stored_name(fact_class)]
        ids = self.store.fact_ids(document_id=document_id, status=status, classes=names)
        return self.load_facts(ids)

    # -- contradictions -------------------------------------------------------------------------------------

    @activates
    def contradictions(self, *, include_stale: bool = True, limit: int = 0) -> list[Contradiction]:
        """Open contradictions, newest first: pairs related by `contradicts` whose facts are both still current or
        contradicted."""
        moment = now()
        out = []
        rows = self.store.contradiction_relations()
        for r in rows:
            fact, other = self.load_fact(r["fact_id"]), self.load_fact(r["other_id"])
            if fact is None or other is None or not {fact.status, other.status} <= {"current", "contradicted"}:
                continue
            stale = any(f.valid_until is not None and f.valid_until < moment for f in (fact, other))
            if stale and not include_stale:
                continue
            out.append(Contradiction(fact, other, r["at"], stale))
            if limit and len(out) >= limit:
                break
        return out

    @activates
    def settle_contradiction(self, fact_id: str, other_id: str, *, keep: str, reason: str = "",
                             by: str | None = None) -> None:
        """Settle the open contradiction between two facts by picking a side. `keep` is one of the two ids, which
        retracts the other, or `both`, when the facts turn out not to conflict. The settlement is an event on each
        fact, with `reason` and `by` (who settled it)."""
        if keep not in (fact_id, other_id, "both"):
            raise ValueError(f"keep must be {fact_id}, {other_id}, or both")
        dropped = None if keep == "both" else (other_id if keep == fact_id else fact_id)
        data = {"how": "picked", "kept": keep, **({"reason": reason} if reason else {}), **({"by": by} if by else {})}
        with self.store.tx():  # the retract of the dropped side and its undo, together
            row = self.store.fact_row(dropped) if dropped else None
            if not self.store.settle(fact_id, other_id, dropped=dropped, **data):
                raise LookupError(f"no open contradiction between {fact_id} and {other_id}")
            if row is not None and row["status"] in ("current", "contradicted"):
                self._undo_changes(dropped)

    def _undo_changes(self, fact_id: str, seen: frozenset[str] = frozenset()) -> None:
        """Undo what a fact changed while it stood, now that it is retracted or no document quotes it. Its open
        contradictions are settled. Each fact it superseded, ended, or corrected is restored, with the end date it had
        before, unless a fact that is not retracted and that a document quotes still supersedes, ends, or corrects it.
        One that is retracted, or replaced with no quote left, has its own changes undone too. A fact from an older
        version of its document, and a `replaces` relation, are left alone. Call it only on a fact that is retracted
        or that no document quotes."""
        status = self.store.fact_row(fact_id)["status"]
        self._settle_pairs(fact_id, how=status)
        seen |= {fact_id}
        changed = ("supersedes", "ends", "corrects")
        for r in self.store.relations(fact_id):
            older = self.load_fact(r["other_id"]) if r["fact_id"] == fact_id and r["relation"] in changed else None
            gone = older is not None and (older.status == "retracted" or
                                          (older.status == "replaced" and not older.quotes))
            if gone and older.id not in seen:
                self._undo_changes(older.id, seen)
            if older is None or older.status not in ("superseded", "ended", "corrected"):
                continue
            if (self.store.fact_row(older.id)["revision"] or 0) < self.store.revision_count(older.document_id) \
                    and not self._quoted_elsewhere([older.id], older.document_id):
                continue  # no document states it now, as for a `replaced` fact
            holders = [h["fact_id"] for h in self.store.relations(older.id)
                       if h["other_id"] == older.id and h["relation"] in changed]
            quoted = {q["fact_id"] for q in self.store.quotes_of(holders)}
            if any(h["status"] != "retracted" and h["id"] in quoted for h in self.store.fact_rows(holders)):
                continue
            events = self.store.events_for(older.id)
            since = max((i for i, e in enumerate(events) if e["type"] == "fact.restored"), default=-1)
            first = next((json.loads(e["data"]) for e in events[since + 1:]
                          if e["type"] in ("fact.superseded", "fact.ended")), None)
            # The end date goes back first, so `restore` and its hooks see the fact as it will stand.
            given = older.valid_until
            back = first is not None and "previous_valid_until" in first  # not after a correction, or an older Factoid
            if back:
                until = first["previous_valid_until"]
                self.store.set_fields(older.id, valid_until=until)
                older.valid_until = parse_datetime(until) if until else None
            if run_step(older, "restore", reason=f"{fact_id} was {status}") is SKIPPED:
                if back:  # a `before_restore` hook kept it retired, with the end date it had
                    self.store.set_fields(older.id, valid_until=format_datetime(given) if given else None)
                continue
            for d in (json.loads(e["data"]) for e in events[since + 1:] if e["type"] == "fact.settled"):
                other = self.store.fact_row(d["other"]) if d.get("by") in holders else None
                if other is not None and other["status"] in ("current", "contradicted"):
                    self.store.relate(older.id, other["id"], "contradicts")
                    for side, with_ in ((older.id, other["id"]), (other["id"], older.id)):
                        self.store.set_status(side, "contradicted", "contradicted", with_=with_)

    @activates
    def stats(self, examples: int = 0) -> dict[str, Any]:
        """Counts for the store. With `examples`, also that many sample facts per fact class and the most connected
        entities per entity class."""
        counts = self.store.counts()
        standing = [*self.store.fact_ids(status="current"), *self.store.fact_ids(status="contradicted")]
        stale = sum(1 for start in range(0, len(standing), 500)  # 500 at a time, so memory stays bounded
                    for f in self.load_facts(standing[start:start + 500]) if f.valid_at() < 0.5)
        out = {
            **{k: counts[k] for k in ("documents", "documents_by_class", "facts", "facts_by_class",
                                      "entities_by_class", "facts_with_no_trait", "unlinked_mentions", "entities",
                                      "single_fact_entities")},
            "facts_past_expected_validity": stale,
            "open_contradictions": len(self.contradictions()),
        }
        if examples:
            out["examples"] = self._examples(examples)
        return out

    def _examples(self, n: int) -> dict[str, Any]:
        """Sample facts per fact class (current, with a trait, from different documents, of readable length) and the
        entities with the most facts per entity class."""
        rows = self.store.sample_facts()
        facts: dict[str, list[str]] = {}
        seen: dict[str, set[str]] = {}
        # One fact per document first, then more from the same documents when there are fewer documents than n.
        for spread in (True, False):
            for row in rows:
                picked = facts.setdefault(row["class"], [])
                docs = seen.setdefault(row["class"], set())
                if len(picked) >= n or row["text"] in picked or (spread and row["document_id"] in docs):
                    continue
                picked.append(row["text"])
                docs.add(row["document_id"])
        entities: dict[str, list[dict[str, Any]]] = {}
        for row in self.store.top_entities():
            picked_entities = entities.setdefault(row["class"], [])
            if len(picked_entities) < n:
                picked_entities.append({"name": row["name"], "facts": row["n"]})
        return {"facts": facts, "entities": entities}


def _call_log(setting: Any, path: Path | None) -> CallLog:
    """The call log `settings.call_log` names: a mode string, a per-workload dict, a `CallLog` subclass, or an
    instance."""
    if isinstance(setting, CallLog):
        return setting
    if isinstance(setting, type) and issubclass(setting, CallLog):
        return setting(path)
    return CallLog(path, mode=setting)


def _store(setting: Any, root: Path, data: Path, *, in_memory: bool, data_dir_given: bool) -> Any:
    """The store `settings.store` names. In memory, or with a data folder given (as evals and `--data-dir` do), a
    SQLite file in that folder, so a test run never writes to the project's shared store."""
    from .store import Store

    if in_memory:
        return Store(None)
    if setting is None or data_dir_given:
        return Store(data / "store.db")
    if hasattr(setting, "open"):
        return setting.open(root)
    return Store(setting.resolve(root))


def _recast(fact: Fact, klass: type[Fact]) -> Fact:
    fact.__class__ = klass
    return fact


def _windows(facts: list[Fact]) -> list[list[int]]:
    """The facts, by index and in order, cut into runs whose passages start within their document's
    `evidence_context` of each other, so one repair call can show the text before all of them (issue #38). A fact
    with no position in its document is a run of its own."""
    windows: list[list[int]] = []
    lo = hi = None
    for n, fact in enumerate(facts):
        start = _start(fact)
        reach = type(fact.document).evidence_context if fact.document is not None else 0
        if start is None or lo is None or hi is None or not windows or \
                facts[windows[-1][0]].document is not fact.document or max(hi, start) - min(lo, start) > reach:
            windows.append([n])
            lo = hi = start
            continue
        windows[-1].append(n)
        lo, hi = min(lo, start), max(hi, start)
    return windows


def _start(fact: Fact) -> int | None:
    """Where the fact's first cited passage starts in its own document, or None."""
    starts = [q.start for q in fact.quotes if q.start is not None and q.document_id == fact.document_id]
    return min(starts) if starts else None


def _add_context(fact: Fact, context: list[Mention]) -> list[Mention]:
    """Give the fact each `context` mention whose entity it does not link yet, and return those. Another document's
    context does not count, since it leaves with that document."""
    given = {m.document_id for m in context}
    linked = {m.entity_id for m in fact.mentions if m.entity_id and (m.document_id is None or m.document_id in given)}
    added = [replace(m) for m in context if m.entity_id not in linked]
    fact.mentions += added
    return added


def _judge_questions(method: Any) -> dict[str, Any]:
    from .judge import questions_of

    return questions_of(method)


def _fmt(value: datetime | None) -> str | None:
    return format_datetime(value) if value else None


def _parse(value: str | None) -> datetime | None:
    return parse_datetime(value) if value else None


def _since(value: str) -> str:
    units = {"d": "days", "h": "hours", "w": "weeks"}
    if value[:-1].isdigit() and value[-1] in units:
        return format_datetime(now() - timedelta(**{units[value[-1]]: int(value[:-1])}))
    return format_datetime(parse_datetime(value))


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = (sum(x * x for x in a) ** 0.5) * (sum(y * y for y in b) ** 0.5)
    return dot / norm if norm else 0.0


def _numbers(text: str) -> set[str]:
    """The numbers a sentence states, as digits: "1,200" and "1200" are one number. Words such as "two" are not."""
    return {n.replace(",", "") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}


def _durable(fact: Fact) -> bool:
    if fact.expires == "never":
        return True
    if fact.expires == "estimated" and fact.lifetime:
        long = sum(v for k, v in fact.lifetime.items()
                   if LIFETIME_RANGES.get(k, timedelta(0)) >= timedelta(days=30))
        return long >= 0.5
    return False
