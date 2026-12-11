"""Native server-side embeddings on Turbopuffer search and export."""

from __future__ import annotations

import numpy as np
import pyarrow.parquet as pq
import pytest
from test_pipeline import Contract, build

from factoid.cli import _needed_keys
from factoid.exports import TURBOPUFFER_SCHEMA, Parquet, export
from factoid.exports import Turbopuffer as TurbopufferExport
from factoid.search import Turbopuffer


def _embed_vec(text: str) -> list[float]:
    """Deterministic unit bag-of-words vector for fake server-side embedding."""
    vec = np.zeros(32, dtype=np.float32)
    for word in text.lower().split():
        vec[sum(ord(c) for c in word) % 32] += 1.0
    norm = float(np.linalg.norm(vec))
    return (vec / norm).tolist() if norm else [1.0] + [0.0] * 31


class FakeTurbopufferServer:
    """In-memory mock of turbopuffer/Blowfish v2 writes, BM25, ANN+Embed, and multi_query."""

    def __init__(self) -> None:
        self.namespaces: dict[str, dict[str, dict]] = {}
        self.schemas: dict[str, dict] = {}
        self.requests: list[tuple[str, dict]] = []

    def post(self, path: str, body: dict) -> dict:
        self.requests.append((path, body))
        if path.endswith("/query"):
            ns = path.split("/v2/namespaces/")[1].removesuffix("/query")
            return self._query(ns, body)
        ns = path.split("/v2/namespaces/")[1]
        return self._write(ns, body)

    def _write(self, ns: str, body: dict) -> dict:
        store = self.namespaces.setdefault(ns, {})
        if "schema" in body:
            self.schemas[ns] = body["schema"]
        embed_cfg = (self.schemas.get(ns, {}).get("text") or {}).get("embed")
        embed_attr = (embed_cfg.get("attribute") if isinstance(embed_cfg, dict) and embed_cfg.get("attribute")
                      else "$embed_text") if embed_cfg is not None else "vector"
        for row in body.get("upsert_rows", []):
            stored = dict(row)
            if embed_cfg is not None and embed_attr not in stored and isinstance(stored.get("text"), str):
                stored[embed_attr] = _embed_vec(stored["text"])
            store[stored["id"]] = stored
        for id_ in body.get("deletes", []):
            store.pop(id_, None)
        return {"rows_affected": len(body.get("upsert_rows", [])) + len(body.get("deletes", []))}

    def _query(self, ns: str, body: dict) -> dict:
        if ns not in self.namespaces:
            return {"rows": []}
        if "queries" in body:
            return {"results": [self._single_query(ns, q) for q in body["queries"]]}
        return self._single_query(ns, body)

    def _single_query(self, ns: str, body: dict) -> dict:
        rows = list(self.namespaces.get(ns, {}).values())
        if (flt := body.get("filters")) is not None:
            rows = [r for r in rows if self._matches(r, flt)]
        rank_by = body.get("rank_by", ["id", "asc"])
        top_k = body.get("top_k", 10)
        embed_cfg = (self.schemas.get(ns, {}).get("text") or {}).get("embed")
        embed_attr = (embed_cfg.get("attribute") if isinstance(embed_cfg, dict) and embed_cfg.get("attribute")
                      else "$embed_text") if embed_cfg is not None else "vector"

        scored: list[tuple[float, str, dict]] = []
        if rank_by == ["id", "asc"]:
            rows.sort(key=lambda r: r["id"])
            out_rows = [self._project(r, body.get("include_attributes")) for r in rows[:top_k]]
            return {"rows": out_rows}
        if rank_by[1] == "BM25":
            terms = set(rank_by[2].lower().split())
            for r in rows:
                words = set(str(r.get("text", "")).lower().split())
                overlap = len(terms & words)
                if overlap:
                    scored.append((-float(overlap), r["id"], r))
            scored.sort()
            out_rows = [self._project(r, body.get("include_attributes"), dist=-s) for s, _, r in scored[:top_k]]
            return {"rows": out_rows}
        if rank_by[1] == "ANN":
            rhs = rank_by[2]
            qvec = np.asarray(_embed_vec(rhs[1]) if isinstance(rhs, list) and rhs and rhs[0] == "Embed" else rhs,
                              dtype=np.float32)
            col = embed_attr if rank_by[0] == "text" else rank_by[0]
            for r in rows:
                if col in r:
                    v = np.asarray(r[col], dtype=np.float32)
                    dist = float(1.0 - float(np.dot(qvec, v) / ((np.linalg.norm(qvec) * np.linalg.norm(v)) or 1.0)))
                    scored.append((dist, r["id"], r))
            scored.sort()
            out_rows = [self._project(r, body.get("include_attributes"), dist=d) for d, _, r in scored[:top_k]]
            return {"rows": out_rows}
        return {"rows": []}

    @staticmethod
    def _project(row: dict, include: list[str] | None, dist: float | None = None) -> dict:
        out = {"id": row["id"]}
        if dist is not None:
            out["$dist"] = dist
        for attr in include or []:
            if attr in row:
                out[attr] = row[attr]
        return out

    @classmethod
    def _matches(cls, row: dict, flt: list) -> bool:
        if flt[0] == "And":
            return all(cls._matches(row, sub) for sub in flt[1])
        key, op, want = flt
        val = row.get(key)
        if op == "Eq":
            return val == want
        if op == "In":
            return val in want
        if op == "Contains":
            return isinstance(val, list) and want in val
        if op == "ContainsAny":
            return isinstance(val, list) and bool(set(val) & set(want))
        return False


def _wire_index(embed: str | dict) -> tuple[Turbopuffer, FakeTurbopufferServer]:
    server = FakeTurbopufferServer()
    index = Turbopuffer(base_url="https://tp.example", embed=embed)
    index._post = server.post  # type: ignore[method-assign]
    return index, server


def test_turbopuffer_native_embed_wire_protocol():
    index, server = _wire_index("fake/embed")
    assert index.server_embeds is True

    index.upsert("facts", [
        {"id": "f1", "text": "Vega liability cap is $1M"},
        {"id": "f2", "text": "Orion shipping schedule monthly", "vector": [1.0] + [0.0] * 31},
    ])
    write_path, write_body = server.requests[0]
    assert write_path == "/v2/namespaces/facts"
    assert write_body["schema"] == {"text": {"type": "string", "full_text_search": True, "embed": "fake/embed"}}
    assert "vector" not in write_body["upsert_rows"][0]
    assert "$embed_text" in write_body["upsert_rows"][1] and "vector" not in write_body["upsert_rows"][1]

    assert index.nearest_text("facts", "Vega liability", 2)[0] == "f1"
    assert server.requests[-1][1]["rank_by"] == ["text", "ANN", ["Embed", "Vega liability"]]

    hits = index.hybrid("facts", "Vega liability", None, 2)
    assert hits[0][0] == "f1"
    assert "queries" in server.requests[-1][1]
    assert server.requests[-1][1]["queries"][1]["rank_by"] == ["text", "ANN", ["Embed", "Vega liability"]]

    vecs = index.vectors("facts", ["f1", "f2"])
    assert len(vecs["f1"]) == 32 and vecs["f2"][0] == pytest.approx(1.0)
    assert server.requests[-1][1]["include_attributes"] == ["$embed_text"]

    sims = index.similarities("facts", "Vega liability cap is $1M", ["f1", "f2"])
    assert sims["f1"] == pytest.approx(1.0, abs=1e-5)
    assert sims["f1"] > sims["f2"]


def test_turbopuffer_native_embed_custom_attribute():
    index, server = _wire_index({"model": "fake/embed", "attribute": "custom_vec"})
    index.upsert("facts", [{"id": "f1", "text": "Vega pays Orion"}])
    vecs = index.vectors("facts", ["f1"])
    assert len(vecs["f1"]) == 32
    assert server.requests[-1][1]["include_attributes"] == ["custom_vec"]


def test_factoid_pipeline_ingest_search_revise_and_export_without_client_embed(make_app, fake, tmp_path, monkeypatch):
    index, _server = _wire_index("fake/embed")
    app = build(make_app, fake)
    app.index = index

    def fail_embed(texts):
        raise AssertionError(f"client.embed should not be called when index.server_embeds is True: {texts!r}")

    app.client.embed = fail_embed  # type: ignore[method-assign]

    text = ("Vega's liability to Orion is capped at $1M under the supply agreement.\n\n"
            "Orion may not assign the supply agreement to anyone without Vega's written consent.")
    first = app.ingest_text(text, document_type=Contract, metadata={"signed_at": "2025-03-01T00:00:00Z"},
                            uri="supply.txt")
    assert len(first.facts) == 2

    hits = app.search_facts("Vega liability cap")
    assert hits and any("$1M" in h.fact.text for h in hits)
    chunks = app.search_chunks("supply agreement")
    assert chunks

    # Re-ingesting the same document reuses fact IDs via server-side similarities().
    again = app.ingest_text(text, document_type=Contract, metadata={"signed_at": "2025-03-01T00:00:00Z"},
                            uri="supply.txt")
    assert {f.id for f in again.facts} == {f.id for f in first.facts}

    # Parquet export with vectors pulls server-generated vectors from the index with no client embed.
    [pq_res] = export(app, {"warehouse": Parquet(str(tmp_path / "out"), vectors=True)})
    assert len(pq_res.batch.facts) == 2
    rows = pq.read_table(next((tmp_path / "out" / "facts").glob("*.parquet"))).to_pylist()
    assert all(len(r["vector"]) == 32 and r["embedding_model"] == "fake/embed" for r in rows)

    # Turbopuffer export with embed omits vectors and declares embed in the schema.
    export_posts = []

    class ExportClient:
        base_url = "https://tp.example"

        def _post(self, path, body):
            export_posts.append((path, body))
            return {}

    monkeypatch.setattr(TurbopufferExport, "_client", lambda self: ExportClient())
    sink = TurbopufferExport(namespace="acme-facts", embed="fake/embed")
    assert sink.wants_vectors is False
    export(app, {"search": sink})
    [(path, body)] = export_posts
    assert path == "/v2/namespaces/acme-facts"
    assert body["schema"] == {**TURBOPUFFER_SCHEMA, "text": {"type": "string", "full_text_search": True,
                                                            "embed": "fake/embed"}}
    assert all("vector" not in r for r in body["upsert_rows"])


def test_keep_document_text_false_requires_client_embed_when_server_embeds(make_app, fake):
    index, _server = _wire_index("fake/embed")
    app = build(make_app, fake)
    app.index = index
    app.settings.keep_document_text = False
    app.client.models["embed"] = None
    with pytest.raises(ValueError, match="keep_document_text = False needs a client-side embed model"):
        app.ingest_text("Vega pays Orion $1M.", document_type=Contract,
                        metadata={"signed_at": "2025-03-01T00:00:00Z"}, uri="keep-false.txt")


def test_needed_keys_skips_embed_when_turbopuffer_handles_embeddings():
    from types import SimpleNamespace

    from factoid.models import Model

    fake_app = SimpleNamespace(
        client=SimpleNamespace(models={
            "choose": Model("typesafe/jev-1.14.0"),
            "generate": Model("openai/gpt-5.4-mini"),
            "embed": Model("fireworks/qwen3-embedding-8b"),
        }),
        index=Turbopuffer(base_url="https://tp.example", embed="text-embedding-3-small"),
    )
    needed = _needed_keys(fake_app)
    assert "fireworks" not in needed
    assert needed["turbopuffer"] == ["search"]
    assert needed["typesafe"] == ["choose"]
    assert needed["openai"] == ["generate"]

