"""Search indexes. Facts, chunks, and entities each have their own namespace.

`Turbopuffer` is the v1 index, and any turbopuffer-compatible endpoint works through `base_url`. `LocalIndex` keeps
the same interface in a SQLite file, with FTS5 for BM25 and exact vector search, for tests and small projects.

Hybrid search runs BM25 and vector search and fuses them with reciprocal rank fusion.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    import numpy as np

__all__ = ["Index", "LocalIndex", "Turbopuffer", "rrf"]


def rrf(rankings: list[list[str]], k: int = 60) -> list[tuple[str, float]]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank + 1)
    return sorted(scores.items(), key=lambda pair: -pair[1])


class Index:
    """The interface every search backend implements."""

    #: True when the backend embeds row `text` and query text server-side.
    server_embeds: bool = False

    def _share(self, store: Any) -> None:
        """Called with the app's store when the app opens. An index that can use the store's connection takes it."""

    def upsert(self, namespace: str, rows: list[dict[str, Any]]) -> None:
        raise NotImplementedError

    def delete(self, namespace: str, ids: list[str]) -> None:
        raise NotImplementedError

    def vectors(self, namespace: str, ids: list[str]) -> dict[str, list[float]]:
        """The stored vectors of these rows, by id. A row with none is left out."""
        return {}

    def similarities(self, namespace: str, text: str, ids: list[str]) -> dict[str, float]:
        """Cosine similarity of `text` against stored rows `ids`, when the backend embeds server-side."""
        return {}

    def bm25(self, namespace: str, text: str, top_k: int, filters: dict[str, Any] | None = None) -> list[str]:
        raise NotImplementedError

    def nearest(self, namespace: str, vector: list[float], top_k: int,
                filters: dict[str, Any] | None = None) -> list[str]:
        raise NotImplementedError

    def hybrid(self, namespace: str, text: str, vector: list[float] | None, top_k: int,
               filters: dict[str, Any] | None = None) -> list[tuple[str, float]]:
        rankings = [self.bm25(namespace, text, top_k, filters)]
        if vector is not None:
            rankings.append(self.nearest(namespace, vector, top_k, filters))
        return rrf(rankings)[:top_k]


_FTS_WORD = __import__("re").compile(r"[A-Za-z0-9]+")
_DELETE_FTS = "delete from fts where rowid = (select rowid from rows where ns = ? and id = ?)"
_FTS = "create virtual table if not exists fts using fts5(ns unindexed, id unindexed, text)"


class LocalIndex(Index):
    """An index in a SQLite file: FTS5 for BM25, and exact cosine search over stored vectors."""

    def __init__(self, path: Path | None):
        self.path = path
        self._lock = threading.RLock()
        if path is None:
            self.db = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path, check_same_thread=False)
            self.db.execute("pragma journal_mode=wal")
        made = not self.db.execute("select 1 from sqlite_master where name = 'rows'").fetchone()
        self.db.executescript(
            f"""create table if not exists rows (ns text, id text, text text, attrs text, vector blob,
               primary key (ns, id));
               {_FTS};"""
        )
        if made:
            self.db.execute("pragma user_version = 1")
        self.db.commit()
        self._vectors: dict[str, _Vectors] = {}
        self._checked: int | None = None
        self._numbered()

    def _numbered(self) -> None:
        """Index the full text again when its rows do not have their rows' rowids: in a file from before they did, or
        after an older version wrote to it, since it numbers them on its own and leaves the two tables' highest rowids
        apart. Checked again only after another connection writes."""
        version = self.db.execute("pragma data_version").fetchone()[0]
        if version == self._checked:
            return
        alike = ("select (select max(rowid) from rows) is (select max(rowid) from fts) "
                 "and (select user_version from pragma_user_version) >= 1")
        if not self.db.execute(alike).fetchone()[0]:
            self.db.execute("pragma busy_timeout = 600000")  # another process may be indexing it: wait for it
            try:
                self.db.execute("begin immediate")
                if not self.db.execute(alike).fetchone()[0]:
                    self.db.execute("drop table fts")
                    self.db.execute(_FTS)
                    self.db.execute("insert into fts (rowid, ns, id, text) select rowid, ns, id, text from rows")
                    self.db.execute("pragma user_version = 1")
                self.db.commit()
            except sqlite3.OperationalError as err:
                self.db.rollback()
                if err.sqlite_errorcode == sqlite3.SQLITE_READONLY:
                    raise PermissionError(f"The search index {self.path} was written by an older Factoid, and "
                                          "its full text must be indexed again. Open it once where it can be "
                                          "written.") from err
                raise
            finally:
                self.db.execute("pragma busy_timeout = 5000")
        self._checked = version

    def upsert(self, namespace: str, rows: list[dict[str, Any]]) -> None:
        import numpy as np

        with self._lock, self._dropped_on_error(namespace):
            self._numbered()
            saved: dict[str, tuple[bytes | None, str]] = {}
            for row in rows:
                vector = row.get("vector")
                blob = np.asarray(vector, dtype=np.float32).tobytes() if vector is not None else None
                attrs = json.dumps({k: v for k, v in row.items() if k not in ("id", "text", "vector")})
                key = (namespace, row["id"])
                self.db.execute(_DELETE_FTS, key)
                rowid = self.db.execute("insert or replace into rows values (?,?,?,?,?)",
                                        (*key, row.get("text", ""), attrs, blob)).lastrowid
                self.db.execute("insert into fts (rowid, ns, id, text) values (?,?,?,?)",
                                (rowid, *key, row.get("text", "")))
                saved[row["id"]] = (blob, attrs)
            self.db.commit()
            if (cached := self._vectors.get(namespace)) is not None:
                cached.drop(list(saved))
                try:
                    cached.add([(id_, np.frombuffer(blob, dtype=np.float32), json.loads(attrs))
                                for id_, (blob, attrs) in saved.items() if blob is not None])
                except ValueError:  # vectors of another length: the next search loads them all, as it did before
                    del self._vectors[namespace]

    def delete(self, namespace: str, ids: list[str]) -> None:
        with self._lock, self._dropped_on_error(namespace):
            self._numbered()
            for id_ in ids:
                self.db.execute(_DELETE_FTS, (namespace, id_))
                self.db.execute("delete from rows where ns = ? and id = ?", (namespace, id_))
            self.db.commit()
            if (cached := self._vectors.get(namespace)) is not None:
                cached.drop(ids)

    @contextmanager
    def _dropped_on_error(self, namespace: str) -> Iterator[None]:
        """A write that fails may leave rows that the next commit saves, so the next search loads them all."""
        try:
            yield
        except BaseException:
            self._vectors.pop(namespace, None)
            raise

    def vectors(self, namespace: str, ids: list[str]) -> dict[str, list[float]]:
        import numpy as np

        out: dict[str, list[float]] = {}
        with self._lock:
            for start in range(0, len(ids), 500):
                part = ids[start:start + 500]
                rows = self.db.execute(
                    f"select id, vector from rows where ns = ? and vector is not null and id in "
                    f"({','.join('?' * len(part))})", (namespace, *part)).fetchall()
                out.update({id_: np.frombuffer(blob, dtype=np.float32).tolist() for id_, blob in rows})
        return out

    def bm25(self, namespace: str, text: str, top_k: int, filters: dict[str, Any] | None = None) -> list[str]:
        words = _FTS_WORD.findall(text)
        if not words:
            return []
        query = " OR ".join(f'"{w}"' for w in words)
        rest = {key: want for key, want in (filters or {}).items() if not _plain(want)}  # read row by row, best first
        where, params = _where({key: want for key, want in (filters or {}).items() if key not in rest})
        with self._lock:
            self._numbered()
            if not filters:  # the full-text rows hold the ids, so no row is read
                return [id_ for (id_,) in self.db.execute(
                    "select id from fts where ns = ? and fts match ? order by bm25(fts) limit ?",
                    (namespace, query, top_k))]
            found = self.db.execute(
                # a cross join reads the matches once, outside: inside, bm25 counts every word's rows per row
                "select rows.id, rows.attrs from fts cross join rows on rows.rowid = fts.rowid where rows.ns = ? and "
                "fts match ?" + where + " order by bm25(fts)" + ("" if rest else " limit ?"),
                (namespace, query, *params, *([] if rest else [top_k])))
            out: list[str] = []
            for id_, attrs in found:
                if len(out) == top_k:
                    break
                if _passes(json.loads(attrs), rest):
                    out.append(id_)
        return out

    def nearest(self, namespace: str, vector: list[float], top_k: int,
                filters: dict[str, Any] | None = None) -> list[str]:
        import numpy as np

        with self._lock:
            # data_version moves only when another connection writes, which this cache would not see
            version = self.db.execute("pragma data_version").fetchone()[0]
            cached = self._vectors.get(namespace)
            if cached is None or cached.version != version:
                self._vectors.pop(namespace, None)  # the old vectors are let go before the new ones are read
                found = self.db.execute("select id, vector, attrs from rows where ns = ? and vector is not null",
                                        (namespace,))
                cached = _Vectors(version)
                while part := found.fetchmany(4096):  # a part at a time, so a load does not hold every vector twice
                    cached.add([(r[0], np.frombuffer(r[1], dtype=np.float32), json.loads(r[2])) for r in part])
                self._vectors[namespace] = cached
            held = len(cached.ids)
            if not held:
                return []
            query = np.asarray(vector, dtype=np.float32)
            query = query / (np.linalg.norm(query) or 1.0)
            found = cached.few(filters) if filters else None
            if found is not None:  # the few rows that pass are copied out and scored alone
                rows = np.sort(np.fromiter((cached.at[id_] for id_ in found), dtype=np.intp, count=len(found)))
                scores, filters = cached.matrix[rows] @ query, None
            else:  # every row is scored where it sits, and the best are checked in order
                rows, scores = np.arange(held), cached.matrix[:held] @ query
            top_k = max(top_k, 1)  # as it always gave: at least one row
            picked: list[int] = []
            for i in np.argsort(-scores):
                if len(picked) >= top_k and scores[i] < scores[picked[top_k - 1]] - 1e-4:
                    break
                if not filters or _passes(cached.attrs[cached.ids[i]], filters):
                    picked.append(i)
            # BLAS rounds a row's score by where the row sits, so near ties are scored again row by row, then by id
            exact = np.einsum("ij,j->i", cached.matrix[rows[picked]], query)
            ranked = sorted(zip(exact.tolist(), (cached.ids[r] for r in rows[picked])), key=lambda p: (-p[0], p[1]))
        return [id_ for _, id_ in ranked[:top_k]]


class _Vectors:
    """One namespace's stored vectors, normalized, in a matrix with room to grow, so a save need not load them all
    again, and the rows that have each attribute value, so a filter need not read every row. Row order is not the
    database's: a dropped row takes the last row's place."""

    def __init__(self, version: int):
        import numpy as np

        self.version = version
        self.ids: list[str] = []
        self.at: dict[str, int] = {}
        self.attrs: dict[str, dict[str, Any]] = {}
        self.having: dict[tuple[str, Any], set[str]] = {}  # each attribute value, with the rows that have it
        self.matrix = np.empty((0, 0), dtype=np.float32)

    def add(self, rows: list[tuple[str, np.ndarray, dict[str, Any]]]) -> None:
        import numpy as np

        if not rows:
            return
        new = np.stack([vector for _, vector, _ in rows])
        norms = np.linalg.norm(new, axis=1, keepdims=True)
        new = new / np.where(norms == 0, 1, norms)
        held = len(self.ids)
        if held + len(new) > len(self.matrix):
            grown = np.empty((max(2 * len(self.matrix), held + len(new)), new.shape[1]), dtype=np.float32)
            if held:
                grown[:held] = self.matrix[:held]
            self.matrix = grown
        self.matrix[held:held + len(new)] = new
        for id_, _, attrs in rows:
            self.at[id_] = len(self.ids)
            self.ids.append(id_)
            self.attrs[id_] = attrs
            for value in _values(attrs):
                self.having.setdefault(value, set()).add(id_)

    def drop(self, ids: list[str]) -> None:
        for id_ in ids:
            i = self.at.pop(id_, None)
            if i is None:
                continue
            last = self.ids.pop()
            if last != id_:
                self.matrix[i] = self.matrix[len(self.ids)]
                self.ids[i], self.at[last] = last, i
            for value in _values(self.attrs.pop(id_)):
                self.having[value].discard(id_)

    def few(self, filters: dict[str, Any]) -> set[str] | None:
        """The ids of the rows that pass the filters, when the rows that have one key's wanted values are no more than
        a thirteenth of all rows. Otherwise None: scoring every row in place and checking the best is then faster."""
        limit = len(self.ids) / 13  # where copying the rows out and scoring every row cost the same at 150,000
        best: list[Any] | None = None
        for key, want in filters.items():
            if not _plain(want):  # read row by row
                continue
            sets: list[Any] = []
            count = 0
            for w in _listed(want):
                if count > limit:
                    break
                sets.append(self.having.get((key, w), ()))
                count += len(sets[-1])
            else:
                if count <= limit and (best is None or count < sum(map(len, best))):
                    best = sets
        if best is None:
            return None
        found = set().union(*best)
        return found if len(filters) == 1 else {id_ for id_ in found if _passes(self.attrs[id_], filters)}


def _listed(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple, set)) else [value]


def _values(attrs: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    """Each attribute value a filter can look up by hash: a string or a number, alone or in a list."""
    return ((key, v) for key, value in attrs.items() for v in _listed(value) if isinstance(v, (str, int, float)))


def _passes(attrs: dict[str, Any], filters: dict[str, Any]) -> bool:
    """A row passes when, for each key, any of its values (one, or a list) is one of the wanted values (one, or a
    list). A missing key reads as None."""
    for key, want in filters.items():
        have = attrs.get(key)
        if isinstance(want, (list, tuple, set)):
            if isinstance(have, list):
                if not set(have) & set(want):
                    return False
            elif have not in want:
                return False
        elif isinstance(have, list):
            if want not in have:
                return False
        elif have != want:
            return False
    return True


def _plain(want: Any) -> bool:
    """Whether every wanted value is a string or a number, which a filter can look up as it is. None also finds a
    missing key, and a dict or a list is compared whole, so those are read row by row with `_passes`."""
    return all(isinstance(w, (str, int, float)) for w in _listed(want))


def _where(filters: dict[str, Any]) -> tuple[str, list[Any]]:
    """Plain filters as SQL on `rows.attrs`, read as `_passes` reads them: a list holds values, and a dict or a list
    inside one is not a value a plain filter wants."""
    sql, params = "", []
    for key, want in filters.items():
        sql += (" and exists (select 1 from json_each(rows.attrs) a, json_each(iif(a.type = 'array', a.value,"
                " json_array(a.value))) e where a.key = ? and e.type not in ('object', 'array')"
                " and e.value in (select value from json_each(?)))")
        params += [key, json.dumps(_listed(want))]
    return sql, params


#: Attributes the index stores as lists, which filter by membership.
ARRAY_ATTRIBUTES = {"traits"}

class Turbopuffer(Index):
    """turbopuffer, or any service with a turbopuffer-compatible API."""

    def __init__(self, base_url: str | None = None, retrieve: str = "hybrid-rrf", budget_tokens: int = 1500,
                 prefix: str | None = None, timeout: float = 60.0,
                 embed: str | dict[str, Any] | None = None):
        self.base_url = (base_url or os.environ.get("TURBOPUFFER_BASE_URL") or self._default_url()).rstrip("/")
        self.retrieve = retrieve
        self.budget_tokens = budget_tokens
        self.prefix = prefix
        self.embed = embed
        self._http = httpx.Client(timeout=timeout)

    @property
    def server_embeds(self) -> bool:
        return self.embed is not None

    def _embed_attr(self) -> str:
        if self.embed is None:
            return "vector"
        if isinstance(self.embed, dict) and self.embed.get("attribute"):
            return str(self.embed["attribute"])
        return "$embed_text"

    def _embed_model(self) -> str:
        if isinstance(self.embed, str):
            return self.embed
        if isinstance(self.embed, dict):
            return str(self.embed.get("model", ""))
        return ""

    @staticmethod
    def _default_url() -> str:
        return "https://gcp-us-central1.turbopuffer.com"

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        key = os.environ.get("TURBOPUFFER_API_KEY")
        if key:
            headers["authorization"] = f"Bearer {key}"
        return headers

    def _ns(self, namespace: str) -> str:
        return f"{self.prefix}-{namespace}" if self.prefix else namespace

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = self._http.post(f"{self.base_url}{path}", headers=self._headers(), json=body)
        if response.status_code == 404 and "/query" in path:
            return {"rows": []}
        if response.status_code >= 400:
            raise RuntimeError(f"turbopuffer {path}: HTTP {response.status_code}: {response.text[:300]}")
        return response.json()

    def upsert(self, namespace: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        text_schema: dict[str, Any] = {"type": "string", "full_text_search": True}
        if self.embed is not None:
            text_schema["embed"] = self.embed
        embed_attr = self._embed_attr()
        for start in range(0, len(rows), 200):
            batch = []
            for row in rows[start:start + 200]:
                item = {k: v for k, v in row.items() if v is not None}
                if self.embed is not None and "vector" in item and embed_attr != "vector":
                    item[embed_attr] = item.pop("vector")
                batch.append(item)
            self._post(f"/v2/namespaces/{self._ns(namespace)}", {
                "upsert_rows": batch,
                "distance_metric": "cosine_distance",
                "schema": {"text": text_schema},
            })

    def delete(self, namespace: str, ids: list[str]) -> None:
        if ids:
            self._post(f"/v2/namespaces/{self._ns(namespace)}", {"deletes": ids})

    def vectors(self, namespace: str, ids: list[str]) -> dict[str, list[float]]:
        attr = self._embed_attr()
        out: dict[str, list[float]] = {}
        for start in range(0, len(ids), 500):
            part = ids[start:start + 500]
            body = {"filters": ["id", "In", part], "rank_by": ["id", "asc"], "top_k": len(part),
                    "include_attributes": [attr]}
            for row in self._post(f"/v2/namespaces/{self._ns(namespace)}/query", body)["rows"]:
                if row.get(attr) is not None:
                    out[row["id"]] = row[attr]
        return out

    def similarities(self, namespace: str, text: str, ids: list[str]) -> dict[str, float]:
        if not ids or not text.strip() or not self.server_embeds:
            return {}
        out: dict[str, float] = {}
        for start in range(0, len(ids), 500):
            part = ids[start:start + 500]
            body = {
                "filters": ["id", "In", part],
                "rank_by": ["text", "ANN", ["Embed", text]],
                "top_k": len(part),
            }
            for row in self._post(f"/v2/namespaces/{self._ns(namespace)}/query", body).get("rows", []):
                if row.get("$dist") is not None:
                    out[row["id"]] = 1.0 - float(row["$dist"])
        return out

    @staticmethod
    def _filters(filters: dict[str, Any] | None) -> list[Any] | None:
        if not filters:
            return None
        clauses = []
        for key, want in filters.items():
            if key in ARRAY_ATTRIBUTES or key.endswith("_ids"):
                if isinstance(want, (list, tuple, set)):
                    clauses.append([key, "ContainsAny", list(want)])
                else:
                    clauses.append([key, "Contains", want])
            elif isinstance(want, (list, tuple, set)):
                clauses.append([key, "In", list(want)])
            else:
                clauses.append([key, "Eq", want])
        return clauses[0] if len(clauses) == 1 else ["And", clauses]

    def bm25(self, namespace: str, text: str, top_k: int, filters: dict[str, Any] | None = None) -> list[str]:
        body: dict[str, Any] = {"rank_by": ["text", "BM25", text], "top_k": top_k}
        if (f := self._filters(filters)) is not None:
            body["filters"] = f
        return [row["id"] for row in self._post(f"/v2/namespaces/{self._ns(namespace)}/query", body)["rows"]]

    def nearest(self, namespace: str, vector: list[float], top_k: int,
                filters: dict[str, Any] | None = None) -> list[str]:
        body: dict[str, Any] = {"rank_by": [self._embed_attr(), "ANN", vector], "top_k": top_k}
        if (f := self._filters(filters)) is not None:
            body["filters"] = f
        return [row["id"] for row in self._post(f"/v2/namespaces/{self._ns(namespace)}/query", body)["rows"]]

    def nearest_text(self, namespace: str, text: str, top_k: int,
                     filters: dict[str, Any] | None = None) -> list[str]:
        if not text.strip():
            return []
        body: dict[str, Any] = {"rank_by": ["text", "ANN", ["Embed", text]], "top_k": top_k}
        if (f := self._filters(filters)) is not None:
            body["filters"] = f
        return [row["id"] for row in self._post(f"/v2/namespaces/{self._ns(namespace)}/query", body)["rows"]]

    def hybrid(self, namespace: str, text: str, vector: list[float] | None, top_k: int,
               filters: dict[str, Any] | None = None) -> list[tuple[str, float]]:
        if vector is None and self.server_embeds:
            if not text.strip():
                return []
            f = self._filters(filters)
            bm25_q: dict[str, Any] = {"rank_by": ["text", "BM25", text], "top_k": top_k}
            ann_q: dict[str, Any] = {"rank_by": ["text", "ANN", ["Embed", text]], "top_k": top_k}
            if f is not None:
                bm25_q["filters"] = f
                ann_q["filters"] = f
            data = self._post(f"/v2/namespaces/{self._ns(namespace)}/query", {"queries": [bm25_q, ann_q]})
            results = data.get("results")
            if not results:
                return []
            rankings = [[row["id"] for row in leg.get("rows", [])] for leg in results]
            return rrf(rankings)[:top_k]
        return super().hybrid(namespace, text, vector, top_k, filters)
