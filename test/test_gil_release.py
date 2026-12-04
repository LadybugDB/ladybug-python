from __future__ import annotations

import json
import subprocess
import sys
import textwrap

import ladybug as lb
import pytest
from type_aliases import ConnDB

# A call that waits for the connection while holding the GIL deadlocks against a
# DataFrame scan on another thread, so each scenario runs in its own interpreter.
PRELUDE = """
import json, threading, time
import ladybug as lb
import numpy as np
import pandas as pd
import pyarrow as pa

db = lb.Database(":memory:")
conn = lb.Connection(db)
conn.execute("CREATE NODE TABLE person(id INT64 PRIMARY KEY)")
conn.execute("CREATE REL TABLE knows(FROM person TO person)")
conn.execute("UNWIND range(1, 3) AS i CREATE (:person {id: i})")
conn.execute("MATCH (a:person), (b:person) WHERE a.id < b.id CREATE (a)-[:knows]->(b)")
people = pa.table({"id": pa.array([1, 2, 3], pa.int64())})
flat = pa.table({"from": pa.array([1, 2], pa.int64()), "to": pa.array([2, 3], pa.int64())})
indices = pa.table({"to": pa.array([1, 2], pa.uint64())})
indptr = pa.table({"indptr": pa.array([0, 1, 2, 2], pa.uint64())})
edges = np.empty(6, dtype=np.int64)
deadline = time.monotonic() + 2
scans, errors = 0, []


def scan():
    global scans
    df = pd.DataFrame({"v": np.arange(50_000, dtype=np.int64)})
    while time.monotonic() < deadline:
        try:
            conn.execute("LOAD FROM $df RETURN count(*)", {"df": df}).get_all()
            scans += 1
        except Exception as e:
            errors.append(repr(e))
"""

EPILOGUE = """
scanner = threading.Thread(target=scan)
scanner.start()
calls = 0
while time.monotonic() < deadline:
    call()
    calls += 1
scanner.join()
print(json.dumps({"scans": scans, "calls": calls, "errors": errors}))
"""

CALLS = {
    "prepare": """
# Kept until the scan stops: destroying a statement while another thread executes
# races on the engine's statement map (LadybugDB/ladybug#1718).
kept = []


def call():
    kept.append(conn.prepare("RETURN $x + 1"))
""",
    "create_arrow_table": """
def call():
    conn.create_arrow_table("people", people)
    conn.drop_arrow_table("people")
""",
    "create_arrow_table_fails": """
def call():
    try:
        conn.create_arrow_table("person", pd.DataFrame({"id": [1, 2]}))
    except RuntimeError:
        return
    raise AssertionError("the name is taken, so create_arrow_table must fail")
""",
    "create_arrow_rel_table": """
def call():
    conn.create_arrow_table("people", people)
    conn.create_arrow_rel_table("knows_flat", flat, "people", "people")
    conn.drop_arrow_table("knows_flat")
    conn.drop_arrow_table("people")
""",
    "create_arrow_rel_table_csr": """
def call():
    conn.create_arrow_table("people", people)
    conn.create_arrow_rel_table(
        "knows_csr", indices, "people", "people",
        layout=lb.ArrowRelTableLayout.CSR, indptr_dataframe=indptr,
    )
    conn.drop_arrow_table("knows_csr")
    conn.drop_arrow_table("people")
""",
    "get_num_nodes": """
def call():
    assert conn._connection.get_num_nodes("person") == 3
""",
    "get_num_rels": """
def call():
    assert conn._connection.get_num_rels("knows") == 3
""",
    "get_all_edges_for_torch_geometric": """
def call():
    conn._connection.get_all_edges_for_torch_geometric(edges, "person", "knows", "person", 2)
    assert edges.tolist() == [0, 0, 1, 1, 2, 2], edges
""",
}

# Methods of the pybind connection, used by the torch-geometric store.
PYBIND_ONLY = {"get_num_nodes", "get_num_rels", "get_all_edges_for_torch_geometric"}


def _using_pybind_backend() -> bool:
    return lb.Database(":memory:", lazy_init=True)._use_pybind_backend


@pytest.mark.parametrize("call", sorted(CALLS))
def test_call_does_not_block_a_dataframe_scan(call: str) -> None:
    if call in PYBIND_ONLY and not _using_pybind_backend():
        pytest.skip(f"{call} is a pybind connection method")
    script = textwrap.dedent(PRELUDE) + CALLS[call] + textwrap.dedent(EPILOGUE)
    try:
        proc = subprocess.run(
            [sys.executable, "-W", "ignore::DeprecationWarning", "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"{call} deadlocked with a DataFrame scan on another thread")
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "Exception in thread" not in proc.stderr, proc.stderr[-2000:]
    counts = json.loads(proc.stdout.splitlines()[-1])
    assert counts["errors"] == [], counts
    assert counts["scans"] > 0, counts
    assert counts["calls"] > 0, counts


def _three_people_who_know_each_other(conn: lb.Connection) -> None:
    conn.execute("CREATE NODE TABLE person(id INT64 PRIMARY KEY)")
    conn.execute("CREATE REL TABLE knows(FROM person TO person)")
    conn.execute("UNWIND range(1, 3) AS i CREATE (:person {id: i})")
    conn.execute(
        "MATCH (a:person), (b:person) WHERE a.id < b.id CREATE (a)-[:knows]->(b)"
    )


def test_edges_for_torch_geometric_need_room_for_every_edge(
    conn_db_in_mem: ConnDB,
) -> None:
    if not _using_pybind_backend():
        pytest.skip("get_all_edges_for_torch_geometric is a pybind connection method")
    np = pytest.importorskip("numpy")
    conn, _ = conn_db_in_mem
    _three_people_who_know_each_other(conn)
    edges = np.empty(4, dtype=np.int64)
    with pytest.raises(
        RuntimeError, match="The edge array has 4 values; knows needs 6"
    ):
        conn._connection.get_all_edges_for_torch_geometric(
            edges, "person", "knows", "person", 2
        )


def test_edges_for_torch_geometric_go_into_the_callers_array(
    conn_db_in_mem: ConnDB,
) -> None:
    if not _using_pybind_backend():
        pytest.skip("get_all_edges_for_torch_geometric is a pybind connection method")
    np = pytest.importorskip("numpy")
    conn, _ = conn_db_in_mem
    _three_people_who_know_each_other(conn)
    fetch = conn._connection.get_all_edges_for_torch_geometric
    with pytest.raises(RuntimeError, match="The query batch size must be positive"):
        fetch(np.empty(6, dtype=np.int64), "person", "knows", "person", 0)
    # A converted copy would receive the edges instead of the caller's array.
    with pytest.raises(TypeError):
        fetch(np.empty(6, dtype=np.float64), "person", "knows", "person", 2)
    with pytest.raises(TypeError):
        fetch(np.empty(12, dtype=np.int64)[::2], "person", "knows", "person", 2)
    read_only = np.empty(6, dtype=np.int64)
    read_only.flags.writeable = False
    with pytest.raises(RuntimeError, match="The edge array is read-only"):
        fetch(read_only, "person", "knows", "person", 2)
    edges = np.empty(6, dtype=np.int64)
    fetch(edges, "person", "knows", "person", 2)
    assert edges.tolist() == [0, 0, 1, 1, 2, 2]


GRAPH = """
import json, threading, time
import ladybug as lb
import numpy as np

db = lb.Database(":memory:")
conn = lb.Connection(db)
conn.execute("CREATE NODE TABLE person(id INT64 PRIMARY KEY)")
conn.execute("CREATE REL TABLE knows(FROM person TO person)")
conn.execute("UNWIND range(0, 199) AS i CREATE (:person {id: i})")
conn.execute("MATCH (a:person), (b:person) WHERE b.id = a.id + 1 CREATE (a)-[:knows]->(b)")
"""

# The two counts share one storage context, so they must not interleave.
COUNTS_FROM_TWO_THREADS = """
deadline = time.monotonic() + 2
results = []


def count(method, name):
    while time.monotonic() < deadline:
        results.append(getattr(conn._connection, method)(name))


threads = [
    threading.Thread(target=count, args=("get_num_nodes", "person")),
    threading.Thread(target=count, args=("get_num_rels", "knows")),
]
for t in threads:
    t.start()
for t in threads:
    t.join()
print(json.dumps({"results": sorted(set(results)), "calls": len(results)}))
"""

# Each fetch sets the thread count per batch and restores it at the end, so two fetches on one
# connection must not interleave.
EDGES_FROM_TWO_THREADS = """
conn._connection.set_max_threads_for_exec(5)
num_values = 2 * conn._connection.get_num_rels("knows")
deadline = time.monotonic() + 2
fetches = []


def fetch():
    edges = np.empty(num_values, dtype=np.int64)
    while time.monotonic() < deadline:
        conn._connection.get_all_edges_for_torch_geometric(edges, "person", "knows", "person", 10)
        fetches.append(1)


threads = [threading.Thread(target=fetch) for _ in range(2)]
for t in threads:
    t.start()
for t in threads:
    t.join()
setting = conn.execute("CALL current_setting('threads') RETURN *").get_all()[0][0]
print(json.dumps({"threads": setting, "fetches": len(fetches)}))
"""

# Edges committed by another connection between two batches must not be written
# past the array, which is sized from the count taken before the fetch.
EDGES_WHILE_ANOTHER_CONNECTION_INSERTS = """
writer = lb.Connection(db)
done = threading.Event()


def insert():
    i = 0
    while not done.is_set():
        writer.execute(
            "MATCH (a:person {id: $a}), (b:person {id: $b}) CREATE (a)-[:knows]->(b)",
            {"a": i % 200, "b": (i * 7) % 200},
        )
        i += 1


thread = threading.Thread(target=insert)
thread.start()
deadline = time.monotonic() + 10
fetches, added = 0, 0
while time.monotonic() < deadline and added == 0:
    edges = np.empty(2 * conn._connection.get_num_rels("knows"), dtype=np.int64)
    try:
        conn._connection.get_all_edges_for_torch_geometric(edges, "person", "knows", "person", 1)
    except RuntimeError as e:
        if "while its edges were fetched" in str(e):
            added += 1
        elif "The edge array has" not in str(e):
            raise
    fetches += 1
done.set()
thread.join()
print(json.dumps({"fetches": fetches, "added": added}))
"""


def _run(script: str) -> dict[str, object]:
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(GRAPH) + textwrap.dedent(script)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.splitlines()[-1])


def test_counts_from_two_threads_on_one_connection() -> None:
    if not _using_pybind_backend():
        pytest.skip("get_num_nodes is a pybind connection method")
    counts = _run(COUNTS_FROM_TWO_THREADS)
    assert counts["results"] == [199, 200], counts
    assert counts["calls"] > 0, counts


def test_edges_for_torch_geometric_from_two_threads_keep_the_thread_count() -> None:
    if not _using_pybind_backend():
        pytest.skip("get_all_edges_for_torch_geometric is a pybind connection method")
    counts = _run(EDGES_FROM_TWO_THREADS)
    assert counts["threads"] == "5", counts
    assert counts["fetches"] > 0, counts


def test_edges_for_torch_geometric_while_another_connection_inserts() -> None:
    if not _using_pybind_backend():
        pytest.skip("get_all_edges_for_torch_geometric is a pybind connection method")
    counts = _run(EDGES_WHILE_ANOTHER_CONNECTION_INSERTS)
    assert counts["added"] == 1, counts
