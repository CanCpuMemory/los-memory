"""B5 lifecycle on the ledger: merge / split / erase, and their refusals.

The three actions exist because "delete or keep" is not a lifecycle: a merge must
be undoable from its own manifest, and an erase must be the *only* irreversible
action, with a receipt that names what it cannot reach. Each test therefore has a
counterpart that must stay refused — a half-restored merge and an erase that
silently orphans a successor are the failures this file is about.

Nothing here touches the operator's ledger: every test builds a temp database.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from memory_tool.ledger import cli, schema  # noqa: E402
from memory_tool.ledger.schema import LedgerRefusedError  # noqa: E402
from memory_tool.ledger.store import Ledger  # noqa: E402


def open_ledger(path: Path) -> tuple[sqlite3.Connection, Ledger]:
    conn = schema.connect(str(path), create=True)
    return conn, Ledger(conn)


def two_facts(ledger: Ledger) -> tuple[str, str]:
    with ledger.transaction():
        first = ledger.add("memory", "事实 A：端口 8080")["id"]
        second = ledger.add("memory", "事实 B：端口 9090")["id"]
    return first, second


def invoke(argv: list[str], db: Path) -> int:
    parser = argparse.ArgumentParser(prog="los-memory mem")
    actions = parser.add_subparsers(dest="mem_action", required=True)
    cli._register_actions(actions)  # noqa: SLF001 - exercising the real registration
    args = parser.parse_args(argv)
    args.db = str(db)
    return cli.run(args)


# ------------------------------------------------------------------------ merge


def test_merge_deprecates_members_and_records_a_split_manifest(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = two_facts(ledger)
        with ledger.transaction():
            merged = ledger.merge([first, second], "事实 A+B：端口是 8080 与 9090",
                                  evidence="两条是同一份配置")
        assert merged["merged_from"] == [first, second]
        for member_id in (first, second):
            row = ledger.get_unit(member_id)
            assert row.state == "deprecated"
            assert row.superseded_by == merged["id"]
        newest = ledger.get_unit(merged["id"])
        assert newest.state == "active" and newest.revision == 1

        event = conn.execute(
            "SELECT payload_json FROM events WHERE kind='merge_formed'"
        ).fetchone()
        manifest = json.loads(event["payload_json"])
        assert [m["id"] for m in manifest["members"]] == [first, second]
        assert manifest["evidence"] == "两条是同一份配置"
        # The manifest must carry enough to restore without re-reading text.
        for member in manifest["members"]:
            assert set(member) >= {"id", "revision", "state", "slot", "digest", "superseded_by"}
    finally:
        conn.close()


def test_merge_refuses_members_from_different_scopes(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            a = ledger.add("key", "项目一的 KEY", project="aaaaaaaaaaaa")["id"]
            b = ledger.add("key", "项目二的 KEY", project="bbbbbbbbbbbb")["id"]
        with pytest.raises(LedgerRefusedError) as refused:
            with ledger.transaction():
                ledger.merge([a, b], "不该合并", evidence="test")
        assert refused.value.detail_code == "merge_scope_mismatch"
        assert ledger.get_unit(a).state == "active", "refusal must not mutate"
    finally:
        conn.close()


def test_merge_refuses_a_non_active_member(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = two_facts(ledger)
        with ledger.transaction():
            ledger.archive(second, reason="test")
        with pytest.raises(LedgerRefusedError) as refused:
            with ledger.transaction():
                ledger.merge([first, second], "不该合并", evidence="test")
        assert refused.value.detail_code == "merge_target_not_active"
    finally:
        conn.close()


def test_merge_refuses_a_unit_named_in_an_open_conflict(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            holder = ledger.add("memory", "槽位一", slot="s1")["id"]
            escalated = ledger.add("memory", "槽位一（另一种说法）", slot="s1",
                                   on_conflict="escalate")
            other = ledger.add("memory", "无关事实")["id"]
        assert escalated["action"] == "escalate"
        conflicts = ledger.list_conflicts()["open"]
        assert conflicts and conflicts[0]["slot"] == "s1", conflicts
        with pytest.raises(LedgerRefusedError) as refused:
            with ledger.transaction():
                ledger.merge([holder, other], "不该合并", evidence="test")
        assert refused.value.detail_code == "merge_target_in_open_conflict"
    finally:
        conn.close()


def test_merge_refuses_sensitive_content(tmp_path: Path) -> None:
    """A merge must not become the back door around admission's deny patterns."""
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = two_facts(ledger)
        with pytest.raises(LedgerRefusedError) as refused:
            with ledger.transaction():
                ledger.merge([first, second], "配置：sk-abcdefghijklmnopqrstuvwx", evidence="test")
        assert refused.value.detail_code == "sensitive_content_refused"
        assert ledger.get_unit(first).state == "active"
        assert ledger.get_unit(second).state == "active"
    finally:
        conn.close()


# ------------------------------------------------------------------------ split


def test_split_restores_every_member_field_and_archives_the_merge(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = two_facts(ledger)
        before = {uid: ledger.get_unit(uid) for uid in (first, second)}
        with ledger.transaction():
            merged = ledger.merge([first, second], "合并文本", evidence="test")
        with ledger.transaction():
            result = ledger.split(merged["id"], reason="错合并了")
        assert result["restored"] == [first, second]
        for uid, old in before.items():
            now = ledger.get_unit(uid)
            assert now.state == "active"
            assert now.superseded_by is None
            assert now.content == old.content
            assert now.revision == old.revision
            assert now.scope_key == old.scope_key
            assert now.slot == old.slot
        assert ledger.get_unit(merged["id"]).state == "archived"
    finally:
        conn.close()


def test_split_refuses_when_a_member_changed_after_the_merge(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = two_facts(ledger)
        with ledger.transaction():
            merged = ledger.merge([first, second], "合并文本", evidence="test")
        with ledger.transaction():
            ledger.archive(first, reason="后来决定不要了")
        with pytest.raises(LedgerRefusedError) as refused:
            with ledger.transaction():
                ledger.split(merged["id"])
        assert refused.value.detail_code == "member_state_drift"
        assert ledger.get_unit(merged["id"]).state == "active", "refusal must not half-restore"
        assert ledger.get_unit(second).state == "deprecated"
    finally:
        conn.close()


def test_split_twice_is_refused(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = two_facts(ledger)
        with ledger.transaction():
            merged = ledger.merge([first, second], "合并文本", evidence="test")
        with ledger.transaction():
            ledger.split(merged["id"])
        with pytest.raises(LedgerRefusedError) as refused:
            with ledger.transaction():
                ledger.split(merged["id"])
        assert refused.value.detail_code == "merged_unit_not_active"
    finally:
        conn.close()


# ------------------------------------------------------------------------ erase


def test_erase_removes_the_unit_and_returns_a_receipt(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            uid = ledger.add("memory", "会被物理擦除的唯一事实")["id"]
        assert ledger.search("物理擦除")["results"], "precondition: searchable before erasing"
        with ledger.transaction():
            receipt = ledger.erase(uid, reason="operator request")
        assert receipt["id"] == uid
        assert receipt["removed"]["revisions"] == 1
        assert receipt["remaining"] == {"revisions": 0, "fts_rows": 0, "bigram_rows": 0}
        assert ledger.get_unit(uid) is None
        assert ledger.search("物理擦除")["results"] == []
        assert "encrypted off-host backups" in " ".join(receipt["residual_copies"])
        # expand on a gone unit is a real negative, never an empty success
        with pytest.raises(LedgerRefusedError):
            ledger.expand(uid)
    finally:
        conn.close()


def test_erase_leaves_no_event_payload_quoting_the_text(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            uid = ledger.add("memory", "不会被审计事件留下的短语")["id"]
        with ledger.transaction():
            receipt = ledger.erase(uid, reason="request")
        rows = conn.execute(
            "SELECT kind, payload_json FROM events WHERE unit_id=?", (uid,)
        ).fetchall()
        assert rows, "the erase event itself must remain as the audit marker"
        for row in rows:
            assert "不会被审计事件留下的短语" not in row["payload_json"]
        assert any(row["kind"] == "erase" for row in rows)
        # A plain `add` event carries only metadata, so there is nothing to blank.
        # The content-bearing case is `conflict_escalated`, covered below.
        assert receipt["redacted_events"] == 0
    finally:
        conn.close()


def test_erase_blanks_a_conflict_proposal_so_it_cannot_be_replayed(tmp_path: Path) -> None:
    """Erasing the unit a conflict produced must not leave the proposal readable.

    Before 2026-11-29 the escalation event (unit_id NULL) kept its `content`, and
    whole-payload redaction dropped the `conflict_id` from the resolved event, so
    `mem resolve` could re-create the text. This pins both halves: the text is
    blanked and the resolution still counts as resolved.
    """
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            ledger.add("memory", "槽位一", slot="s1")
            escalated = ledger.add("memory", "槽位一（会被擦掉的提案）", slot="s1",
                                   on_conflict="escalate")
        conflict_id = escalated["conflict_id"]
        with ledger.transaction():
            resolved = ledger.resolve_conflict(conflict_id, "keep_both")
        written = resolved["written"]
        with ledger.transaction():
            receipt = ledger.erase(written, reason="request")
        assert receipt["redacted_events"] >= 1
        escalation = conn.execute(
            "SELECT payload_json FROM events WHERE id=?",
            (int(conflict_id.split("-", 1)[1]),),
        ).fetchone()
        assert "[erased]" in escalation["payload_json"]
        assert "会被擦掉的提案" not in escalation["payload_json"]
        # The resolution event keeps its conflict_id, so the conflict stays closed
        # and a second resolve is a no-op instead of a re-creation.
        open_conflicts = {item["conflict_id"] for item in ledger.list_conflicts()["open"]}
        assert conflict_id not in open_conflicts
        with ledger.transaction():
            again = ledger.resolve_conflict(conflict_id, "keep_both")
        assert again["changed"] is False
        assert ledger.get_unit(written) is None
    finally:
        conn.close()


def test_erase_refuses_a_unit_with_a_successor(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            old = ledger.add("memory", "旧结论")["id"]
        with ledger.transaction():
            new = ledger.supersede(old, "新结论")["id"]
        # The successor is the target of another row's ``superseded_by``: deleting it
        # would leave that pointer dangling (and the FK would refuse anyway).
        with pytest.raises(LedgerRefusedError) as refused:
            with ledger.transaction():
                ledger.erase(new, reason="request")
        assert refused.value.detail_code == "erase_has_successor"
        assert ledger.get_unit(new) is not None
    finally:
        conn.close()


# -------------------------------------------------------------------------- CLI


def test_cli_erase_without_yes_exits_2_and_writes_nothing(tmp_path: Path, capsys) -> None:
    db = tmp_path / "s.sqlite3"
    conn, ledger = open_ledger(db)
    try:
        with ledger.transaction():
            uid = ledger.add("memory", "需要显式授权")["id"]
    finally:
        conn.close()
    assert invoke(["erase", "--id", uid, "--reason", "test"], db) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "erase_requires_confirmation"
    conn, ledger = open_ledger(db)
    try:
        assert ledger.get_unit(uid) is not None
    finally:
        conn.close()


def test_cli_merge_dry_run_writes_nothing(tmp_path: Path, capsys) -> None:
    db = tmp_path / "s.sqlite3"
    conn, ledger = open_ledger(db)
    try:
        first, second = two_facts(ledger)
        before = conn.execute("SELECT COUNT(*) FROM units").fetchone()[0]
    finally:
        conn.close()
    assert invoke(["merge", first, second, "--content", "合并", "--evidence", "test", "--dry-run"], db) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    conn = schema.connect(str(db), create=False)
    try:
        assert conn.execute("SELECT COUNT(*) FROM units").fetchone()[0] == before
    finally:
        conn.close()


def test_cli_merge_requires_recorded_evidence(tmp_path: Path, capsys) -> None:
    """B5 §5 requires owner + human confirmation; an empty evidence field is not one."""
    db = tmp_path / "s.sqlite3"
    conn, ledger = open_ledger(db)
    try:
        first, second = two_facts(ledger)
    finally:
        conn.close()
    assert invoke(["merge", first, second, "--content", "合并"], db) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "merge_evidence_required"
    conn, ledger = open_ledger(db)
    try:
        assert ledger.get_unit(first).state == "active"
    finally:
        conn.close()


def test_merge_refuses_duplicate_content(tmp_path: Path) -> None:
    """The merged text must not create a second active unit with identical text."""
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            ledger.add("memory", "同一句话")
        first, second = two_facts(ledger)
        with pytest.raises(LedgerRefusedError) as refused:
            with ledger.transaction():
                ledger.merge([first, second], "同一句话", evidence="test")
        assert refused.value.detail_code == "merge_duplicate_content"
        assert ledger.get_unit(first).state == "active"
    finally:
        conn.close()


def test_merge_refuses_a_merged_unit_as_a_member(tmp_path: Path) -> None:
    """One level only: merging a merge would make split order-dependent."""
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = two_facts(ledger)
        with ledger.transaction():
            merged = ledger.merge([first, second], "合并文本", evidence="test")
        with ledger.transaction():
            third = ledger.add("memory", "第三条")["id"]
        with pytest.raises(LedgerRefusedError) as refused:
            with ledger.transaction():
                ledger.merge([merged["id"], third], "再合并", evidence="test")
        assert refused.value.detail_code == "merge_target_is_merged"
    finally:
        conn.close()


def test_split_refuses_when_a_member_gained_a_revision(tmp_path: Path) -> None:
    """A re-import can append a revision to a deprecated member; restoring it would
    silently activate text that the manifest never approved."""
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            first = ledger.add("memory", "原始 A", origin_key="evolve:hash:test:a")["id"]
            second = ledger.add("memory", "原始 B")["id"]
        with ledger.transaction():
            merged = ledger.merge([first, second], "合并文本", evidence="test")
        with ledger.transaction():
            ledger.add("memory", "后来改写的 A", origin_key="evolve:hash:test:a")
        with pytest.raises(LedgerRefusedError) as refused:
            with ledger.transaction():
                ledger.split(merged["id"])
        assert refused.value.detail_code == "member_revision_drift"
        assert ledger.get_unit(merged["id"]).state == "active"
    finally:
        conn.close()


def test_split_refuses_when_a_member_slot_was_taken(tmp_path: Path) -> None:
    """The merge freed the slot; if someone used it, restoring both would be two
    active units in one slot."""
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            first = ledger.add("memory", "槽位一的事实", slot="s1")["id"]
            second = ledger.add("memory", "槽位二的事实", slot="s2")["id"]
        with ledger.transaction():
            merged = ledger.merge([first, second], "合并文本", evidence="test")
        with ledger.transaction():
            ledger.add("memory", "后来占用 s1 的新事实", slot="s1")
        with pytest.raises(LedgerRefusedError) as refused:
            with ledger.transaction():
                ledger.split(merged["id"])
        assert refused.value.detail_code == "slot_occupied_after_merge"
        assert ledger.get_unit(first).state == "deprecated"
    finally:
        conn.close()


def test_erase_accepts_a_padded_id_and_still_removes_the_row(tmp_path: Path) -> None:
    """The lookup strips whitespace; every later query must use the stored id."""
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            uid = ledger.add("memory", "带空格 id 的单元")["id"]
        with ledger.transaction():
            receipt = ledger.erase(f"  {uid}  ", reason="request")
        assert receipt["id"] == uid
        assert receipt["remaining"] == {"revisions": 0, "fts_rows": 0, "bigram_rows": 0}
        assert ledger.get_unit(uid) is None
    finally:
        conn.close()
