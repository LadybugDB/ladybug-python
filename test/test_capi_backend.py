from __future__ import annotations

import threading
import warnings
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

import ladybug as lb
import pytest

if TYPE_CHECKING:
    from type_aliases import ConnDB


def test_capi_backend_basic_query() -> None:
    db = lb.Database(":memory:")
    conn = lb.Connection(db)

    result = conn.execute("RETURN 1 AS a;")
    assert result.get_next() == [1]

    conn.close()
    db.close()


def test_capi_backend_parameter_binding() -> None:
    db = lb.Database(":memory:")
    conn = lb.Connection(db)

    assert conn.execute("RETURN $x + 1 AS v;", {"x": 1}).get_next()[0] == 2
    assert conn.execute("RETURN $d AS v;", {"d": date(2024, 1, 2)}).get_next()[
        0
    ] == date(2024, 1, 2)
    assert conn.execute(
        "RETURN $ts AS v;", {"ts": datetime(2024, 1, 2, 3, 4, 5)}
    ).get_next()[0] == datetime(2024, 1, 2, 3, 4, 5)
    assert conn.execute("RETURN $v AS v;", {"v": {"a": 1, "b": [1, 2]}}).get_next()[
        0
    ] == {
        "a": 1,
        "b": [1, 2],
    }

    conn.close()
    db.close()


def test_capi_scan_tables_dropped_on_failed_query(conn_db_in_mem: ConnDB) -> None:
    pd = pytest.importorskip("pandas")
    conn, _ = conn_db_in_mem
    df = pd.DataFrame({"v": range(100)})

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        for _ in range(10):
            with pytest.raises(RuntimeError):
                conn.execute("LOAD FROM $df RETURN no_such_column", {"df": df})
            with pytest.raises(RuntimeError):
                conn.execute(
                    "LOAD FROM $df WHERE v >= $low RETURN no_such_column",
                    {"df": df, "low": 5},
                )

    assert caught == []
    names = [row[0] for row in conn.execute("CALL show_tables() RETURN name").get_all()]
    assert [name for name in names if name.startswith("__lbug_capi_scan_")] == []


def test_capi_concurrent_dataframe_scans_do_not_drop_each_others_tables(
    conn_db_in_mem: ConnDB,
) -> None:
    pd = pytest.importorskip("pandas")
    conn, _ = conn_db_in_mem
    errors: list[Exception] = []

    def scan(n: int) -> None:
        df = pd.DataFrame({"v": range(n)})
        for _ in range(50):
            try:
                rows = conn.execute(
                    "LOAD FROM $df RETURN count(*)", {"df": df}
                ).get_all()
                if rows != [[n]]:
                    errors.append(AssertionError(f"Expected [[{n}]], got {rows}"))
            except Exception as exc:
                errors.append(exc)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        threads = [threading.Thread(target=scan, args=(n,)) for n in (10, 20, 30, 40)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert errors == []
    assert caught == []
    names = [row[0] for row in conn.execute("CALL show_tables() RETURN name").get_all()]
    assert [name for name in names if name.startswith("__lbug_capi_scan_")] == []


def test_capi_scan_table_ownership_is_call_local_and_cleaned_up_on_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pd = pytest.importorskip("pandas")

    class _FakeResult:
        def __init__(self, *, success: bool = True, error: str = "") -> None:
            self._success = success
            self._error = error

        def isSuccess(self) -> bool:
            return self._success

        def getErrorMessage(self) -> str:
            return self._error

        def hasNextQueryResult(self) -> bool:
            return False

        def close(self) -> None:
            pass

    class _FakeDatabase:
        _use_pybind_backend = False
        read_only = False
        is_closed = False

        def _register_connection(self, connection: object) -> None:
            del connection

        def init_database(self) -> None:
            pass

    class _FakeCapiConnection:
        _query_timeout_ms = 0

        def __init__(self) -> None:
            self.lock = threading.Lock()
            self.live_tables: set[str] = set()
            self.created: list[str] = []
            self.dropped: list[str] = []
            self.barrier = threading.Barrier(2)
            self.mode = "concurrent"

        def create_arrow_table(self, table_name: str, value: Any) -> _FakeResult:
            del value
            with self.lock:
                self.live_tables.add(table_name)
                self.created.append(table_name)
            return _FakeResult()

        def query(self, query: str) -> _FakeResult:
            if self.mode == "concurrent":
                # Force both threads to have registered their scan tables before
                # either thread finishes and drops its table.
                self.barrier.wait(timeout=5)
                with self.lock:
                    assert any(name in query for name in self.live_tables)
                return _FakeResult()
            if self.mode == "query_raises":
                msg = "query blew up"
                raise RuntimeError(msg)
            if self.mode == "drop_raises":
                msg = "original query failure"
                raise RuntimeError(msg)
            return _FakeResult(success=False, error="binder failure")

        def drop_arrow_table(self, table_name: str) -> _FakeResult:
            if self.mode == "drop_raises":
                msg = "drop failed"
                raise RuntimeError(msg)
            with self.lock:
                if table_name not in self.live_tables:
                    return _FakeResult(
                        success=False, error=f"Table {table_name} does not exist."
                    )
                self.live_tables.remove(table_name)
                self.dropped.append(table_name)
            return _FakeResult()

    fake_native = _FakeCapiConnection()
    database = _FakeDatabase()
    monkeypatch.setattr(
        lb.Connection,
        "init_connection",
        lambda self: setattr(self, "_connection", fake_native),
    )
    monkeypatch.setattr(lb.Connection, "_using_pybind_backend", lambda self: False)
    monkeypatch.setattr(
        lb.Connection, "_should_use_pybind_for_scan", lambda self, *_: False
    )
    monkeypatch.setattr(
        lb.Connection,
        "_arrow_table_column_names",
        lambda self, value: list(value.columns),
    )
    conn = lb.Connection(database)  # type: ignore[arg-type]
    df = pd.DataFrame({"v": [1, 2, 3]})

    # 1. Two overlapping threads must each drop only their own scan table.
    errors: list[Exception] = []

    def run_scan() -> None:
        try:
            conn.execute("LOAD FROM $df RETURN v", {"df": df})
        except Exception as exc:
            errors.append(exc)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        t1 = threading.Thread(target=run_scan)
        t2 = threading.Thread(target=run_scan)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    assert errors == []
    assert caught == []
    assert len(fake_native.created) == 2
    assert set(fake_native.dropped) == set(fake_native.created)
    assert fake_native.live_tables == set()

    # 2. Failed QueryResult drops its table.
    fake_native.mode = "binder_error"
    with pytest.raises(RuntimeError, match="binder failure"):
        conn.execute("LOAD FROM $df RETURN no_such_column", {"df": df})
    assert fake_native.live_tables == set()

    # 3. Exception raised from query() drops its table.
    fake_native.mode = "query_raises"
    with pytest.raises(RuntimeError, match="query blew up"):
        conn.execute("LOAD FROM $df RETURN v", {"df": df})
    assert fake_native.live_tables == set()

    # 4. Exception raised during drop cleanup warns without masking query error.
    fake_native.mode = "drop_raises"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        with pytest.raises(RuntimeError, match="original query failure"):
            conn.execute("LOAD FROM $df RETURN v", {"df": df})
    assert len(caught) == 1
    assert "drop failed" in str(caught[0].message)
