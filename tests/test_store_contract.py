"""The store contract: every `Store` behavior, run against each backend.

SQLite always runs. Postgres runs when `FACTOID_TEST_POSTGRES_URL` names a database to test against; each test gets a
schema of its own and drops it after. For example:

    docker run -d --name factoid-pg-test -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 postgres:17
    FACTOID_TEST_POSTGRES_URL=postgresql://postgres:test@127.0.0.1:55432/postgres uv run pytest
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from factoid.store import Store

PG_URL = os.environ.get("FACTOID_TEST_POSTGRES_URL", "")
BACKENDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(
    not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run the store contract against Postgres"))]


def _drop(schema: str) -> None:
    import psycopg

    with psycopg.connect(PG_URL, autocommit=True) as conn:
        conn.execute(f'drop schema if exists "{schema}" cascade')


@pytest.fixture(params=BACKENDS)
def opener(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Callable[[], Any]]:
    """Opens a store on one backend; each call is a new connection to the same data, as another process would be."""
    opened: list[Any] = []
    if request.param == "sqlite":
        def open_store() -> Any:
            opened.append(Store(tmp_path / "store.db"))
            return opened[-1]
        yield open_store
    else:
        from factoid.postgres import PostgresStore

        schema = f"factoid_test_{uuid.uuid4().hex[:12]}"

        def open_store() -> Any:
            opened.append(PostgresStore(PG_URL, schema=schema))
            return opened[-1]
        try:
            yield open_store
        finally:
            for store in opened:
                store.close()
            _drop(schema)
        return
    for store in opened:
        store.close()


@pytest.fixture
def store(opener: Callable[[], Any]) -> Any:
    return opener()


def _doc(store: Any, id_: str = "doc_1", text: str = "Vega pays Orion. Orion ships.", **extra: Any) -> None:
    store.save_document(
        {"id": id_, "class": "Contract", "uri": f"files/{id_}.txt", "title": extra.get("title", id_.upper()),
         "source_datetime": "2025-01-01T00:00:00.000000Z", "metadata": {"k": 1}, "text": text,
         "content_hash": None},
        [{"n": 0, "start": 0, "end": 16, "speaker": None, "said_at": None},
         {"n": 1, "start": 17, "end": len(text), "speaker": "A", "said_at": None}],
        [{"id": f"{id_}_c0", "n": 0, "first_passage": 0, "last_passage": 1, "text": text, "situation": "s"}],
    )


def _fact(store: Any, id_: str, text: str, *, document_id: str = "doc_1", status: str = "current",
          traits: list[str] | None = None, entities: list[str | None] | None = None, **row: Any) -> None:
    store.save_fact(
        {"id": id_, "class": row.pop("cls", "Fact"), "text": text, "document_id": document_id,
         "chunk_id": f"{document_id}_c0", "status": status, "traits": traits or [], "trait_scores": {},
         "extracted_at": row.pop("extracted_at", "2025-02-01T00:00:00.000000Z"), "scores": {"x": 1}, **row},
        [{"document_id": document_id, "passage_n": 1, "start": 17, "end": 29, "text": "Orion ships.",
          "speaker": "A", "section": "1.2", "attrs": {"page": 2}},
         {"document_id": document_id, "passage_n": 0, "start": 0, "end": 16, "text": "Vega pays Orion."}],
        [{"text": f"name {e}", "kind": "org", "role": "about", "entity_id": e, "method": "key", "confidence": 0.5}
         for e in (entities or [])],
    )


def _entity(store: Any, id_: str, name: str, *, cls: str = "Company", kind: str | None = None,
            aliases: list[str] | None = None, keys: dict[str, str] | None = None) -> None:
    store.save_entity({"id": id_, "class": cls, "kind": kind, "name": name, "aliases": aliases or [],
                       "props": {"tier": 1}}, keys or {})


def _types(store: Any, subject: str) -> list[str]:
    return [e["type"] for e in store.events_for(subject)]


# -- documents --------------------------------------------------------------------------------------------------


def test_documents_save_read_and_finish(store):
    _doc(store)
    assert store.document_text("doc_1") == "Vega pays Orion. Orion ships."
    row = store.document_row("doc_1")
    assert row["class"] == "Contract" and row["uri"] == "files/doc_1.txt" and json.loads(row["metadata"]) == {"k": 1}
    assert "text" not in dict(row)
    assert store.chunk_row("doc_1_c0")["situation"] == "s"
    assert not store.has_document("doc_1", "h1")
    store.finish_document("doc_1", "h1")
    assert store.has_document("doc_1", "h1") and store.has_document("doc_1", "h1", "Contract", {"k": 1})
    assert not store.has_document("doc_1", "h1", "Memo") and not store.has_document("doc_1", "h1", None, {"k": 2})
    assert store.document_row("nope") is None and store.document_text("nope") is None
    _doc(store)  # saved again: replaced, not added
    assert [d["id"] for d in store.document_rows(["doc_1", "nope"])] == ["doc_1"]
    _doc(store, "doc_2", title="")
    assert store.document_titles(["doc_1", "doc_2", "nope"]) == {"doc_1": "DOC_1", "doc_2": "files/doc_2.txt"}
    assert store.all_document_ids() == ["doc_1", "doc_2"]
    assert _types(store, "doc_1") == ["document.saved", "document.saved"]


def test_revisions_are_numbered_and_facts_record_theirs(store):
    assert store.archive_revision("doc_1") is False
    _doc(store, text="first text")
    _fact(store, "f1", "Vega pays Orion.")
    assert store.fact_row("f1")["revision"] == 0
    assert store.archive_revision("doc_1") and store.archive_revision("doc_1")
    assert store.revision_count("doc_1") == 2
    _doc(store, text="second text")
    _fact(store, "f2", "Orion ships.")
    assert store.fact_row("f2")["revision"] == 2
    assert store.document_text("doc_1", 0) == "first text" and store.document_text("doc_1") == "second text"
    assert store.document_text("doc_1", 9) == "second text"
    assert [e["data"] for e in store.events_for("doc_1") if e["type"] == "document.revised"] == \
        ['{"revision": 1}', '{"revision": 2}']


def test_a_store_that_keeps_no_text_keeps_offsets_and_hashes(store):
    from factoid.store import text_hash

    _doc(store, text="text kept before the change")
    store.keep_text = False
    assert store.archive_revision("doc_1")
    _doc(store)
    _fact(store, "f1", "Vega pays Orion.")
    store.add_quotes("f1", [{"document_id": "doc_1", "passage_n": 0, "start": 0, "end": 4, "text": "Vega"}])
    store.add_quotes("f1", [{"document_id": "doc_1", "passage_n": 0, "start": 0, "end": 4, "text": None,
                             "text_hash": "kept"}])  # a quote read back from the store, saved again
    assert store.document_text("doc_1") is None and store.document_text("doc_1", 0) is None
    assert store.chunk_row("doc_1_c0")["text"] == "" and store.chunk_row("doc_1_c0")["situation"] == "s"
    assert [d["text"] for d in store.document_rows(["doc_1"])] == [""]
    quotes = store.quotes_of(["f1"])
    assert {q["text"] for q in quotes} == {""}
    assert [(q["start"], q["end"]) for q in quotes] == [(17, 29), (0, 16), (0, 4), (0, 4)]
    assert [q["text_hash"] for q in quotes] == [text_hash("Orion ships."), text_hash("Vega pays Orion."),
                                                text_hash("Vega"), "kept"]
    store.keep_text = True
    _fact(store, "f2", "Orion ships.")
    assert [(q["text"], q["text_hash"]) for q in store.quotes("f2")] == [
        ("Vega pays Orion.", text_hash("Vega pays Orion.")), ("Orion ships.", text_hash("Orion ships."))]


# -- facts ------------------------------------------------------------------------------------------------------


def test_facts_save_with_quotes_mentions_and_events(store):
    _doc(store)
    _entity(store, "e1", "Vega")
    _fact(store, "f1", "Vega pays Orion.", entities=["e1", None], valid_from="2025-01-01T00:00:00.000000Z",
          lifetime={"a few years": 1.0})
    row = store.fact_row("f1")
    assert row["text"] == "Vega pays Orion." and row["status"] == "current" and json.loads(row["traits"]) == []
    assert json.loads(row["lifetime"]) == {"a few years": 1.0} and row["valid_from"].startswith("2025")
    first_created = row["created_at"]
    quotes = store.quotes("f1")
    assert [q["passage_n"] for q in quotes] == [0, 1] and json.loads(quotes[1]["attrs"]) == {"page": 2}
    assert quotes[0]["attrs"] is None and quotes[1]["section"] == "1.2" and quotes[1]["end"] == 29
    assert [(m["entity_id"], m["confidence"]) for m in store.mentions("f1")] == [("e1", 0.5), (None, 0.5)]
    _fact(store, "f1", "Vega pays Orion.", entities=["e1"], restated="new version")
    assert store.fact_row("f1")["created_at"] == first_created and len(store.mentions("f1")) == 1
    assert _types(store, "f1") == ["fact.added", "fact.restated"]
    assert [e["data"] for e in store.events_for("e1")].count(json.dumps({"fact": "f1", "method": "key"})) == 2
    store.add_quotes("f1", [{"document_id": "doc_1", "passage_n": 5, "start": 0, "end": 1, "text": "V"}])
    assert [q["passage_n"] for q in store.quotes("f1")][-1] == 5
    assert store.fact_row("nope") is None and store.fact_rows(("f1", "nope"))[0]["id"] == "f1"
    assert [q["text"] for q in store.quotes_of(["f1"])] == ["Orion ships.", "Vega pays Orion.", "V"]
    assert [m["entity_id"] for m in store.mentions_of(["f1", "nope"])] == ["e1"]
    with store.tx() as db:  # a quote whose fact is saved between fact_parts' reads, on Postgres
        db.execute('insert into quotes (fact_id, document_id, passage_n, start, "end", text) values (?, ?, ?, ?, ?, ?)',
                   ("f9", "doc_1", 0, 0, 1, "V"))
        assert store.fact_parts(("f1", "f9", "nope")) == \
            (store.fact_rows(["f1"]), store.quotes_of(["f1"]), store.mentions_of(["f1"]))
    assert store.fact_parts(("f1", "f9", "nope")) == \
        (store.fact_rows(["f1"]), store.quotes_of(["f1"]), store.mentions_of(["f1"]))


def test_a_documents_quotes_and_context_belong_to_it(store):
    _doc(store)
    _doc(store, "doc_2")
    _entity(store, "e1", "Vega")
    _entity(store, "e2", "Lyra")
    _fact(store, "f1", "Vega pays Orion.", entities=["e1"])
    witness = {"document_id": "doc_2", "passage_n": 1, "start": 17, "end": 29, "text": "Orion ships."}
    store.add_quotes("f1", [witness])
    store.add_mentions([{"fact_id": "f1", "text": "Lyra", "role": "context", "entity_id": "e2", "method": "context",
                         "document_id": "doc_2"}])
    dated = {"source_datetime": "2024-06-01T00:00:00.000000Z", "valid_from": "2027-01-01T00:00:00.000000Z"}
    _fact(store, "f1", "Vega pays Orion.", entities=["e1"], restated="new version", **dated)  # doc_1's own rows only
    assert [q["document_id"] for q in store.quotes_of(["f1"])] == ["doc_2", "doc_1", "doc_1"]
    assert [(m["entity_id"], m["document_id"]) for m in store.mentions("f1")] == [("e2", "doc_2"), ("e1", None)]
    assert [r["id"] for r in store.facts_quoting("doc_2")] == ["f1"]
    store.add_mentions([{"fact_id": "f1", "text": "Vega", "role": "context", "entity_id": "e1", "method": "context"}])
    assert store.withdraw("f1", "doc_1", "withdrawn") == ["doc_2"]
    assert [(m["role"], m["document_id"]) for m in store.mentions("f1")] == [("context", "doc_2"), ("about", None)]
    row = store.fact_row("f1")
    moved = {"document_id": "doc_2", "chunk_id": "doc_2_c0", "revision": 0,
             "source_datetime": "2025-01-01T00:00:00.000000Z"}
    assert {k: row[k] for k in moved} == moved and row["valid_from"] == dated["valid_from"]  # its own start stays
    assert json.loads(store.events_for("f1")[-1]["data"]) == {"withdrawn": "doc_1", "reason": "withdrawn", **moved}
    assert store.withdraw("f1", "doc_2", "withdrawn") == [] and store.fact_row("f1")["document_id"] == "doc_2"
    assert store.quotes("f1") == [] and [m["entity_id"] for m in store.mentions("f1")] == ["e1"]


def test_dropping_context_takes_only_what_that_document_gave(store):
    _doc(store)
    _doc(store, "doc_2")
    _entity(store, "e2", "Lyra")
    _fact(store, "f1", "Vega pays Orion.")
    store.add_mentions([{"fact_id": "f1", "text": "Lyra", "role": "context", "entity_id": "e2", "method": "context",
                         "document_id": d} for d in ("doc_1", "doc_2", None)])
    store.drop_context("f1", "doc_1", ["e2"])  # one with no document is the fact's own document's
    assert [m["document_id"] for m in store.mentions("f1")] == ["doc_2"] and _types(store, "f1")[-1] == "fact.updated"
    store.drop_context("f1", "doc_1", ["e2"])  # none left: no event
    assert _types(store, "f1") == ["fact.added", "fact.updated"]
    store.add_mentions([{"fact_id": "f1", "text": "Lyra", "role": "context", "entity_id": "e2", "method": "context"}])
    store.withdraw("f1", "doc_2", "withdrawn")  # not the owner, so the context no document gave stays
    assert [m["document_id"] for m in store.mentions("f1")] == [None]


def test_a_store_made_before_witnesses_opens_and_keeps_them(tmp_path):
    old = sqlite3.connect(tmp_path / "store.db")
    old.execute("create table mentions (fact_id text not null, text text not null, kind text, "
                "role text not null default 'about', entity_id text, method text, confidence real)")
    old.close()
    store = Store(tmp_path / "store.db")
    store.add_mentions([{"fact_id": "f1", "text": "Lyra", "role": "context", "entity_id": "e2", "method": "context",
                         "document_id": "doc_2"}])
    assert [m["document_id"] for m in store.mentions("f1")] == ["doc_2"]


def test_status_fields_relations_and_replacement(store):
    _doc(store)
    for i in range(3):
        _fact(store, f"f{i}", f"fact {i}")
    store.set_status("f0", "superseded", "superseded", by="f1")
    store.set_fields("f1", valid_until="2026-01-01T00:00:00.000000Z")
    store.set_fields("f1")  # nothing to change
    with pytest.raises(ValueError):
        store.set_fields("f1", **{"x = 1; drop table facts; --": 1})
    store.relate("f1", "f0", "supersedes")
    store.relate("f1", "f0", "supersedes")  # once only
    store.replace_fact("f2", "f1", "changed", "2026-02-01T00:00:00.000000Z")
    store.replace_fact("f2", "f1", "changed", "2026-02-01T00:00:00.000000Z")  # the relation is replaced, not added
    store.replace_fact("f0", None, "dropped", "2026-02-01T00:00:00.000000Z")
    assert store.fact_row("f0")["status"] == "replaced" and store.fact_row("f2")["status"] == "replaced"
    assert store.fact_row("f1")["valid_until"] == "2026-01-01T00:00:00.000000Z"
    assert sorted((r["fact_id"], r["relation"], r["other_id"]) for r in store.relations("f1")) == \
        [("f1", "replaces", "f2"), ("f1", "supersedes", "f0")]
    assert _types(store, "f0") == ["fact.added", "fact.superseded", "fact.replaced"]
    assert json.loads(store.events_for("f2")[-1]["data"]) == {"reason": "changed", "by": "f1",
                                                              "replaced_at": "2026-02-01T00:00:00.000000Z"}
    assert _types(store, "f1")[-1] == "fact.updated"


def test_contradictions_settle(store):
    _doc(store)
    for id_ in ("a", "b", "c"):
        _fact(store, id_, f"fact {id_}", status="contradicted")
    store.relate("a", "b", "contradicts")
    store.relate("c", "a", "contradicts")
    assert [(r["fact_id"], r["other_id"]) for r in store.contradiction_relations()] == [("c", "a"), ("a", "b")]
    assert store.settle("a", "zzz") is False
    assert store.settle("b", "a", dropped="b", how="picked") is True
    assert store.fact_row("b")["status"] == "retracted"
    assert store.fact_row("a")["status"] == "contradicted"  # c still contradicts it
    assert store.settle("b", "a") is False
    store.relate("a", "b", "contradicts")  # contradicted again, then settled again: one settled row
    assert store.settle("a", "b")
    assert [r["relation"] for r in store.relations("b")] == ["settled"]
    assert store.fact_row("a")["status"] == "contradicted"
    assert [r["fact_id"] for r in store.contradiction_relations()] == ["c"]
    assert _types(store, "b").count("fact.settled") == 2



def test_relations_of_reads_either_side_once_in_the_order_made(store):
    store.relate("a", "b", "contradicts")
    store.relate("d", "e", "contradicts")
    store.relate("c", "a", "supersedes")
    store.relate("b", "c", "ends")
    assert [(r["fact_id"], r["other_id"], r["relation"]) for r in store.relations_of(["b", "a"])] == \
        [("a", "b", "contradicts"), ("c", "a", "supersedes"), ("b", "c", "ends")]
    assert store.relations_of([]) == []

def test_fact_queries(store):
    _doc(store, "doc_1", title="Supply")
    _doc(store, "doc_2", title="Lease")
    _entity(store, "e1", "Vega")
    _entity(store, "e2", "Orion")
    _fact(store, "f1", "Vega pays Orion monthly under the supply agreement, in dollars, by wire.",
          traits=["payment"], entities=["e1", "e2"], valid_from="2025-03-01T00:00:00.000000Z", cls="Term")
    _fact(store, "f2", "Orion ships.", entities=["e2", None], valid_from="2025-05-01T00:00:00.000000Z")
    _fact(store, "f3", "Vega leases.", document_id="doc_2", entities=["e1"], status="contradicted",
          valid_from="2025-04-01T00:00:00.000000Z")
    _fact(store, "f4", "Old news.", document_id="doc_2", entities=["e1"], status="superseded",
          extracted_at="2020-01-01T00:00:00.000000Z")
    assert store.fact_ids() == ["f1", "f2", "f3", "f4"]
    assert store.fact_ids(document_id="doc_2", status="contradicted") == ["f3"]
    assert store.fact_ids(classes=["Term"]) == ["f1"] and store.fact_ids(classes=[]) == []
    assert store.all_fact_ids() == ["f1", "f2", "f3", "f4"]
    assert store.standing_facts("doc_2") == {"Vega leases.": "f3"}
    assert store.standing_fact_ids_about(["e1", "e2"], outside="doc_2") == ["f1", "f2"]
    assert store.standing_fact_ids_about(["e1"], outside="doc_1") == ["f3"]
    assert store.fact_ids_about("e1") == ["f3", "f1"]  # newest first
    assert store.fact_ids_about("e1", include_retired=True) == ["f3", "f1", "f4"]
    assert store.fact_ids_about("e1", since="2025-03-15T00:00:00.000000Z") == ["f3"]
    assert store.fact_ids_about("e2", role="subject") == []
    assert store.linked_fact_ids("e1") == ["f1", "f3", "f4"]
    assert store.unlinked_fact_ids() == ["f2"] and store.unlinked_fact_ids("2099-01-01") == []
    assert store.documents_mentioning("e2") == ["doc_1"]
    assert sorted((r["other"], r["fact_id"]) for r in store.co_mentions("e1")) == [("e2", "f1")]
    listed = store.fact_list()
    assert [r["id"] for r in listed] == ["f1", "f2"] and listed[0]["title"] == "Supply"
    assert [r["id"] for r in store.fact_list(status="all", limit=3)] == ["f1", "f2", "f3"]
    assert [r["id"] for r in store.fact_list(status="all", document="Lease")] == ["f3", "f4"]
    assert [r["id"] for r in store.fact_list(status="all", document="doc_2.txt")] == ["f3", "f4"]
    assert [r["id"] for r in store.fact_list(trait="payment")] == ["f1"]
    assert store.fact_list(trait="pay") == []
    assert [r["text"][:4] for r in store.sample_facts()] == ["Vega"]  # 60 to 220 characters, current
    counts = store.counts()
    assert counts["documents"] == 2 and counts["documents_by_class"] == {"Contract": 2}
    assert counts["facts"] == {"contradicted": 1, "current": 2, "superseded": 1}
    assert counts["facts_by_class"] == {"Fact": 3, "Term": 1} and counts["entities"] == 2
    assert counts["facts_with_no_trait"] == 2 and counts["unlinked_mentions"] == 1
    assert counts["single_fact_entities"] == 0 and counts["entities_by_class"] == {"Company": 2}


# -- entities ---------------------------------------------------------------------------------------------------


def test_entities_keys_names_and_aliases(store):
    _entity(store, "e1", "Vega Corp", aliases=["Vega"], keys={"domain": " Vega.COM "})
    _entity(store, "e2", "Orion", cls="Entity", kind="org")
    _entity(store, "e3", "orion", cls="Entity", kind="org")
    assert store.entity_by_key("domain", "vega.com") == "e1" and store.entity_by_key("domain", "x") is None
    assert [r["id"] for r in store.entities_named("  ORION ")] == ["e2", "e3"]
    assert [r["id"] for r in store.entities_named("vega")] == ["e1"]  # by alias
    assert store.entities_named("veg") == []
    store.add_alias("e1", "VEGA")  # the same name, once
    store.add_alias("e1", "Vega Corp")
    store.add_alias("e1", "V.C.")
    store.add_alias("nope", "x")
    assert json.loads(store.entity_row("e1")["aliases"]) == ["Vega", "V.C."]
    store.save_entity_key("email", "a@vega.com", "e1")
    store.save_entity_key("email", "a@vega.com", "e2")  # a key belongs to its first entity
    assert store.entity_by_key("email", "A@vega.com") == "e1"
    store.update_entity("e2", name="Orion Ltd", aliases=["Orion"], props={"tier": 2}, reason="fix")
    assert store.entity_row("e2")["name"] == "Orion Ltd"
    assert [r["id"] for r in store.entities_of_classes(["Company"])] == ["e1"]
    assert [r["id"] for r in store.entity_rows(["e1", "e2", "x"])] == ["e1", "e2"] or \
        sorted(r["id"] for r in store.entity_rows(["e1", "e2", "x"])) == ["e1", "e2"]
    assert store.all_entity_ids() == ["e1", "e2", "e3"]
    assert _types(store, "e1") == ["entity.created", "entity.aliased"]
    assert _types(store, "e2") == ["entity.created", "entity.updated"]


def test_entity_lists_and_counts(store):
    _doc(store)
    _entity(store, "e1", "Vega", aliases=["Big V"])
    _entity(store, "e2", "Acme", cls="Entity", kind="org")
    _entity(store, "e3", "Bolt", cls="Entity", kind="tool")
    _fact(store, "f1", "x", entities=["e1", "e2"])
    _fact(store, "f2", "y", entities=["e1"])
    assert [(r["id"], r["facts"]) for r in store.entity_list()] == [("e1", 2), ("e2", 1), ("e3", 0)]
    assert [r["name"] for r in store.entity_list(by="name")] == ["Acme", "Bolt", "Vega"]
    assert [r["id"] for r in store.entity_list(class_name="Entity", limit=1)] == ["e2"]
    assert [r["id"] for r in store.entity_list(name="big")] == ["e1"]
    assert [(r["kind"], r["entities"], r["facts"]) for r in store.kind_counts()] == [("org", 1, 1), ("tool", 1, 0)]
    assert [(r["name"], r["n"]) for r in store.top_entities()] == [("Vega", 2), ("Acme", 1)]
    assert store.counts()["single_fact_entities"] == 1


def test_merge_and_split(store):
    _doc(store)
    _entity(store, "keep", "Vega", keys={"domain": "vega.com"})
    _entity(store, "gone", "Vega Inc", keys={"domain": "vegainc.com"})
    _fact(store, "f1", "x", entities=["gone"])
    _fact(store, "f2", "y", entities=["gone"])
    assert store.merge_entities("keep", "gone", "same company") == ["f1", "f2"]
    assert store.entity_row("gone")["id"] == "keep"  # follows the merge
    assert store.entity_by_key("domain", "vegainc.com") == "keep"
    assert store.linked_fact_ids("keep") == ["f1", "f2"] and store.entity_list()[0]["facts"] == 2
    _entity(store, "new", "Vega Labs")
    assert store.move_mentions("keep", "new", ["f2", "f9"], "different") == ["f2"]
    assert store.move_mentions("keep", "new", [], "nothing") == []
    assert store.linked_fact_ids("new") == ["f2"]
    assert _types(store, "keep")[-3:] == ["entity.merged", "entity.split", "entity.split"]


def test_add_mentions_links_facts_with_events(store):
    _doc(store)
    _entity(store, "e1", "Vega")
    _fact(store, "f1", "x")
    store.add_mentions([{"fact_id": "f1", "text": "Vega", "kind": "org", "role": "about", "entity_id": "e1",
                         "method": "claim", "confidence": 0.9}])
    store.add_mentions([])
    assert [(m["entity_id"], m["method"]) for m in store.mentions("f1")] == [("e1", "claim")]
    assert json.loads(store.events_for("e1")[-1]["data"]) == {"fact": "f1", "method": "claim"}


# -- events and export cursors ---------------------------------------------------------------------------------


def test_events_and_cursors(store):
    assert store.last_event() == 0 and store.cursor("w") == 0
    _doc(store)
    _fact(store, "f1", "x")
    last = store.last_event()
    assert last == 2
    assert [e["seq"] for e in store.events_after(0)] == [1, 2]
    assert [e["type"] for e in store.events_after(1)] == ["fact.added"]
    assert [e["seq"] for e in store.events_after(0, until=1)] == [1]
    assert [e["seq"] for e in store.events_after(0, limit=1)] == [1]
    store.set_cursor("w", 2)
    store.set_cursor("w", 1)  # a slower run cannot move it back
    assert store.cursor("w") == 2 and store.cursor("other") == 0
    with store.exporting("w"):
        pass


def test_query_and_one_take_question_marks(store):
    _doc(store)
    assert store.one("select count(*) as n from documents where id = ?", ("doc_1",))["n"] == 1
    assert [dict(r)["id"] for r in store.query("select id from documents where title like '%OC%'")] == ["doc_1"]
    assert store.one("select id from documents where id = ?", ("x",)) is None


def test_a_failed_write_leaves_nothing(opener):
    store = opener()
    _doc(store)
    with pytest.raises(KeyError):
        store.save_fact({"id": "f1", "class": "Fact", "text": "x", "document_id": "doc_1", "extracted_at": "t"},
                        [{"document_id": "doc_1"}], [])  # a quote missing its fields fails halfway
    assert store.fact_row("f1") is None and store.events_for("f1") == []
    _fact(store, "f1", "x")  # and a later write still commits
    assert opener().fact_row("f1") is not None


def test_writes_commit_after_a_write_sent_through_query(opener):
    store = opener()
    store.query("insert into export_cursors (name, seq, at) values ('x', 1, 'now') returning name")
    store.set_cursor("y", 2)
    assert opener().cursor("y") == 2


# -- many writers ------------------------------------------------------------------------------------------------


def test_many_writers_number_events_in_commit_order(opener):
    """Writers on their own connections (as separate processes are) while a reader keeps reading the log the way an
    export does: every event up to the last one it sees is already there, so an export never skips one."""
    setup = opener()
    _doc(setup)
    writers, per_writer = 6, 15
    stores = [opener() for _ in range(writers)]
    reader = opener()
    done = threading.Event()
    problems: list[str] = []

    def write(n: int) -> None:
        try:
            for i in range(per_writer):
                _fact(stores[n], f"f{n}_{i}", f"fact {n} {i}")
                stores[n].add_alias("e_shared", f"alias {n} {i}")
        except Exception as err:  # pragma: no cover - reported below
            problems.append(repr(err))

    def read() -> None:
        while not done.is_set():
            last = reader.last_event()
            seqs = [e["seq"] for e in reader.events_after(0, until=last)]
            if seqs != list(range(1, last + 1)):
                problems.append(f"read up to {last} but saw {len(seqs)} events")
                return

    _entity(setup, "e_shared", "Shared")
    threads = [threading.Thread(target=write, args=(n,)) for n in range(writers)]
    watcher = threading.Thread(target=read)
    watcher.start()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    done.set()
    watcher.join()
    assert problems == []
    total = 2 + writers * per_writer * 2  # document and entity, then a fact and an alias each time
    assert setup.last_event() == total
    assert [e["seq"] for e in setup.events_after(0)] == list(range(1, total + 1))
    # Every alias survived: each was added inside the write that read the list, so none overwrote another.
    assert len(json.loads(setup.entity_row("e_shared")["aliases"])) == writers * per_writer


def test_export_runs_take_turns(opener):
    first, second = opener(), opener()
    order: list[str] = []
    inside = threading.Event()

    def run() -> None:
        with first.exporting("w"):
            order.append("first in")
            inside.set()
            threading.Event().wait(0.3)
            order.append("first out")

    t = threading.Thread(target=run)
    t.start()
    inside.wait(5)
    with second.exporting("w"):
        order.append("second in")
    t.join()
    assert order == ["first in", "first out", "second in"]


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_export_lets_go_of_its_lock_behind_a_pooler(monkeypatch):
    import psycopg

    from factoid.postgres import PostgresStore

    connect, schema = psycopg.connect, f"factoid_test_{uuid.uuid4().hex[:12]}"
    servers = [connect(PG_URL, autocommit=True) for _ in range(2)]

    class Pooled:
        """A pooler in transaction mode: each statement outside a transaction runs on the next of its two server
        connections, which stay open when the client closes."""

        def __init__(self) -> None:
            self.turn, self.pinned = 0, None

        def __enter__(self) -> Pooled:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def execute(self, *args: Any) -> Any:
            if self.pinned is None:
                self.turn ^= 1
            return (self.pinned or servers[self.turn]).execute(*args)

        def transaction(self) -> Any:
            from contextlib import contextmanager

            @contextmanager
            def pinned() -> Iterator[None]:
                self.turn ^= 1
                self.pinned = servers[self.turn]
                try:
                    with self.pinned.transaction():
                        yield
                finally:
                    self.pinned = None
            return pinned()

    pooled, direct = PostgresStore(PG_URL, schema=schema), PostgresStore(PG_URL, schema=schema)
    done = threading.Event()
    try:
        monkeypatch.setattr(psycopg, "connect", lambda *a, **k: Pooled())
        with pooled.exporting("w"):
            pass
        monkeypatch.setattr(psycopg, "connect", connect)
        threading.Thread(target=lambda: (direct.exporting("w").__enter__(), done.set()), daemon=True).start()
        assert done.wait(5)  # the next run takes the lock
    finally:
        for conn in servers:
            conn.close()
        pooled.close()
        direct.close()
        _drop(schema)


def _traced(monkeypatch: pytest.MonkeyPatch, path: Path) -> Callable[[], tuple[int, int]]:
    """Trace every psycopg connection made from here on. The function returned gives how many connections were made
    and how many round trips they made, each ended by the server's ReadyForQuery."""
    import psycopg
    from psycopg import pq

    connect, made = psycopg.connect, []

    def traced(*args: Any, **kwargs: Any) -> Any:
        conn = connect(*args, **kwargs)
        log = open(path, "a")  # noqa: SIM115 - libpq writes to it until the count
        conn.pgconn.trace(log.fileno())
        conn.pgconn.set_trace_flags(pq.Trace.SUPPRESS_TIMESTAMPS)
        made.append((conn, log))
        return conn

    def count() -> tuple[int, int]:
        for conn, log in made:
            conn.pgconn.untrace()
            log.close()
        return len(made), path.read_text().count("\tReadyForQuery")

    monkeypatch.setattr(psycopg, "connect", traced)
    return count


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_store_and_index_each_set_up_in_one_round_trip(monkeypatch, tmp_path):
    from factoid.postgres import PostgresIndex, PostgresStore

    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    trips = _traced(monkeypatch, tmp_path / "trace")
    store, index = PostgresStore(PG_URL, schema=schema), PostgresIndex(PG_URL, schema=schema)
    try:
        index.delete("facts", ["f1"])  # the index connects on first use: its setup, then the delete
        assert trips() == (2, 3)
    finally:
        store.close()
        index.close()
        _drop(schema)


def _postgres_app(schema: str, root: Path, settings: Any = None) -> Any:
    """An app whose settings name a Postgres store and index in one schema. Apps built from the same settings share
    its index, as apps from one `settings.py` do."""
    from factoid import Factoid, Settings
    from factoid.postgres import PostgresIndex
    from factoid.stores import Postgres

    class Project(Settings):
        store = Postgres(PG_URL, schema=schema)
        search = PostgresIndex(PG_URL, schema=schema)
        call_log = "none"

    return Factoid(settings or Project, root=root, documents=[], entities=[], facts=[])


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_reads_any_number_of_ids_in_one_round_trip(monkeypatch, tmp_path):
    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    first = _postgres_app(schema, tmp_path)
    _doc(first.store)
    _entity(first.store, "e1", "Vega")
    _fact(first.store, "f1", "Vega pays Orion.", entities=["e1"])
    first.store.close()
    trips = _traced(monkeypatch, tmp_path / "trace")
    app = _postgres_app(schema, tmp_path)  # the store and the index set up: two round trips
    try:
        ids = ["f1", *(f"nope{i}" for i in range(600))]
        [fact] = app.load_facts(ids)
        assert [q.text for q in fact.quotes] == ["Vega pays Orion.", "Orion ships."]
        assert [m.entity_id for m in fact.mentions] == ["e1"]
        assert [r["id"] for r in app.store.entity_rows(["e1", *ids])] == ["e1"]
        assert [r["id"] for r in app.store.fact_keys([*(f"nope{i}" for i in range(1499)), "f1"])] == ["f1"]
        assert trips() == (1, 5)
    finally:
        app.store.close()
        _drop(schema)


def test_postgres_fact_parts_reuses_active_write_pipeline():
    """Inside `store.tx()`, `fact_parts` queues onto the active pipeline instead of opening a nested one."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    from factoid.postgres import PostgresStore

    events: list[str] = []

    class FakeResult:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[dict[str, Any]]:
            return self._rows

    class FakeConn:
        def __init__(self, pipeline_status: int) -> None:
            self.pgconn = SimpleNamespace(pipeline_status=pipeline_status)

        @contextmanager
        def pipeline(self):
            events.append("pipeline_enter")
            yield
            events.append("pipeline_exit")

        def execute(self, sql: str, params: Any = ()) -> FakeResult:
            events.append(sql.split("from ")[1].split()[0] if "from " in sql else "path")
            if "from facts" in sql:
                return FakeResult([{"id": "f1"}])
            return FakeResult([{"fact_id": "f1", "_n": 1}, {"fact_id": "f9", "_n": 2}])

    store = PostgresStore.__new__(PostgresStore)
    store.schema = "factoid"
    for status, expected in [(0, ["pipeline_enter", "path", "facts", "quotes", "mentions", "pipeline_exit"]),
                             (1, ["facts", "quotes", "mentions"])]:
        events.clear()
        conn = FakeConn(status)
        store._reading = contextmanager(lambda conn=conn: (yield conn))
        rows, quotes, mentions = store.fact_parts(["f1", "f9"])
        assert [r["id"] for r in rows] == ["f1"]
        assert [q["fact_id"] for q in quotes] == ["f1"]
        assert [m["fact_id"] for m in mentions] == ["f1"]
        assert events == expected


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_index_on_the_store_database_and_schema_uses_the_store_connection(monkeypatch, tmp_path):
    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    trips = _traced(monkeypatch, tmp_path / "trace")
    app = _postgres_app(schema, tmp_path)
    try:
        app.index.upsert("facts", [{"id": "f1", "text": "Vega pays Orion", "vector": [1.0, 0.0]}])
        assert app.index.bm25("facts", "Vega", 3) == app.index.nearest("facts", [1.0, 0.0], 3) == ["f1"]
        assert app.index.vectors("facts", ["f1"]) == {"f1": [1.0, 0.0]}
        assert trips()[0] == 1
    finally:
        app.store.close()
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_writes_take_one_round_trip_each(monkeypatch, tmp_path):
    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    trips = _traced(monkeypatch, tmp_path / "trace")
    app = _postgres_app(schema, tmp_path)  # the store and the index set up: two round trips
    try:
        app.index.delete("facts", ["f0"])
        _doc(app.store)
        _fact(app.store, "f1", "Vega pays Orion.", entities=["e1", None])
        app.index.upsert("facts", [{"id": "f1", "text": "Vega pays Orion", "vector": [1.0, 0.0]}])
        assert trips() == (1, 6)
    finally:
        app.store.close()
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_index_first_used_inside_a_store_write(tmp_path):
    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    app = _postgres_app(schema, tmp_path)
    try:
        with app.store.tx():  # as a trait hook in a retract may
            app.index.upsert("facts", [{"id": "f1", "text": "Vega pays Orion", "vector": [1.0, 0.0]}])
        assert app.index.bm25("facts", "Vega", 3) == ["f1"]
    finally:
        app.store.close()
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_index_whose_setup_fails_stays_unshared():
    from factoid.postgres import PostgresIndex, PostgresStore

    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    store, index = PostgresStore(PG_URL, schema=schema), PostgresIndex(PG_URL, schema=schema)
    execute, lock = store._conn.execute, index._lock

    def no_pgvector(sql: str, *args: Any) -> Any:
        if "create extension" in sql:
            raise RuntimeError("extension vector is not available")
        return execute(sql, *args)

    store._conn.execute = no_pgvector
    try:
        with pytest.raises(RuntimeError, match="vector"):
            index._share(store)
        assert index._store is None and index._lock is lock
    finally:
        store._conn.execute = execute
        store.close()
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_index_writes_fail_as_the_store_writes_do_after_a_server_restart(tmp_path):
    import psycopg

    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    app = _postgres_app(schema, tmp_path)
    try:
        app.index.upsert("facts", [{"id": "f1", "text": "Vega pays Orion", "vector": [1.0, 0.0]}])
        with psycopg.connect(PG_URL, autocommit=True) as admin:  # as a server restart does
            admin.execute("select pg_terminate_backend(%s, 5000)", (app.store._conn.info.backend_pid,))
        with pytest.raises(psycopg.OperationalError):
            app.store.set_cursor("a", 1)
        with pytest.raises(psycopg.OperationalError):
            app.index.upsert("facts", [{"id": "f2", "text": "Orion pays Vega", "vector": [0.0, 1.0]}])
        with pytest.raises(psycopg.OperationalError):
            app.index.delete("facts", ["f1"])
        again = _postgres_app(schema, tmp_path, app.settings)  # a new app after the restart: the index follows it
        again.index.upsert("facts", [{"id": "f2", "text": "Orion pays Vega", "vector": [0.0, 1.0]}])
        assert again.index.bm25("facts", "Orion", 3) == ["f1", "f2"]
        again.store.close()
    finally:
        app.store.close()
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_index_shared_by_two_apps_keeps_working_when_the_first_store_closes(tmp_path):
    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    first = _postgres_app(schema, tmp_path)
    second = _postgres_app(schema, tmp_path, first.settings)
    try:
        first.index.upsert("facts", [{"id": "f1", "text": "Vega pays Orion", "vector": [1.0, 0.0]}])
        first.store.close()
        assert second.index.bm25("facts", "Vega", 3) == ["f1"]
    finally:
        second.store.close()
        second.index.close()
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_store_closes_after_a_write_on_another_thread_ends(tmp_path):
    from factoid.postgres import PostgresStore

    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    store = PostgresStore(PG_URL, schema=schema)
    closed = threading.Event()
    closer = threading.Thread(target=lambda: (store.close(), closed.set()))
    try:
        with store.tx() as db:
            closer.start()
            closed.wait(0.3)  # long enough for a close that does not wait
            db.execute("select 1")
        closer.join()
        assert closed.is_set()
    finally:
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_write_far_larger_than_the_send_buffer_lands(tmp_path):
    """A write's statements are sent together. With a small client send buffer, a write of about 1 MB must reach the
    server whole before the client waits for an answer, or both sides wait for each other."""
    import psycopg

    from factoid.postgres import PostgresStore

    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    store = PostgresStore(PG_URL, schema=schema)
    sock = socket.socket(fileno=store._conn.pgconn.socket)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
    sock.detach()

    def send() -> None:
        with store.tx() as db:  # one statement of about 1 MB, the write's last
            db.execute("insert into export_cursors (name, seq, at) values ('x', 1, ?)", ("x" * 1_000_000,))

    write = threading.Thread(target=send, daemon=True)
    with psycopg.connect(PG_URL, autocommit=True) as holder:  # the server stops reading while the write waits for it
        holder.execute("select pg_advisory_lock(%s)", (store._write_key,))
        write.start()
        write.join(1)
        holder.execute("select pg_advisory_unlock(%s)", (store._write_key,))
    write.join(20)
    try:
        assert not write.is_alive()
        assert store.one("select length(at) as n from export_cursors")["n"] == 1_000_000
    finally:
        if write.is_alive():  # free the schema's locks, so it can be dropped
            with psycopg.connect(PG_URL, autocommit=True) as conn:
                conn.execute("select pg_terminate_backend(%s)", (store._conn.info.backend_pid,))
        else:
            store.close()
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_write_raises_its_own_error_when_the_rollback_fails():
    import psycopg

    from factoid.postgres import PostgresStore

    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    store = PostgresStore(PG_URL, schema=schema)
    execute = store._conn.execute

    def broken(sql: str, *args: Any) -> Any:  # the connection breaks as the write ends
        if sql == "rollback":
            raise psycopg.OperationalError("server closed the connection")
        return execute(sql, *args)

    try:
        with pytest.raises(ValueError, match="the write's own"), store.tx():
            store.set_cursor("a", 1)
            store._conn.execute = broken
            raise ValueError("the write's own error")
        store._conn.execute = execute
        with pytest.raises(psycopg.OperationalError):  # nothing commits the failed write's rows later
            store.set_cursor("b", 1)
        fresh = PostgresStore(PG_URL, schema=schema)
        assert fresh.query("select name from export_cursors") == []
        fresh.close()
    finally:
        store._conn.execute = execute
        store.close()
        _drop(schema)


def _until(done: Callable[[], bool]) -> bool:
    """Whether `done()` comes true, polled for up to ten seconds, so a test that would hang fails instead."""
    for _ in range(1000):
        if done():
            return True
        threading.Event().wait(0.01)
    return False


def _waiting(holder: Any, sql: str) -> int:
    """How many sessions running `sql` wait on a lock."""
    return holder.execute("select count(*) from pg_stat_activity where query = %s and wait_event_type = 'Lock'",
                          (sql,)).fetchone()[0]


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_store_reads_while_two_reads_wait():
    import psycopg

    from factoid.postgres import PostgresStore

    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    store = PostgresStore(PG_URL, schema=schema)
    key = uuid.uuid4().int >> 65
    waits = f"select 1 as n from pg_advisory_xact_lock_shared({key})"  # until the holder lets go
    third = threading.Event()
    with psycopg.connect(PG_URL, autocommit=True) as holder:
        holder.execute("select pg_advisory_lock(%s)", (key,))
        held = [threading.Thread(target=store.one, args=(waits,)) for _ in range(2)]
        for thread in held:
            thread.start()
        try:
            assert _until(lambda: _waiting(holder, waits) == 2)  # one on the store's own connection, one on another
            threading.Thread(target=lambda: (store.one("select 1"), third.set()), daemon=True).start()
            assert third.wait(10) and all(thread.is_alive() for thread in held)
        finally:
            holder.execute("select pg_advisory_unlock(%s)", (key,))
            for thread in held:
                thread.join()
            store.close()
            _drop(schema)


def test_a_read_inside_a_write_sees_it_while_another_write_waits(opener):
    store, waiting, seen = opener(), threading.Event(), []

    def other() -> None:
        waiting.set()
        store.set_cursor("b", 1)  # waits for the write below

    other_write = threading.Thread(target=other)
    with store.tx():
        store.set_cursor("a", 1)
        other_write.start()
        assert waiting.wait(10)
        seen.append(store.cursor("a"))
    other_write.join()
    assert seen == [1]


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_index_shared_by_two_apps_reads_while_the_first_store_waits_to_close(tmp_path):
    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    first = _postgres_app(schema, tmp_path)
    second = _postgres_app(schema, tmp_path, first.settings)
    inside, release, closing, read = threading.Event(), threading.Event(), threading.Event(), threading.Event()
    found: list[Any] = []

    def write() -> None:
        with first.store.tx():
            first.index.upsert("facts", [{"id": "f2", "text": "Vega ships", "vector": [0.0, 1.0]}])
            inside.set()
            release.wait()

    def close() -> None:
        closing.set()
        first.store.close()  # waits for the write

    def search() -> None:
        found.extend([first.store.last_event(), second.index.bm25("facts", "Vega", 3)])
        read.set()

    writer, closer = threading.Thread(target=write), threading.Thread(target=close)
    try:
        first.index.upsert("facts", [{"id": "f1", "text": "Vega pays Orion", "vector": [1.0, 0.0]}])
        writer.start()
        assert inside.wait(10)
        closer.start()
        assert closing.wait(10)
        threading.Thread(target=search, daemon=True).start()
        assert read.wait(10) and found[1] == ["f1"]  # no wait for the write, and none of what it has not committed
    finally:
        release.set()
        for thread in (writer, closer):
            if thread.ident:
                thread.join()
        second.store.close()
        second.index.close()
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_store_close_waits_for_reads_and_another_close_and_leaves_no_connection_open(monkeypatch):
    import psycopg

    from factoid.postgres import PostgresStore

    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    keys = [uuid.uuid4().int >> 65 for _ in range(2)]
    waits = [f"select 1 as n from pg_advisory_xact_lock_shared({key})" for key in keys]  # until the holder lets go
    connect, made, rows, first = psycopg.connect, [], [], []
    inside, release, closing = threading.Event(), threading.Event(), threading.Event()

    def recorded(*args: Any, **kwargs: Any) -> Any:
        made.append(connect(*args, **kwargs))
        return made[-1]

    with connect(PG_URL, autocommit=True) as holder:
        for key in keys:
            holder.execute("select pg_advisory_lock(%s)", (key,))
        monkeypatch.setattr(psycopg, "connect", recorded)
        store = PostgresStore(PG_URL, schema=schema)

        def write() -> None:
            with store.tx():
                inside.set()
                release.wait()

        def close() -> None:
            store.close()
            first.append([conn.closed for conn in made])  # before the second close can tidy up after it

        def close_again() -> None:
            closing.set()
            store.close()

        writer = threading.Thread(target=write, daemon=True)
        readers = [threading.Thread(target=lambda sql=sql: rows.append(store.one(sql)), daemon=True) for sql in waits]
        closers = [threading.Thread(target=close, daemon=True), threading.Thread(target=close_again, daemon=True)]
        writer.start()
        try:
            assert inside.wait(10)
            for reader in readers:
                reader.start()  # on read connections, since the store's own is busy
            assert _until(lambda: sum(_waiting(holder, sql) for sql in waits) == 2)
            closers[0].start()
            release.set()  # the write ends: the first close closes the store's own connection, then waits for reads
            assert _until(lambda: made[0].closed)
            closers[1].start()
            assert closing.wait(10)
            for key, reader in zip(keys, readers):  # one at a time, so two closes waiting could each get one
                holder.execute("select pg_advisory_unlock(%s)", (key,))
                reader.join(10)
        finally:
            release.set()
            holder.execute("select pg_advisory_unlock_all()")
        for thread in (writer, *readers, *closers):
            thread.join(10)
    try:
        assert not any(closer.is_alive() for closer in closers)
        assert rows == [{"n": 1}, {"n": 1}]
        assert first == [[True, True, True]]  # the store's own, and the two the reads used
        with pytest.raises(psycopg.OperationalError):
            store.one("select 1")
        assert len(made) == 3  # a read after close opens no connection
    finally:
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_store_and_index_find_their_tables_on_sessions_a_pooler_hands_over(monkeypatch, tmp_path):
    """A pooler in transaction mode may run each transaction on another server connection, whose session searches
    elsewhere and holds no prepared statement: here every connection's session is reset so after each call."""
    import psycopg

    from factoid.postgres import PostgresIndex

    connect, made = psycopg.connect, []
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: made.append(connect(*a, **k)) or made[-1])

    def handed_over() -> None:
        for conn in made:
            if not conn.closed:
                conn.pgconn.exec_(b"set search_path to public; deallocate all")  # unseen by the driver, as a pooler's

    schema, own = (f"factoid_test_{uuid.uuid4().hex[:12]}" for _ in range(2))
    app, index = _postgres_app(schema, tmp_path), PostgresIndex(PG_URL, schema=own)
    with connect(PG_URL) as fresh:  # setup sets the path for its own transaction, so no session keeps it
        assert app.store._conn.execute("show search_path").fetchone()["search_path"] == \
            fresh.execute("show search_path").fetchone()[0]
    inside, release = threading.Event(), threading.Event()

    def write() -> None:  # holds the store's connection, so a read opens one of its own
        with app.store.tx():
            inside.set()
            release.wait(10)

    try:
        _doc(app.store)
        handed_over()
        _fact(app.store, "f1", "Vega pays Orion.")
        handed_over()
        for _ in range(8):  # past the driver's threshold for preparing a statement
            assert [fact.id for fact in app.load_facts(["f1"])] == ["f1"]
            handed_over()
        for shared in (app.index, index):  # on the store's connections, and on its own
            handed_over()
            shared.upsert("facts", [{"id": "f1", "text": "Vega pays", "vector": [1.0, 0.0]}])
            handed_over()
            for _ in range(8):  # past the driver's threshold for preparing a statement
                assert shared.bm25("facts", "Vega", 5) == ["f1"]
                handed_over()
                assert shared.nearest("facts", [1.0, 0.0], 5) == ["f1"]
                handed_over()
            shared.delete("facts", ["f1"])
        handed_over()
        for _ in range(2):  # on a read connection, opened and then handed over
            writer = threading.Thread(target=write)
            writer.start()
            assert inside.wait(10)
            assert app.store.one("select count(*) as n from facts")["n"] == 1
            release.set()
            writer.join()
            inside.clear(), release.clear()
            handed_over()
    finally:
        release.set()
        index.close()
        app.store.close()
        _drop(schema)
        _drop(own)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_store_reads_again_after_the_server_drops_its_connections():
    import psycopg

    from factoid.postgres import PostgresStore

    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    store = PostgresStore(PG_URL, schema=schema)
    pid = "select pg_backend_pid() as pid"
    inside, release = threading.Event(), threading.Event()

    def write() -> None:
        with store.tx():
            inside.set()
            release.wait()

    def drop(*pids: int) -> None:  # as a server restart does
        with psycopg.connect(PG_URL, autocommit=True) as admin:
            admin.execute("select pg_terminate_backend(p, 5000) from unnest(%s::int[]) p", (list(pids),))

    def read_again() -> int:  # the first read after a drop may fail; the one after it works
        with suppress(psycopg.OperationalError):
            store.one("select 1")
        return store.one(pid)["pid"]

    writer, idle = threading.Thread(target=write), []
    try:
        writer.start()
        assert inside.wait(10)
        threading.Thread(target=lambda: idle.append(store.one(pid)["pid"]), daemon=True).start()
        assert _until(lambda: idle)  # read on a read connection, since the store's own is busy
        release.set()
        writer.join()
        drop(idle[0], store.one(pid)["pid"])  # that one, now idle, and the store's own
        drop(read_again())  # the new read connection
        assert read_again()
    finally:
        release.set()
        store.close()
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_store_closes_after_idle_read_connections_fail_to_close():
    import psycopg

    from factoid.postgres import _READERS, PostgresStore

    class Broken:  # an idle read connection whose socket broke
        closed = False

        def close(self) -> None:
            raise OSError("broken socket")

    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    store = PostgresStore(PG_URL, schema=schema)
    for _ in range(_READERS):
        store._readers.get()
        store._readers.put(Broken())
    try:
        with psycopg.connect(PG_URL, autocommit=True) as admin:  # as a server restart does
            admin.execute("select pg_terminate_backend(%s, 5000)", (store._conn.info.backend_pid,))
        with pytest.raises(psycopg.OperationalError):  # the read's own error, not the close's
            store.one("select 1")
        closer = threading.Thread(target=store.close, daemon=True)
        closer.start()
        closer.join(10)
        assert not closer.is_alive()
    finally:
        _drop(schema)


@pytest.mark.skipif(not PG_URL, reason="set FACTOID_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_index_shares_the_next_app_store_when_the_first_closed_before_a_search(monkeypatch, tmp_path):
    schema = f"factoid_test_{uuid.uuid4().hex[:12]}"
    trips = _traced(monkeypatch, tmp_path / "trace")
    first = _postgres_app(schema, tmp_path)
    first.store.close()
    second = _postgres_app(schema, tmp_path, first.settings)
    try:
        assert second.index.bm25("facts", "Vega", 3) == []
        assert trips()[0] == 2  # one for each app's store, and none for the index
    finally:
        second.store.close()
        second.index.close()
        _drop(schema)
