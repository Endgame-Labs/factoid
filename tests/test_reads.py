import io
import json
import threading
import urllib.request

import pytest
from test_mcp import _call, _data, _session
from test_pipeline import Contract, build

from factoid import api
from factoid.dates import DateError, parse_datetime
from factoid.mcp_server import Server
from factoid.serve import make_server

TEXT = ("Vega's liability to Orion is capped at $1M under the supply agreement.\n\n"
        "Orion may not assign the agreement without Vega's consent.")


def _app(make_app, fake):
    app = build(make_app, fake)
    result = app.ingest_text(TEXT, document_type=Contract, uri="deals/supply.txt",
                             metadata={"signed_at": "2025-03-01T00:00:00Z", "record": "OPP-7"})
    return app, result


def test_a_fact_says_where_its_document_came_from(make_app, fake):
    app, result = _app(make_app, fake)
    found = api.fact(app, result.facts[0].id)["document"]
    assert found["uri"] == "deals/supply.txt" and found["metadata"]["record"] == "OPP-7"
    assert app.document(result.document.id)["revisions"] == 0
    with pytest.raises(api.NotFound):
        api.document(app, "doc_none")


def test_search_drops_what_the_reranker_scores_low(make_app, fake):
    app, _ = _app(make_app, fake)
    with pytest.raises(ValueError, match="min_score needs a rerank model"):
        app.search_facts("cap", min_score=0.5)
    app.client.models["rerank"] = "fake"
    fake.rerank = lambda query, docs: [0.9 if "capped" in d else 0.2 for d in docs]
    hits = app.search_facts("cap", min_score=0.5, freshness="any")
    assert [h.fact.text for h in hits] == [TEXT.split("\n\n")[0]]


def test_events_read_on_from_a_cursor_over_http_and_mcp(make_app, fake):
    app, _ = _app(make_app, fake)
    first = app.events(limit=3)
    assert [e["seq"] for e in first] == sorted(e["seq"] for e in first) and len(first) == 3
    rest = app.events(after=first[-1]["seq"])
    assert rest and rest[0]["seq"] == first[-1]["seq"] + 1
    server = make_server(app, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/events?after={first[-1]['seq']}&limit=2"
        with urllib.request.urlopen(url) as response:
            assert [e["seq"] for e in json.load(response)] == [e["seq"] for e in rest[:2]]
    finally:
        server.shutdown()
    replies = _session(Server(app, out=io.StringIO()), _call(1, "read_events", after=0, limit=2))
    assert [e["seq"] for e in _data(replies[1])] == [e["seq"] for e in first[:2]]


def _queries(sent, read, *args, **kwargs):
    """How many store queries a read sends, and how many facts it returns."""
    sent.clear()
    found = read(*args, **kwargs)
    return len(sent), len(found)


def test_reads_load_any_number_of_facts_in_the_same_queries(make_app, fake, monkeypatch):
    queries, sent = [], []
    for n in (1, 50):
        app = build(make_app, fake)
        inner = fake.noul  # Orion is refused as a placeholder, so every fact has an unlinked mention
        fake.noul = lambda q, s, inner=inner: 0.1 if "specific named thing" in q.instructions and \
            s["mention"] == "Orion" else inner(q, s)
        facts = app.ingest_text("\n\n".join(f"Vega shipped part {i} of the order to Orion." for i in range(n)),
                                document_type=Contract, metadata={"signed_at": "2025-03-01T00:00:00Z"}).facts
        ids = [f.id for f in facts]
        vega = app.load_entity(next(m.entity_id for m in facts[0].mentions if m.entity_id))
        for name in ("query", "one"):
            read = getattr(app.store, name)
            monkeypatch.setattr(app.store, name, lambda *args, read=read: sent.append(args[0]) or read(*args))
        counts = [_queries(sent, app.list_facts), _queries(sent, app.search_facts, "shipped part order", top_k=36),
                  _queries(sent, app.load_facts, ids), _queries(sent, app.entity_facts, vega),
                  _queries(sent, app.unlinked_facts)]
        assert [found for _, found in counts] == [n, min(n, 36), n, n, n]
        assert [f.id for f in app.load_facts(["fact_none", *reversed(ids)])] == ids[::-1]
        queries.append([q for q, _ in counts])
    assert queries[0] == queries[1]


def _moment(said):
    """The moment a quote's `said_at` names, as an app reads it from a loaded fact, or None."""
    try:
        return parse_datetime(said) if said else None
    except DateError:
        return None


def test_fact_keys_give_what_load_facts_gives_without_the_rest(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    said = [("2026-11-03T16:42:00-08:00", "2026-11-04T00:10:00.000000Z", None),  # the first is 00:42Z, the newest
            ("05:24", "2026-11-04T00:10:00Z"), ("05:24", None), ()]
    for i, times in enumerate(said):
        app.store.save_fact({"id": f"f{i}", "class": "Fact", "text": f"Vega shipped part {i}.", "document_id": f"d{i}",
                             "status": ["current", "contradicted", "superseded", "replaced"][i],
                             "source_datetime": "2025-03-01T00:00:00.000000Z" if i else None,
                             "extracted_at": "2025-03-05T00:00:00.000000Z"},
                            [{"document_id": f"d{i}", "passage_n": n, "start": 0, "end": 5, "text": "Vega.",
                              "said_at": at} for n, at in enumerate(times)], [])
    ids = ["f3", "nope", "f0", "f1", "f2", "f0"]
    keys = [(k["id"], k["class"], k["status"], k["document_id"], _moment(k["source_datetime"]),
             _moment(k["extracted_at"]), _moment(k["said_last"])) for k in app.store.fact_keys(ids)]
    loaded = app.load_facts(dict.fromkeys(ids))
    assert keys == [(f.id, type(f).__name__, f.status, f.document_id, f.source_datetime, f.extracted_at,
                     max(filter(None, (_moment(q.said_at) for q in f.quotes)), default=None)) for f in loaded]
    assert [k[0] for k in keys] == ["f3", "f0", "f1", "f2"] and keys[1][-1] == parse_datetime("2026-11-04T00:42:00Z")


def test_stats_holds_at_most_500_facts_at_a_time(make_app, fake, monkeypatch):
    app = make_app(documents=[], entities=[], facts=[])
    for i in range(501):
        app.store.save_fact({"id": f"f{i}", "class": "Fact", "text": f"Vega shipped part {i}.", "document_id": "d",
                             "extracted_at": "2025-03-01T00:00:00.000000Z"}, [], [])
    fact_parts, loaded = app.store.fact_parts, []
    monkeypatch.setattr(app.store, "fact_parts", lambda ids: loaded.append(len(ids)) or fact_parts(ids))
    assert app.stats()["facts_past_expected_validity"] == 0
    assert sum(loaded) == 501 and max(loaded) <= 500


def test_resolve_shows_titles_from_a_store_with_no_document_titles(make_app, fake):
    app, result = _app(make_app, fake)

    class OlderStore:
        """A store that does not subclass Store, written before document_titles."""

        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            if name == "document_titles":
                raise AttributeError(name)
            return getattr(self.inner, name)

    app.store = OlderStore(app.store)
    app.ingest_text(TEXT.replace("$1M", "$4M"), document_type=Contract, uri="deals/renewal.txt",
                    metadata={"signed_at": "2026-03-01T00:00:00Z"})
    shown = {f["source"] for state, _ in fake.asked if "stored_facts" in state for f in state["stored_facts"].values()}
    assert shown == {"deals/supply.txt", "deals/renewal.txt"}
    assert app.document_title(result.document.id) == "deals/supply.txt"


def test_search_reads_from_a_store_with_no_relations_of_or_fact_parts(make_app, fake):
    app, result = _app(make_app, fake)
    cap, assign = result.facts

    class OlderStore:
        """A store that does not subclass Store, written before relations_of and fact_parts."""

        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            if name in ("relations_of", "fact_parts"):
                raise AttributeError(name)
            return getattr(self.inner, name)

    app.store.relate(cap.id, assign.id, "contradicts")
    app.store = OlderStore(app.store)
    hits = {h.fact.id: h for h in app.search_facts("capped assign", freshness="any")}
    assert hits[cap.id].contradiction_ids == [assign.id] and hits[assign.id].contradiction_ids == [cap.id]
    assert [f.id for f in hits[cap.id].contradictions] == [assign.id]
