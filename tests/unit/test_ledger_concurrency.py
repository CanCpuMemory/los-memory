"""Two-connection concurrency: the invariants must hold across independent writers.

The single-connection tests cannot see these failures because one connection
serialises itself. With two connections (the real shape: the 5-minute importer,
an agent CLI, and a cleanup job) the read-then-write window is real. Two
counterexamples were reproduced on 2026-12-05 before the fix:

  * two concurrent ``supersede`` calls left **two active successors** for one
    slot, with the old unit pointing at only one of them;
  * two concurrent ``replace`` calls made one writer raise a raw
    ``sqlite3.IntegrityError`` from the unique revision index.

``add``/``replace``/``supersede`` now take ``BEGIN IMMEDIATE`` before their first
read, so the loser waits, re-reads, and returns a typed result/refusal.
"""
from __future__ import annotations

import sqlite3
import sys
import threading
import time
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from memory_tool.ledger import schema  # noqa: E402
from memory_tool.ledger.schema import LedgerRefusedError  # noqa: E402
from memory_tool.ledger.store import Ledger, content_digest  # noqa: E402


def open_ledger(path: Path) -> tuple[sqlite3.Connection, Ledger]:
    conn = schema.connect(str(path), create=True)
    return conn, Ledger(conn)


def run_parallel(path: Path, action, count: int = 2, timeout: float = 20.0):
    """Run `action(ledger, index)` in `count` threads that start together."""
    barrier = threading.Barrier(count + 1)
    results: list[tuple[int, object]] = []
    errors: list[tuple[int, BaseException]] = []

    def worker(index: int) -> None:
        conn = None
        try:
            conn = schema.connect(str(path), create=False)
            ledger = Ledger(conn)
            barrier.wait(timeout=10)
            results.append((index, action(ledger, index)))
        except BaseException as exc:  # noqa: BLE001 - the test reports the type
            errors.append((index, exc))
        finally:
            if conn is not None:
                conn.close()

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=10)
    for thread in threads:
        thread.join(timeout)
    assert not any(thread.is_alive() for thread in threads), "a worker did not finish"
    return results, errors


def assert_structure(conn: sqlite3.Connection) -> None:
    duplicate = conn.execute(
        "SELECT slot, COUNT(*) FROM units WHERE state='active' AND slot IS NOT NULL "
        "GROUP BY slot HAVING COUNT(*) > 1"
    ).fetchall()
    assert not duplicate, f"duplicate active slot: {duplicate}"
    for row in conn.execute("SELECT id FROM units"):
        revisions = conn.execute(
            "SELECT revision, content, digest FROM revisions WHERE unit_id=? ORDER BY revision",
            (row["id"],),
        ).fetchall()
        assert [item["revision"] for item in revisions] == list(range(1, len(revisions) + 1))
        for item in revisions:
            assert item["digest"] == content_digest(item["content"])


def test_concurrent_adds_to_one_slot_leave_one_active(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "race.sqlite3")
    try:
        with ledger.transaction():
            ledger.add("memory", "初始事实", slot="race")
    finally:
        conn.close()

    def add(ledger: Ledger, index: int):
        with ledger.transaction():
            return ledger.add("memory", f"并发事实 {index}", slot="race")

    results, errors = run_parallel(tmp_path / "race.sqlite3", add)
    assert not errors, errors
    assert len(results) == 2
    conn = sqlite3.connect(tmp_path / "race.sqlite3")
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM units WHERE state='active' AND slot='race'"
        ).fetchone()[0] == 1
        assert_structure(conn)
    finally:
        conn.close()


def test_concurrent_replaces_serialise_instead_of_raising(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "replace.sqlite3"
    conn, ledger = open_ledger(path)
    try:
        with ledger.transaction():
            unit_id = ledger.add("memory", "初始内容")["id"]
    finally:
        conn.close()

    original = Ledger._require_unit

    def slow_require(self, unit_id):  # noqa: ANN001 - widening the race window on purpose
        row = original(self, unit_id)
        time.sleep(0.05)
        return row

    monkeypatch.setattr(Ledger, "_require_unit", slow_require)

    def replace(ledger: Ledger, index: int):
        with ledger.transaction():
            return ledger.replace(unit_id, f"替换后 {index}")

    results, errors = run_parallel(path, replace)
    assert not errors, [(index, type(exc).__name__, str(exc)) for index, exc in errors]
    assert sorted(result["revision"] for _index, result in results) == [2, 3]
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        revisions = conn.execute(
            "SELECT revision, content FROM revisions WHERE unit_id=? ORDER BY revision", (unit_id,)
        ).fetchall()
        assert [row["revision"] for row in revisions] == [1, 2, 3]
        assert {row["content"] for row in revisions} >= {"初始内容", "替换后 0", "替换后 1"}
        assert_structure(conn)
    finally:
        conn.close()


def test_concurrent_supersedes_leave_one_successor(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "supersede.sqlite3"
    conn, ledger = open_ledger(path)
    try:
        with ledger.transaction():
            old_id = ledger.add("memory", "旧事实", slot="s-race")["id"]
    finally:
        conn.close()

    original = Ledger._require_unit

    def slow_require(self, unit_id):  # noqa: ANN001
        row = original(self, unit_id)
        time.sleep(0.05)
        return row

    monkeypatch.setattr(Ledger, "_require_unit", slow_require)

    def supersede(ledger: Ledger, index: int):
        with ledger.transaction():
            return ledger.supersede(old_id, f"新事实 {index}")

    results, errors = run_parallel(path, supersede)
    assert len(results) == 1, results
    assert len(errors) == 1, errors
    index, exc = errors[0]
    assert isinstance(exc, LedgerRefusedError), (index, type(exc).__name__, str(exc))
    assert exc.detail_code == "unit_not_active", exc.detail_code
    winner_id = results[0][1]["id"]
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        active = conn.execute(
            "SELECT id FROM units WHERE state='active' AND slot='s-race'"
        ).fetchall()
        assert [row["id"] for row in active] == [winner_id]
        old = conn.execute("SELECT state, superseded_by FROM units WHERE id=?", (old_id,)).fetchone()
        assert old["state"] == "deprecated"
        assert old["superseded_by"] == winner_id
        assert conn.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 2
        assert_structure(conn)
    finally:
        conn.close()
