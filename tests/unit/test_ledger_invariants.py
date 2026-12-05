"""Property tests for the writable ledger's structural invariants.

The example tests in `test_ledger_store.py` / `test_ledger_lifecycle.py` pin
specific behaviours; this file generates inputs and asserts the invariants that
must hold *after every* history:

  1. at most one active unit per slot (the write contract's central promise);
  2. every unit's revisions are 1..n with no gap, and every digest matches its
     content;
  3. archive → restore is an identity on content, revision and digest;
  4. a bundle never exceeds its token budget and accounts for every considered
     unit;
  5. importing the same corpus twice creates nothing the second time;
  6. merge → split restores every member byte-for-byte.

Every test builds a temporary ledger; nothing reads a profile database.
"""
from __future__ import annotations

import sys
from pathlib import Path

from hypothesis import assume, given, settings, strategies as st

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from memory_tool.ledger import schema  # noqa: E402
from memory_tool.ledger.bundle import HARD_MAX_TOKENS, BundleOptions, build_bundle  # noqa: E402
from memory_tool.ledger.cleanup import apply_plan, build_plan, revert_plan  # noqa: E402
from memory_tool.ledger.import_evolve import import_evolve  # noqa: E402
from memory_tool.ledger.snapshot import SnapshotOptions, build_snapshot  # noqa: E402
from memory_tool.ledger.store import Ledger, content_digest  # noqa: E402

SAFE = "abc中文 0123456789 .,:;-_/()[]"
SAFE_TEXT = st.text(alphabet=SAFE, min_size=1, max_size=80)
SETTINGS = settings(max_examples=20, deadline=None)


def _safe(text: str) -> bool:
    """The admission layer refuses sensitive shapes; keep generated facts plain."""
    lowered = text.lower()
    return bool(text.strip()) and "sk-" not in lowered and "password" not in lowered and "passwd" not in lowered


def open_ledger(directory: Path) -> tuple[object, Ledger]:
    conn = schema.connect(str(directory / "ledger.sqlite3"), create=True)
    return conn, Ledger(conn)


def assert_invariants(ledger: Ledger) -> None:
    conn = ledger.conn
    duplicates = [
        tuple(row)
        for row in conn.execute(
            "SELECT slot, COUNT(*) FROM units WHERE state='active' AND slot IS NOT NULL "
            "GROUP BY slot HAVING COUNT(*) > 1"
        )
    ]
    assert not duplicates, f"more than one active unit for a slot: {duplicates}"

    for row in conn.execute("SELECT id, state, superseded_by FROM units"):
        assert row["state"] in {"active", "archived", "deprecated"}, row["state"]
        if row["superseded_by"] is not None:
            assert row["superseded_by"] != row["id"], "self-supersede"
            assert conn.execute(
                "SELECT 1 FROM units WHERE id=?", (row["superseded_by"],)
            ).fetchone(), "dangling superseded_by"
        revisions = conn.execute(
            "SELECT revision, content, digest FROM revisions WHERE unit_id=? ORDER BY revision",
            (row["id"],),
        ).fetchall()
        assert revisions, f"unit {row['id']} has no revision"
        assert [item["revision"] for item in revisions] == list(range(1, len(revisions) + 1))
        for item in revisions:
            assert item["digest"] == content_digest(item["content"])


def active_ids(conn, *, state: str = "active") -> list[str]:
    return [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM units WHERE state=? ORDER BY created_at, id", (state,)
        )
    ]


@SETTINGS
@given(
    ops=st.lists(
        st.tuples(st.sampled_from(["add", "replace", "archive", "restore"]), st.integers(0, 2), st.integers(0, 5)),
        max_size=10,
    )
)
def test_slot_and_revision_invariants_survive_random_histories(tmp_path_factory, ops) -> None:
    directory = tmp_path_factory.mktemp("invariants")
    conn, ledger = open_ledger(directory)
    tick = 0
    try:
        for op, slot_index, pick in ops:
            slot = f"s{slot_index}"
            with ledger.transaction():
                if op == "add":
                    tick += 1
                    ledger.add("memory", f"事实 {slot} {tick} {pick}", slot=slot)
                elif op == "replace":
                    candidates = active_ids(conn)
                    if candidates:
                        tick += 1
                        ledger.replace(candidates[pick % len(candidates)], f"事实 {slot} {tick} 更新")
                elif op == "archive":
                    candidates = active_ids(conn)
                    if candidates:
                        ledger.archive(candidates[pick % len(candidates)])
                else:
                    candidates = active_ids(conn, state="archived")
                    if candidates:
                        ledger.restore(candidates[pick % len(candidates)])
            assert_invariants(ledger)
        assert len(active_ids(conn)) <= 3, "one slot per unit, three slots, no extra active units"
    finally:
        conn.close()


@SETTINGS
@given(text=SAFE_TEXT)
def test_archive_restore_is_an_identity(tmp_path_factory, text: str) -> None:
    assume(_safe(text))
    directory = tmp_path_factory.mktemp("archive")
    conn, ledger = open_ledger(directory)
    try:
        with ledger.transaction():
            unit_id = ledger.add("memory", text)["id"]
        before = ledger.expand(unit_id)
        with ledger.transaction():
            ledger.archive(unit_id)
        assert ledger.get_unit(unit_id).state == "archived"
        assert conn.execute(
            "SELECT COUNT(*) FROM units WHERE id=? AND state='active'", (unit_id,)
        ).fetchone()[0] == 0
        with ledger.transaction():
            ledger.restore(unit_id)
        after = ledger.expand(unit_id)
        assert after["unit"]["state"] == "active"
        assert after["content"] == before["content"]
        assert after["current_revision"] == before["current_revision"]
        assert [item["digest"] for item in after["revisions"]] == [
            item["digest"] for item in before["revisions"]
        ]
        kinds = [event["kind"] for event in after["events"]]
        assert "archive" in kinds and "restore" in kinds
    finally:
        conn.close()


@SETTINGS
@given(body=SAFE_TEXT, count=st.integers(1, 12), max_tokens=st.integers(5, 160))
def test_bundle_never_exceeds_its_budget(tmp_path_factory, body: str, count: int, max_tokens: int) -> None:
    assume(_safe(body))
    directory = tmp_path_factory.mktemp("bundle")
    conn, ledger = open_ledger(directory)
    try:
        with ledger.transaction():
            for index in range(count):
                ledger.add("memory", f"{index}: {body}", dedupe=False)
        bundle = build_bundle(
            ledger,
            BundleOptions(
                cwd="/tmp/not-a-repo",
                project=None,
                branch=None,
                alias_map=None,
                max_tokens=max_tokens,
            ),
        )
        budget = bundle["budget"]
        ceiling = min(max_tokens, HARD_MAX_TOKENS)
        assert budget["used_tokens"] <= ceiling, (budget, ceiling)
        assert budget["rendered_tokens"] <= budget["used_tokens"]
        considered = sum(section["count"] for section in bundle["sections"].values())
        assert len(bundle["entries"]) + bundle["omitted"]["count"] == considered
        for entry in bundle["entries"]:
            assert ledger.get_unit(entry["unit_id"]).state == "active"
    finally:
        conn.close()


@SETTINGS
@given(count=st.integers(1, 5))
def test_import_is_idempotent(tmp_path_factory, count: int) -> None:
    directory = tmp_path_factory.mktemp("import")
    corpus = directory / "corpus"
    corpus.mkdir()
    entries = [f"[2026-01-{index + 1:02d}] 事实 {index}：导入幂等" for index in range(count)]
    (corpus / "MEMORY.md").write_text("\n§\n".join(entries) + "\n", encoding="utf-8")
    conn, ledger = open_ledger(directory)
    try:
        with ledger.transaction():
            first = import_evolve(ledger, corpus)
        units_after_first = conn.execute("SELECT COUNT(*) FROM units").fetchone()[0]
        assert first["totals"]["created"] >= 1
        with ledger.transaction():
            second = import_evolve(ledger, corpus)
        assert second["totals"]["created"] == 0, second["totals"]
        assert second["totals"]["updated"] == 0, second["totals"]
        assert conn.execute("SELECT COUNT(*) FROM units").fetchone()[0] == units_after_first
        assert all(
            row["state"] == "active"
            for row in conn.execute("SELECT state FROM units")
        )
    finally:
        conn.close()


@SETTINGS
@given(bodies=st.lists(SAFE_TEXT, min_size=2, max_size=4))
def test_merge_then_split_restores_every_member(tmp_path_factory, bodies: list[str]) -> None:
    cleaned = [f"{index}: {text.strip()}" for index, text in enumerate(bodies) if _safe(text)]
    assume(len(cleaned) >= 2)
    directory = tmp_path_factory.mktemp("merge")
    conn, ledger = open_ledger(directory)
    try:
        ids = []
        with ledger.transaction():
            for text in cleaned:
                ids.append(ledger.add("memory", text, dedupe=False)["id"])
        before = {
            unit_id: (
                ledger.get_unit(unit_id).content,
                ledger.get_unit(unit_id).revision,
                ledger.get_unit(unit_id).digest,
            )
            for unit_id in ids
        }
        with ledger.transaction():
            merged = ledger.merge(ids, "合并后的事实", evidence="property: merge/split round trip")
        for unit_id in ids:
            member = ledger.get_unit(unit_id)
            assert member.state == "deprecated" and member.superseded_by == merged["id"]
        with ledger.transaction():
            result = ledger.split(merged["id"], reason="property: undo")
        assert set(result["restored"]) == set(ids)
        for unit_id in ids:
            member = ledger.get_unit(unit_id)
            assert member.state == "active"
            assert member.superseded_by is None
            assert (member.content, member.revision, member.digest) == before[unit_id]
        assert ledger.get_unit(merged["id"]).state == "archived"
        assert_invariants(ledger)
    finally:
        conn.close()


@SETTINGS
@given(pairs=st.integers(1, 3), body=SAFE_TEXT)
def test_cleanup_apply_revert_round_trip(tmp_path_factory, pairs: int, body: str) -> None:
    assume(_safe(body))
    directory = tmp_path_factory.mktemp("cleanup")
    conn, ledger = open_ledger(directory)
    cleanup_ledger = directory / "cleanup.jsonl"
    try:
        with ledger.transaction():
            for index in range(pairs):
                content = f"{index}: {body} duplicate"
                ledger.add("memory", content, dedupe=False)
                ledger.add("memory", content, dedupe=False)
        plan = build_plan(ledger)
        assert plan["counts"]["actions"] == pairs, plan["counts"]
        assert build_plan(ledger)["plan_id"] == plan["plan_id"], "the plan must be content-addressed"
        victims = {action["unit_id"] for action in plan["actions"]}
        with ledger.transaction():
            applied = apply_plan(ledger, plan, ledger_path=str(cleanup_ledger))
        assert applied["counts"]["applied"] == pairs
        assert all(ledger.get_unit(unit_id).state == "archived" for unit_id in victims)
        with ledger.transaction():
            reverted = revert_plan(ledger, plan["plan_id"], ledger_path=str(cleanup_ledger))
        assert reverted["counts"]["restored"] == pairs
        assert all(ledger.get_unit(unit_id).state == "active" for unit_id in victims)
        assert_invariants(ledger)
    finally:
        conn.close()


@st.composite
def _count_and_keep(draw):
    count = draw(st.integers(3, 10))
    keep = draw(st.integers(1, count))
    return count, keep


@SETTINGS
@given(pair=_count_and_keep())
def test_snapshot_keeps_the_newest_entries(tmp_path_factory, pair: tuple[int, int]) -> None:
    """The 2026-12-01 crop bug: a cap must drop the oldest, never the newest."""
    count, keep = pair
    directory = tmp_path_factory.mktemp("snapshot")
    conn, ledger = open_ledger(directory)
    try:
        with ledger.transaction():
            for index in range(count):
                ledger.add("memory", f"事实 {index}: 快照裁切", dedupe=False)
        payload = build_snapshot(
            ledger,
            SnapshotOptions(
                cwd="/tmp/not-a-repo",
                project=None,
                branch=None,
                alias_map=None,
                max_entries=keep,
                max_chars=200_000,
            ),
        )
        bucket = payload["tracks"]["memory"]
        assert bucket["count"] == count
        assert len(bucket["entries"]) <= keep
        assert bucket["count"] - bucket["truncated"] == len(bucket["entries"])
        natural = [row.id for row in ledger.list_units(track="memory", limit=None)]
        assert [entry["id"] for entry in bucket["entries"]] == natural[-keep:]
    finally:
        conn.close()
