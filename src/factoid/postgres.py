"""The system of record in Postgres, for many processes writing at once or a hosted deployment.

    from factoid.stores import Postgres

    class Project(Settings):
        store = Postgres()  # the URL comes from FACTOID_POSTGRES_URL, or libpq's PGHOST, PGUSER, PGPASSWORD, ...

Install it with `factoid[postgres]` (psycopg 3). `PostgresStore` has the same methods as the SQLite `Store` and keeps
the same tables, in one Postgres schema per project (`factoid` unless the setting names another).

Many writers at once: every write transaction first takes a transaction-level advisory lock for the schema, so writes
from all processes apply one at a time, as they do in SQLite. Writes are short (one fact, one entity, or one
document's rows; model calls happen outside them), so ingest from many processes still runs in parallel where the time
goes. Because events are numbered under that lock, an event with a lower `seq` always commits before one with a higher
`seq`, and an export that read up to event N never misses an event below N that committed later. Reads take no lock.

Each transaction sets the schema it searches, and nothing is set for a session, so the store and the index work
through a connection pooler that may hand each transaction another server connection, as PgBouncer in transaction mode
does.
"""

from __future__ import annotations

import hashlib
import os
import queue
import re
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from typing import Any

from .search import Index
from .store import Store

__all__ = ["PostgresIndex", "PostgresStore"]

_T = 'text collate "C"'  # byte order, as SQLite sorts text

SCHEMA = f"""
create table if not exists documents (
    id {_T} primary key, class {_T} not null, uri {_T}, title {_T}, source_datetime {_T}, metadata {_T},
    text {_T} not null, content_hash {_T}, ingested_at {_T} not null
);
create table if not exists revisions (
    document_id {_T} not null, n integer not null, text {_T} not null, metadata {_T}, source_datetime {_T},
    saved_at {_T} not null, primary key (document_id, n)
);
create table if not exists passages (
    document_id {_T} not null, n integer not null, start integer not null, "end" integer not null,
    speaker {_T}, said_at {_T}, primary key (document_id, n)
);
create table if not exists chunks (
    id {_T} primary key, document_id {_T} not null, n integer not null, first_passage integer not null,
    last_passage integer not null, text {_T} not null, situation {_T}
);
create index if not exists chunks_document on chunks(document_id);
create table if not exists facts (
    id {_T} primary key, class {_T} not null, text {_T} not null, document_id {_T} not null, chunk_id {_T},
    status {_T} not null default 'current', traits {_T} not null default '{{}}',
    trait_scores {_T} not null default '{{}}', valid_from {_T}, expires {_T}, valid_until {_T}, lifetime {_T},
    source_datetime {_T}, extracted_at {_T} not null, scores {_T} not null default '{{}}', fingerprint {_T},
    created_at {_T} not null, updated_at {_T} not null, revision integer,
    rowid bigint generated always as identity
);
create index if not exists facts_document on facts(document_id);
create index if not exists facts_status on facts(status);
create table if not exists quotes (
    fact_id {_T} not null, document_id {_T} not null, passage_n integer not null, start integer not null,
    "end" integer not null, text {_T} not null, speaker {_T}, said_at {_T}, section {_T}, attrs {_T},
    rowid bigint generated always as identity, text_hash {_T}
);
create index if not exists quotes_fact on quotes(fact_id);
alter table quotes add column if not exists text_hash {_T};
create table if not exists mentions (
    fact_id {_T} not null, text {_T} not null, kind {_T}, role {_T} not null default 'about', entity_id {_T},
    method {_T}, confidence double precision, rowid bigint generated always as identity, document_id {_T}
);
create index if not exists mentions_fact on mentions(fact_id);
alter table mentions add column if not exists document_id {_T};
create index if not exists mentions_entity on mentions(entity_id);
create table if not exists entities (
    id {_T} primary key, class {_T} not null, kind {_T}, name {_T} not null, aliases {_T} not null default '[]',
    props {_T} not null default '{{}}', created_at {_T} not null, merged_into {_T},
    rowid bigint generated always as identity
);
create index if not exists entities_name on entities(lower(name));
create table if not exists entity_keys (
    key {_T} not null, value {_T} not null, entity_id {_T} not null, primary key (key, value)
);
create table if not exists relations (
    fact_id {_T} not null, other_id {_T} not null, relation {_T} not null, at {_T} not null,
    rowid bigint generated always as identity, primary key (fact_id, other_id, relation)
);
create index if not exists relations_other on relations(other_id);
create table if not exists events (
    seq bigint generated always as identity primary key, at {_T} not null, type {_T} not null,
    subject {_T} not null, data {_T} not null default '{{}}'
);
create index if not exists events_subject on events(subject);
create table if not exists export_cursors (
    name {_T} primary key, seq bigint not null, at {_T} not null
);
"""

_SCHEMA_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")

# The most connections a store opens for reads that overlap, besides its own, so it stays well inside a hosted
# database's `max_connections`.
_READERS = 4


def _sql(sql: str) -> str:
    """`?` placeholders to psycopg's `%s`. The framework's SQL has no `?` inside string literals."""
    return sql.replace("%", "%%").replace("?", "%s")


def _path(schema: str) -> str:
    """The statement that makes the transaction it runs in search `schema`, then `public`, where pgvector's type is."""
    return f"select set_config('search_path', '\"{schema}\", public', true)"


@contextmanager
def _searching(conn: Any, schema: str) -> Iterator[None]:
    """Statements sent inside it search `schema`: they go out after the path in one pipeline, which runs them as one
    transaction, so read their rows after it ends. Inside a write's pipeline, the write set the path."""
    if conn.pgconn.pipeline_status:
        yield
        return
    with conn.pipeline():
        conn.execute(_path(schema))
        yield


def _key(*parts: str) -> int:
    """A 64-bit advisory lock key for these names."""
    return int.from_bytes(hashlib.sha256(":".join(("factoid", *parts)).encode()).digest()[:8], "big", signed=True)


class _Db:
    """A psycopg connection that takes the `?` placeholders the store's SQL uses."""

    def __init__(self, conn: Any):
        self.conn = conn

    def execute(self, sql: str, params: Iterable[Any] | None = None) -> Any:
        params = tuple(params) if params is not None else ()
        return self.conn.execute(_sql(sql), params) if params else self.conn.execute(sql)

    def executemany(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        if rows:
            with self.conn.cursor() as cur:
                cur.executemany(_sql(sql), rows)


class _Lock:
    """The store's reentrant lock, which knows when a thread waits for it. A read takes it only if this thread holds it
    already, or if it is free and no thread waits, so a stream of reads cannot hold off a write."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._waiting: list[None] = []  # one per thread blocked in `__enter__`; append and pop are atomic
        self._holder: int | None = None  # the thread inside `with`
        self._depth = 0

    def __enter__(self) -> None:
        self._waiting.append(None)
        try:
            self._lock.acquire()
        finally:
            self._waiting.pop()
        self._holder, self._depth = threading.get_ident(), self._depth + 1

    def __exit__(self, *_: object) -> None:
        self._depth -= 1
        if not self._depth:
            self._holder = None
        self._lock.release()

    def acquire_to_read(self) -> bool:
        held = self._holder == threading.get_ident()
        return (held or not self._waiting) and self._lock.acquire(blocking=False)

    def release(self) -> None:
        self._lock.release()


class PostgresStore(Store):
    """The store in a Postgres schema, on one connection that writes take turns on, under a lock. A read uses it while
    no write holds it or waits for it, and otherwise one of up to `_READERS` more, opened as they are needed."""

    def __init__(self, url: str = "", *, schema: str = "factoid"):
        if not _SCHEMA_NAME.fullmatch(schema):
            raise ValueError(f"schema must be a lowercase name of letters, digits, and _; got {schema!r}")
        self.path = None
        self.url = url
        self.schema = schema
        self._lock = _Lock()
        self._write_key = _key("write", schema)
        self._closed = False
        self._readers: queue.LifoQueue[Any] = queue.LifoQueue()  # read connections not in use, the last used on top
        for _ in range(_READERS):
            self._readers.put(None)  # one not opened yet
        self._conn = self._connect()
        self.db = _Db(self._conn)
        # One round trip: a query string of many statements runs as one transaction, so two processes creating the
        # same tables at once take turns under the lock.
        self._conn.execute(f'select pg_advisory_xact_lock({self._write_key}); create schema if not exists "{schema}"; '
                           f'set local search_path to "{schema}"; {SCHEMA}')

    def _connect(self) -> Any:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as err:
            raise RuntimeError("the Postgres store needs psycopg: install factoid[postgres], or add psycopg[binary] "
                               "to the project's dependencies") from err
        # No prepared statements: a pooler in transaction mode may run the next on a connection that never saw them.
        return psycopg.connect(self.url, autocommit=True, row_factory=dict_row, application_name="factoid",
                               prepare_threshold=None)

    def close(self) -> None:
        """Close every connection, once the write, the reads, and any other close under way end. A read after that
        raises."""
        with self._lock:  # held until the reads end too, so a second close waits for the first
            with suppress(Exception):
                self._conn.close()
            self._closed = True  # only now: a read of a closed store is handed this connection
            for conn in [self._readers.get() for _ in range(_READERS)]:
                self._readers.put(None)
                if conn is not None:
                    with suppress(Exception):
                        conn.close()

    @contextmanager
    def tx(self) -> Iterator[Any]:
        """A write's statements are sent together, in a pipeline, and Postgres answers them in one round trip at the
        end, or sooner when the write reads rows. A transaction opened inside another is part of it."""
        with self._lock:
            if self._conn.pgconn.pipeline_status:  # this thread's write is under way
                yield self.db
                return
            try:
                with self._conn.pipeline():  # leaving it sends what is left before it reads, as a fetch does
                    self._conn.execute("begin")
                    self._conn.execute("select pg_advisory_xact_lock(%s)", (self._write_key,))
                    self._conn.execute(_path(self.schema))
                    yield self.db
                    self._conn.execute("commit")
            except BaseException:
                from psycopg.pq import TransactionStatus

                if not self._conn.closed and self._conn.info.transaction_status != TransactionStatus.IDLE:
                    try:
                        self._conn.execute("rollback")
                    except Exception:  # closed, so nothing commits on it later: the write's own error goes on
                        with suppress(Exception):
                            self._conn.close()
                raise

    @contextmanager
    def _reading(self) -> Iterator[Any]:
        """A connection to read on: the store's own while no other thread holds it or waits for it, or while this
        thread's write transaction holds it, whose writes the read must see, so one thread alone opens no other.
        Otherwise a read connection, and a read waits while all of them are busy. A closed store hands out its closed
        connection, so the read raises."""
        if self._lock.acquire_to_read():
            try:
                if not self._conn.closed:
                    yield from self._dropping_idle(self._conn)
                    return
            finally:
                self._lock.release()
        conn = self._readers.get()
        try:
            if self._closed:
                yield self._conn
                return
            if conn is None or conn.closed:  # not opened yet, or dropped
                conn = self._connect()
            yield from self._dropping_idle(conn)
        finally:
            self._readers.put(conn)

    def _dropping_idle(self, conn: Any) -> Iterator[Any]:
        """Yields `conn`. When a read finds it dropped, as by a server restart, the idle read connections are closed
        too, so the reads after it open new ones instead of failing one each."""
        try:
            yield conn
        except Exception:
            if conn.closed:
                idle = []
                with suppress(queue.Empty):
                    while True:
                        idle.append(self._readers.get_nowait())
                for each in idle:
                    self._readers.put(None)
                    if each is not None:
                        with suppress(Exception):  # dropped either way, and the read's own error goes on
                            each.close()
            raise

    def query(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[Any]:
        with self._reading() as conn:
            with _searching(conn, self.schema):
                read = _Db(conn).execute(sql, params)
            return read.fetchall()

    def one(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> Any | None:
        with self._reading() as conn:
            with _searching(conn, self.schema):
                read = _Db(conn).execute(sql, params)
            return read.fetchone()

    def _in(self, sql: str, ids: list[str], before: tuple[Any, ...] = (), after: tuple[Any, ...] = (),
            size: int = 500) -> list[Any]:
        """Run `sql` over all of `ids` in one query: its `in ({ids})` reads `= any(?)`, with the ids as one array."""
        return self.query(sql.replace("in ({ids})", "= any(?)"), (*before, list(ids), *after)) if ids else []

    def fact_parts(self, ids: list[str]) -> tuple[list[Any], list[Any], list[Any]]:
        """As `Store.fact_parts`, in one round trip: the three reads go out together, in a pipeline. Each sees what had
        committed when it ran, so the parts of a fact saved after the first are left out with it."""
        if not ids:
            return [], [], []
        with self._reading() as conn:
            # Inside a write transaction's pipeline, queue onto it directly (a nested pipeline would sync first);
            # otherwise open one so leaving it sends and answers all three together.
            with _searching(conn, self.schema):
                reads = [conn.execute(sql, (list(ids),)) for sql in (
                    "select * from facts where id = any(%s)",
                    "select *, rowid as _n from quotes where fact_id = any(%s)",
                    "select *, rowid as _n from mentions where fact_id = any(%s)")]
            rows, *parts = [read.fetchall() for read in reads]
        found = {r["id"] for r in rows}
        quotes, mentions = ([r for r in sorted(part, key=lambda r: r["_n"]) if r["fact_id"] in found] for part in parts)
        return rows, quotes, mentions

    def _replace(self, db: Any, table: str, columns: Iterable[str], key: Iterable[str],
                 rows: list[tuple[Any, ...]], keep: tuple[str, ...] = ()) -> None:
        columns, key = tuple(columns), tuple(key)
        where = " and ".join(f"{k} = ?" for k in key)
        at = [columns.index(k) for k in key]
        values = ", ".join(f"coalesce((select {c} from gone), ?)" if c in keep else "?" for c in columns)
        # One statement a row. Counting the deleted rows ends the delete before the insert, which the key needs.
        db.executemany(f"with gone as (delete from {table} where {where} returning *) insert into {table} "
                       f"({', '.join(columns)}) select {values} where (select count(*) from gone) >= 0",
                       [(*(row[i] for i in at), *row) for row in rows])

    def _insert_ignore(self, db: Any, table: str, columns: Iterable[str], rows: list[tuple[Any, ...]]) -> None:
        columns = tuple(columns)
        db.executemany(f"insert into {table} ({', '.join(columns)}) values ({','.join('?' * len(columns))}) "
                       "on conflict do nothing", rows)

    def _has_trait(self, column: str) -> str:
        return f"{column}::jsonb @> jsonb_build_array(?::text)"

    @contextmanager
    def exporting(self, name: str) -> Iterator[None]:
        """Two runs of one export, in any processes, take turns: an advisory lock held by a transaction open on a
        connection of its own while the run lasts, so the store's shared connection stays free while a run waits, and
        a pooler keeps the lock and its release on one server connection."""
        import psycopg

        with self._export_lock(name), psycopg.connect(self.url, autocommit=True) as conn, conn.transaction():
            conn.execute("select pg_advisory_xact_lock(%s)", (_key("export", self.schema, name),))
            yield


# -- search ------------------------------------------------------------------------------------------------------

_INDEX_SCHEMA = f"""
create table if not exists index_rows (
    ns {_T} not null, id {_T} not null, text {_T} not null default '', attrs jsonb not null default '{{}}',
    vector vector, tsv tsvector generated always as (to_tsvector('simple', text)) stored, primary key (ns, id)
);
create index if not exists index_rows_tsv on index_rows using gin (tsv);
"""

_WORD = re.compile(r"[A-Za-z0-9]+")


class PostgresIndex(Index):
    """A search index in Postgres: full text search (the `simple` configuration, ranked with `ts_rank`) for the
    keyword side, and exact cosine search with pgvector for the vector side. It needs the `vector` extension, which
    Factoid creates if the user may.

    The URL works as for `factoid.stores.Postgres`: `url`, or the `env` variable, or libpq's own variables. It connects
    on first use, so a `settings.py` that names it can be imported without a database. With a Postgres store of the
    same URL and schema, it uses the store's connections instead of opening its own: it sets up when the app opens,
    writes through the store's writes, and reads on whichever of them is free."""

    def __init__(self, url: str | None = None, *, schema: str = "factoid", env: str = "FACTOID_POSTGRES_URL"):
        if not _SCHEMA_NAME.fullmatch(schema):
            raise ValueError(f"schema must be a lowercase name of letters, digits, and _; got {schema!r}")
        self.url, self.schema, self.env = url, schema, env
        self._lock = threading.RLock()
        self._conn: Any = None
        self._store: PostgresStore | None = None

    def __repr__(self) -> str:
        return f"PostgresIndex(schema={self.schema!r})"

    def _share(self, store: Any) -> None:
        """Use the store's connections, when it is the same database and schema, until the store is closed. The index
        sets up now, as the app opens, so it never sets up inside a write."""
        if not isinstance(store, PostgresStore) or \
                (store.url, store.schema) != (self.url or os.environ.get(self.env, ""), self.schema):
            return
        with self._lock:
            if self._store is not None and self._store._conn.closed:  # closed, or dropped as by a server restart
                self._conn = self._store = None
            if self._conn is None and self._store is None:
                lock, self._store, self._lock = self._lock, store, store._lock
                try:
                    self._db()  # its setup is one string of many statements, which a pipelined write refuses
                except BaseException:  # as pgvector missing: the index is left as it was, for the next app
                    self._store, self._lock = None, lock
                    raise

    def _forget_closed_store(self) -> None:
        """Every app built from one settings class shares its index, so the store it shares may be another app's,
        and closed. A store whose connection dropped, as after a server restart, stays shared: its writes fail, and so
        do the index's."""
        if self._store is not None and self._store._closed:
            self._conn = self._store = None

    def _db(self) -> Any:
        with self._lock:
            self._forget_closed_store()
            if self._conn is None:
                import psycopg
                from psycopg.rows import dict_row

                conn = self._store._conn if self._store is not None else psycopg.connect(
                    self.url or os.environ.get(self.env, ""), autocommit=True, row_factory=dict_row,
                    application_name="factoid", prepare_threshold=None)  # as the store's, for a pooler
                # The server's default path first, so the extension goes where a new connection would put it.
                conn.execute(f'select pg_advisory_xact_lock({_key("write", self.schema)}); set local search_path to '
                             f'default; create extension if not exists vector; create schema if not exists '
                             f'"{self.schema}"; set local search_path to "{self.schema}", public; {_INDEX_SCHEMA}')
                self._conn = conn
            return self._conn

    def close(self) -> None:
        """Close the index's own connection. A store's connections stay open for the store."""
        with self._lock:
            if self._conn is not None and self._store is None:
                self._conn.close()
            self._conn = self._store = None

    def _read(self, sql: str, params: tuple[Any, ...]) -> list[Any]:
        """Rows for a read. Once set up on a store it shares, it reads on whichever of the store's connections is free,
        so it waits for no write. Before that, on its own connection, or once that store closes, it reads under its
        lock, which forgets a closed store."""
        store = self._store
        if store is not None and self._conn is not None:
            with store._reading() as conn:
                if not conn.closed:
                    with _searching(conn, self.schema):
                        read = conn.execute(sql, params)
                    return read.fetchall()
        with self._lock:
            db = self._db()
            with _searching(db, self.schema):
                read = db.execute(sql, params)
            return read.fetchall()

    def upsert(self, namespace: str, rows: list[dict[str, Any]]) -> None:
        from psycopg.types.json import Jsonb

        last = {row["id"]: row for row in rows}  # a row named twice in one save: the last one holds
        values = [(namespace, id_, row.get("text", "") or "",
                   Jsonb({k: v for k, v in row.items() if k not in ("id", "text", "vector")}),
                   _vector_text(row.get("vector"))) for id_, row in last.items()]
        if not values:
            return
        with self._lock:
            db, store = self._db(), self._store
            # On a store it shares, a store write, so it is one round trip, or part of the write under way.
            with store.tx() if store is not None else db.transaction(), _searching(db, self.schema), \
                    db.cursor() as cur:
                cur.executemany(
                    "insert into index_rows (ns, id, text, attrs, vector) values (%s, %s, %s, %s, %s::vector) "
                    "on conflict (ns, id) do update set text = excluded.text, attrs = excluded.attrs, "
                    "vector = excluded.vector", values)

    def delete(self, namespace: str, ids: list[str]) -> None:
        if not ids:
            return
        with self._lock:
            db = self._db()
            with _searching(db, self.schema):
                db.execute("delete from index_rows where ns = %s and id = any(%s)", (namespace, list(ids)))

    def vectors(self, namespace: str, ids: list[str]) -> dict[str, list[float]]:
        if not ids:
            return {}
        rows = self._read("select id, vector::real[] as vector from index_rows where ns = %s and id = any(%s) "
                          "and vector is not null", (namespace, list(ids)))
        return {r["id"]: [float(x) for x in r["vector"]] for r in rows}

    def _where(self, filters: dict[str, Any] | None) -> tuple[str, list[Any]]:
        """Filters as LocalIndex reads them: a row passes when any of its values (one, or a list) is one of the
        wanted values (one, or a list)."""
        from psycopg.types.json import Jsonb

        sql, params = "", []
        for key, want in (filters or {}).items():
            wanted = list(want) if isinstance(want, (list, tuple, set)) else [want]
            sql += (" and exists (select 1 from jsonb_array_elements(case jsonb_typeof(attrs -> %s) "
                    "when 'array' then attrs -> %s else jsonb_build_array(attrs -> %s) end) e(v) "
                    "where e.v = any(%s::jsonb[]))")
            params += [key, key, key, [Jsonb(v) for v in wanted]]
        return sql, params

    def bm25(self, namespace: str, text: str, top_k: int, filters: dict[str, Any] | None = None) -> list[str]:
        words = _WORD.findall(text)
        if not words:
            return []
        where, params = self._where(filters)
        query = " | ".join(w.lower() for w in words)
        rows = self._read("select id from index_rows, to_tsquery('simple', %s) q where ns = %s and tsv @@ q" + where +
                          " order by ts_rank(tsv, q) desc, id limit %s", (query, namespace, *params, top_k))
        return [r["id"] for r in rows]

    def nearest(self, namespace: str, vector: list[float], top_k: int,
                filters: dict[str, Any] | None = None) -> list[str]:
        import psycopg

        where, params = self._where(filters)
        try:
            rows = self._read("select id from index_rows where ns = %s and vector is not null" + where +
                              " order by vector <=> %s::vector, id limit %s",
                              (namespace, *params, _vector_text(vector), max(top_k, 1)))
        except psycopg.errors.DataException as err:  # vectors of another length
            raise ValueError(str(err)) from err
        return [r["id"] for r in rows]


def _vector_text(vector: Any) -> str | None:
    if vector is None:
        return None
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"
