import sqlite3

import numpy as np
import pytest

from factoid.search import LocalIndex


def _older_file(path):
    with sqlite3.connect(path) as db:  # as 0.1.34 wrote it: full-text rows numbered apart from their rows
        db.executescript("""pragma journal_mode=wal;
                            create table rows (ns text, id text, text text, attrs text, vector blob,
                            primary key (ns, id));
                            create virtual table fts using fts5(ns unindexed, id unindexed, text);""")
        texts = {"a": "Vega pays Orion", "b": "Orion ships parts", "c": "Vega leases"}
        for id_ in "abc":
            db.execute("insert into rows values ('facts', ?, ?, '{}', null)", (id_, texts[id_]))
        for id_ in "bca":
            db.execute("insert into fts values ('facts', ?, ?)", (id_, texts[id_]))
    return path


def test_local_index_file_from_before_rowids_were_shared_saves_and_searches_right(tmp_path):
    index = LocalIndex(_older_file(tmp_path / "index.db"))
    index.upsert("facts", [{"id": "a", "text": "Vega pays Lyra"}])
    index.delete("facts", ["c"])
    assert index.bm25("facts", "Orion", 10) == ["b"]
    assert index.bm25("facts", "Lyra Vega", 10) == ["a"]
    assert index.bm25("facts", "leases", 10) == []


def _read_only(monkeypatch):
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda path, **kw: connect(f"file:{path}?mode=ro", uri=True, **kw))


def test_local_index_older_file_opened_read_only_says_to_open_it_where_it_can_be_written(tmp_path, monkeypatch):
    path = _older_file(tmp_path / "index.db")
    _read_only(monkeypatch)
    with pytest.raises(PermissionError, match="Open it once where it can be written"):
        LocalIndex(path)


def test_local_index_does_not_index_a_new_file_again(tmp_path, monkeypatch):
    connect, statements = sqlite3.connect, []

    def connect_and_trace(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", connect_and_trace)
    LocalIndex(tmp_path / "index.db")
    assert "begin immediate" not in statements


def test_local_index_file_this_version_made_opens_read_only(tmp_path, monkeypatch):
    LocalIndex(tmp_path / "index.db").upsert("facts", [{"id": "a", "text": "Vega pays Orion"}])
    _read_only(monkeypatch)
    assert LocalIndex(tmp_path / "index.db").bm25("facts", "Vega", 3) == ["a"]


def test_local_index_opened_twice_at_once_indexes_an_older_file_once(tmp_path, monkeypatch):
    path, connect, other = _older_file(tmp_path / "index.db"), sqlite3.connect, []

    def connect_and_let_another_open_first(*args, **kwargs):
        monkeypatch.setattr(sqlite3, "connect", connect)
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: sql == "begin immediate" and other.append(LocalIndex(path)))
        return db

    monkeypatch.setattr(sqlite3, "connect", connect_and_let_another_open_first)
    index = LocalIndex(path)
    assert other and index.db.total_changes == 0  # the other open indexed the file, so this one changed nothing
    assert set(index.bm25("facts", "Orion", 10)) == {"a", "b"}


def test_local_index_indexes_again_a_file_an_older_version_writes_to_while_it_is_open(tmp_path):
    index = LocalIndex(tmp_path / "index.db")
    index.upsert("facts", [{"id": "a", "text": "Vega pays Orion"}, {"id": "b", "text": "Orion ships"}])
    with sqlite3.connect(tmp_path / "index.db") as db:  # 0.1.34 saves b again, and numbers its full-text row itself
        db.execute("insert or replace into rows values ('facts', 'b', 'Orion ships crates', '{}', null)")
        db.execute("delete from fts where ns = 'facts' and id = 'b'")
        db.execute("insert into fts values ('facts', 'b', 'Orion ships crates')")
    assert index.bm25("facts", "crates", 10, {"x": None}) == ["b"]  # a filter reads the rows by rowid


def test_local_index_search_after_saves_and_deletes_matches_a_fresh_load(tmp_path):
    rng = np.random.default_rng(0)
    path = tmp_path / "index.db"
    index, other = LocalIndex(path), LocalIndex(path)

    def rows(ids, tag, dims=16):
        return [{"id": i, "text": f"fact {i}", "vector": rng.standard_normal(dims).tolist(), "tag": tag} for i in ids]

    def searches(ix, dims=16):
        queries = [same, *np.random.default_rng(1).standard_normal((20, dims)).tolist()][dims != 16:]
        return [(ix.nearest("facts", q, 3), ix.nearest("facts", q, 5, filters={"tag": "b"})) for q in queries]

    same = rng.standard_normal(16).tolist()  # five rows share it, so their scores tie
    index.upsert("facts", rows([f"f{i}" for i in range(30)], "a"))
    searches(index)  # loads the vectors once; what follows keeps them
    index.upsert("facts", rows([f"f{i}" for i in range(30, 60)], "b"))
    index.upsert("facts", [{"id": f"f8{i}", "text": "same", "vector": same, "tag": ("b",)} for i in range(5)])
    index.upsert("facts", rows(["f3", "f40", "f3"], "b"))  # replaced, and named twice in one save
    index.upsert("facts", [{"id": "f7", "text": "no vector now"}])
    with pytest.raises(TypeError):  # f90 is written before f91 fails, and the next commit saves it
        index.upsert("facts", [*rows(["f90"], "b"), {"id": "f91", "text": "t", "vector": same, "bad": object()}])
    index.delete("facts", ["f0", "f59", "f12", "missing"])
    assert searches(index) == searches(LocalIndex(path))

    other.upsert("facts", rows(["f70", "f71"], "b"))  # another connection to the same file
    assert searches(index) == searches(LocalIndex(path))

    for start in (0, 50):  # every vector again, of a new length, in two saves
        index.upsert("facts", rows([f"f{i}" for i in range(start, start + 50)], "a", dims=8))
        if start == 0:
            with pytest.raises(ValueError):  # vectors of two lengths cannot be searched
                index.nearest("facts", [0.0] * 8, 1)
    assert searches(index, dims=8) == searches(LocalIndex(path), dims=8)


def test_local_index_ranks_rows_of_one_vector_by_id_wherever_they_sit(tmp_path):
    rng = np.random.default_rng(0)
    index = LocalIndex(tmp_path / "index.db")
    tied = rng.standard_normal(16)
    query = (tied + 0.3 * rng.standard_normal(16)).tolist()  # BLAS scores some of the nine rows a bit apart
    index.nearest("tied", query, 1)
    for i in reversed(range(9)):
        index.upsert("tied", [{"id": f"t{i}", "text": "t", "vector": tied.tolist()}])
    assert index.nearest("tied", query, 3) == LocalIndex(tmp_path / "index.db").nearest("tied", query, 3) == \
        ["t0", "t1", "t2"]
    assert index.nearest("tied", query, 0) == ["t0"]


def test_local_index_searched_and_saved_from_many_threads_matches_a_fresh_load(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    index = LocalIndex(tmp_path / "index.db")
    index.nearest("facts", [1.0] * 256, 1)

    def work(seed):
        rng = np.random.default_rng(seed)
        for _ in range(300):
            if rng.random() < 0.3:
                index.upsert("facts", [{"id": f"r{rng.integers(60)}", "text": "t",
                                        "vector": rng.standard_normal(256).tolist()}])
            elif rng.random() < 0.3:
                index.delete("facts", [f"r{rng.integers(60)}"])
            else:
                index.nearest("facts", rng.standard_normal(256).tolist(), 5)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(work, range(4)))
    queries = np.random.default_rng(9).standard_normal((10, 256)).tolist()
    fresh = LocalIndex(tmp_path / "index.db")
    assert [index.nearest("facts", q, 60) for q in queries] == [fresh.nearest("facts", q, 60) for q in queries]


def test_local_index_loads_every_vector_of_a_namespace_larger_than_one_read(tmp_path):
    rows = [{"id": f"r{i}", "text": "t", "vector": [1.0, i / 5000]} for i in range(5000)]
    LocalIndex(tmp_path / "index.db").upsert("facts", rows)
    found = LocalIndex(tmp_path / "index.db").nearest("facts", [0.0, 1.0], 5000)
    assert found == [f"r{i}" for i in reversed(range(5000))]


def test_a_search_backend_that_does_not_subclass_index_opens_and_searches(make_app):
    from factoid import Settings

    class PassThrough:
        """Every public call goes to a LocalIndex, as a wrapper around another backend would."""

        def __init__(self):
            self.inner = LocalIndex(None)

        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)
            return getattr(self.inner, name)

    class Project(Settings):
        search = PassThrough()

    assert make_app(Project, documents=[], entities=[], facts=[]).search_facts("Vega") == []
