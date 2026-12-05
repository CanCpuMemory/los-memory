"""Scale guard: snapshot/bundle accounting at 11k units.

The live ledger is ~7.3k units today; the shadow corpus and the next import batch
are already past 11k, so the cap/accounting code must be exercised at that size.
Bulk-inserting the rows directly is deliberate: this test is about the read-side
budget arithmetic, not about the write path (which the property matrix covers).
The temp database has no FTS rows; neither snapshot nor bundle reads FTS.

Wall-clock ceilings are generous (10 s) on purpose: they catch the O(n²) shape,
not CI jitter.
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from memory_tool.ledger import schema  # noqa: E402
from memory_tool.ledger.bundle import BundleOptions, build_bundle  # noqa: E402
from memory_tool.ledger.snapshot import SnapshotOptions, build_snapshot  # noqa: E402
from memory_tool.ledger.store import Ledger, content_digest  # noqa: E402

COUNT = 11_000
CEILING_SECONDS = 10.0


@pytest.fixture(scope="module")
def scale_ledger(tmp_path_factory):
    path = tmp_path_factory.mktemp("scale") / "ledger.sqlite3"
    conn = schema.connect(str(path), create=True)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    units = []
    revisions = []
    for index in range(COUNT):
        unit_id = f"unit_{index:012x}"
        revision_id = f"rev_{index:012x}"
        content = f"规模事实 {index}：第 {index} 条记忆，用于 11k 预算测试"
        created = (base + timedelta(seconds=index)).isoformat(timespec="seconds").replace("+00:00", "Z")
        units.append(
            (unit_id, "memory", None, None, "memory|||", "active", None, None, created, created,
             None, "scale", None)
        )
        revisions.append((revision_id, unit_id, 1, content, content_digest(content), None, created))
    with conn:
        conn.executemany(
            "INSERT INTO units (id, track, project, branch_scope, scope_key, state, slot, "
            "superseded_by, created_at, updated_at, day, origin, origin_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            units,
        )
        conn.executemany(
            "INSERT INTO revisions (revision_id, unit_id, revision, content, digest, "
            "claim_status, created_at) VALUES (?,?,?,?,?,?,?)",
            revisions,
        )
    yield path, conn
    conn.close()


def options(**overrides) -> SnapshotOptions:
    base = {
        "cwd": "/tmp/not-a-repo",
        "project": None,
        "branch": None,
        "alias_map": None,
        "max_entries": 150,
        "max_chars": 200_000,
    }
    base.update(overrides)
    return SnapshotOptions(**base)


def test_snapshot_keeps_the_newest_150_of_11k(scale_ledger) -> None:
    path, conn = scale_ledger
    ledger = Ledger(conn)
    started = time.perf_counter()
    payload = build_snapshot(ledger, options())
    elapsed = time.perf_counter() - started
    bucket = payload["tracks"]["memory"]
    assert bucket["count"] == COUNT
    assert len(bucket["entries"]) == 150
    assert bucket["count"] - bucket["truncated"] == 150
    natural = [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM units WHERE state='active' AND track='memory' "
            "ORDER BY created_at ASC, id ASC"
        )
    ]
    assert [entry["id"] for entry in bucket["entries"]] == natural[-150:]
    assert elapsed < CEILING_SECONDS, f"snapshot took {elapsed:.2f}s at {COUNT} units"


def test_bundle_budget_accounts_for_every_unit_at_11k(scale_ledger) -> None:
    _path, conn = scale_ledger
    ledger = Ledger(conn)
    started = time.perf_counter()
    bundle = build_bundle(
        ledger,
        BundleOptions(
            cwd="/tmp/not-a-repo",
            project=None,
            branch=None,
            alias_map=None,
            max_tokens=600,
        ),
    )
    elapsed = time.perf_counter() - started
    budget = bundle["budget"]
    assert budget["used_tokens"] <= 600
    assert budget["rendered_tokens"] <= budget["used_tokens"]
    considered = sum(section["count"] for section in bundle["sections"].values())
    assert len(bundle["entries"]) + bundle["omitted"]["count"] == considered
    assert bundle["omitted"]["count"] > 0
    assert bundle["entries"], "a 600-token bundle must still emit something"
    assert elapsed < CEILING_SECONDS, f"bundle took {elapsed:.2f}s at {COUNT} units"
