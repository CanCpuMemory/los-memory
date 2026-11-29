"""B5 cleanup planner: plan id, reversible apply, ledger row, revert.

The failures that matter here are the silent ones: a plan replayed against a changed
ledger, an apply that writes half its actions, a revert that "succeeds" without
restoring, and an append-only ledger that does not say what actually happened.
Each property has a negative control, and every plan runs on a temp database.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from memory_tool.ledger import cli, schema  # noqa: E402
from memory_tool.ledger.cleanup import (  # noqa: E402
    apply_plan,
    build_plan,
    jaccard,
    plan_id_for,
    revert_plan,
)
from memory_tool.ledger.store import Ledger  # noqa: E402

PROJECT = "abc123def456"
OTHER = "fffeee111222"


def open_ledger(path: Path) -> tuple[object, Ledger]:
    conn = schema.connect(str(path), create=True)
    return conn, Ledger(conn)


def duplicates(ledger: Ledger, content: str = "重复的同一句话") -> tuple[str, str]:
    with ledger.transaction():
        first = ledger.add("memory", content, dedupe=False)["id"]
        second = ledger.add("memory", content, dedupe=False)["id"]
    return first, second


def invoke(argv: list[str], db: Path) -> int:
    parser = argparse.ArgumentParser(prog="los-memory mem")
    actions = parser.add_subparsers(dest="mem_action", required=True)
    cli._register_actions(actions)  # noqa: SLF001 - exercising the real registration
    args = parser.parse_args(argv)
    args.db = str(db)
    return cli.run(args)


def test_plan_finds_one_exact_duplicate_action(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = duplicates(ledger)
        plan = build_plan(ledger)
        assert plan["counts"]["actions"] == 1
        action = plan["actions"][0]
        assert action["code"] == "exact_duplicate"
        assert action["kind"] == "archive"
        assert action["unit_id"] in (first, second)
        assert action["keep"] in (first, second) and action["keep"] != action["unit_id"]
        expected = action["expected"]
        row = ledger.get_unit(action["unit_id"])
        assert expected == {"revision": row.revision, "digest": row.digest, "state": "active"}
    finally:
        conn.close()


def test_plan_id_is_content_addressed_and_changes_with_actions(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        duplicates(ledger)
        first = build_plan(ledger)
        second = build_plan(ledger)
        assert first["plan_id"] == second["plan_id"]
        with ledger.transaction():
            ledger.add("memory", "无关的一条")
        # An unrelated unit does not change the action list, so the plan stays valid.
        assert build_plan(ledger)["plan_id"] == first["plan_id"]
        with ledger.transaction():
            ledger.add("memory", "重复的同一句话", dedupe=False)
        assert build_plan(ledger)["plan_id"] != first["plan_id"]
    finally:
        conn.close()


def test_apply_archives_and_writes_the_ledger(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = duplicates(ledger)
        plan = build_plan(ledger)
        ledger_path = tmp_path / "cleanup.jsonl"
        result = apply_plan(ledger, plan, ledger_path=str(ledger_path))
        assert result["counts"]["applied"] == 1
        states = {ledger.get_unit(first).state, ledger.get_unit(second).state}
        assert states == {"active", "archived"}
        rows = [json.loads(line) for line in ledger_path.read_text().splitlines()]
        assert rows[-1]["action"] == "apply"
        assert rows[-1]["plan_id"] == plan["plan_id"]
        assert rows[-1]["applied"][0]["unit_id"] == plan["actions"][0]["unit_id"]
        assert rows[-1]["applied"][0]["actual"]["state"] == "archived"
    finally:
        conn.close()


def test_a_stale_plan_is_refused_before_any_write(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = duplicates(ledger)
        plan = build_plan(ledger)
        victim = plan["actions"][0]["unit_id"]
        with ledger.transaction():
            ledger.replace(victim, "发生了变化")
        with pytest.raises(ValueError) as raised:
            apply_plan(ledger, plan, ledger_path=str(tmp_path / "l.jsonl"))
        assert "plan_stale" in str(raised.value)
        assert ledger.get_unit(victim).state == "active", "refusal must not archive anything"
        assert not (tmp_path / "l.jsonl").exists()
    finally:
        conn.close()


def test_revert_restores_the_archived_unit(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = duplicates(ledger)
        plan = build_plan(ledger)
        victim = plan["actions"][0]["unit_id"]
        ledger_path = tmp_path / "cleanup.jsonl"
        apply_plan(ledger, plan, ledger_path=str(ledger_path))
        assert ledger.get_unit(victim).state == "archived"
        result = revert_plan(ledger, plan["plan_id"], ledger_path=str(ledger_path))
        assert result["counts"]["restored"] == 1
        assert ledger.get_unit(victim).state == "active"
        rows = [json.loads(line) for line in ledger_path.read_text().splitlines()]
        assert rows[-1]["action"] == "revert"
        assert rows[-1]["plan_id"] == plan["plan_id"]
    finally:
        conn.close()


def test_revert_refuses_after_the_unit_changed(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        _first, _second = duplicates(ledger)
        plan = build_plan(ledger)
        victim = plan["actions"][0]["unit_id"]
        ledger_path = tmp_path / "cleanup.jsonl"
        apply_plan(ledger, plan, ledger_path=str(ledger_path))
        with ledger.transaction():
            ledger.restore(victim, reason="manual")
        with pytest.raises(ValueError) as raised:
            revert_plan(ledger, plan["plan_id"], ledger_path=str(ledger_path))
        assert "revert_conflict" in str(raised.value)
    finally:
        conn.close()


def test_near_duplicates_are_review_only(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        base = ("这是一段用于检测近似重复的正文，" * 3
                + "包含足够多的连续字符来生成五元组，尾部再补一点内容。")
        variant = base.replace("尾", "末")
        assert jaccard(
            {base[i:i + 5] for i in range(len(base) - 4)},
            {variant[i:i + 5] for i in range(len(variant) - 4)},
        ) >= 0.75
        with ledger.transaction():
            ledger.add("memory", base)
            ledger.add("memory", variant)
        plan = build_plan(ledger, near_dup_threshold=0.75)
        assert plan["counts"]["actions"] == 0
        assert plan["counts"]["review"] == 1
        assert plan["review"][0]["code"] == "near_duplicate"
        assert "review_only" in plan["review"][0]["handling"]
    finally:
        conn.close()


def test_project_scope_keeps_other_projects_out(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            ledger.add("key", "项目一的重复 KEY", project=PROJECT, dedupe=False)
            ledger.add("key", "项目一的重复 KEY", project=PROJECT, dedupe=False)
            ledger.add("key", "项目二的重复 KEY", project=OTHER, dedupe=False)
            ledger.add("key", "项目二的重复 KEY", project=OTHER, dedupe=False)
        plan = build_plan(ledger, project=PROJECT)
        ids = {action["unit_id"] for action in plan["actions"]}
        assert len(ids) == 1
        for unit_id in ids:
            assert ledger.get_unit(unit_id).project == PROJECT
    finally:
        conn.close()


def test_cli_apply_without_yes_exits_2_and_writes_nothing(tmp_path: Path, capsys) -> None:
    db = tmp_path / "s.sqlite3"
    conn, ledger = open_ledger(db)
    try:
        first, second = duplicates(ledger)
        plan = build_plan(ledger)
    finally:
        conn.close()
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    assert invoke(["cleanup", "apply", "--plan", str(plan_file),
                   "--ledger", str(tmp_path / "l.jsonl")], db) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "cleanup_requires_confirmation"
    conn, ledger = open_ledger(db)
    try:
        assert ledger.get_unit(first).state == "active"
        assert ledger.get_unit(second).state == "active"
    finally:
        conn.close()


def test_cli_plan_apply_revert_round_trip(tmp_path: Path, capsys) -> None:
    db = tmp_path / "s.sqlite3"
    conn, ledger = open_ledger(db)
    try:
        first, second = duplicates(ledger)
    finally:
        conn.close()
    assert invoke(["cleanup", "plan"], db) == 0
    envelope = json.loads(capsys.readouterr().out)
    plan_id = envelope["data"]["plan_id"]
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(envelope), encoding="utf-8")
    ledger_path = str(tmp_path / "cleanup.jsonl")
    assert invoke(["cleanup", "apply", "--plan", str(plan_file), "--yes",
                   "--ledger", ledger_path], db) == 0
    assert invoke(["cleanup", "revert", "--plan-id", plan_id, "--yes",
                   "--ledger", ledger_path], db) == 0
    conn, ledger = open_ledger(db)
    try:
        assert ledger.get_unit(first).state == "active"
        assert ledger.get_unit(second).state == "active"
    finally:
        conn.close()


def test_restore_refuses_a_non_archived_unit(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            unit = ledger.add("memory", "活跃的一条")["id"]
        with pytest.raises(schema.LedgerRefusedError) as raised:
            with ledger.transaction():
                ledger.restore(unit)
        assert raised.value.detail_code == "unit_not_archived"
    finally:
        conn.close()


def test_cli_apply_dry_run_writes_neither_ledger_nor_state(tmp_path: Path, capsys) -> None:
    db = tmp_path / "s.sqlite3"
    conn, ledger = open_ledger(db)
    try:
        first, second = duplicates(ledger)
        plan = build_plan(ledger)
    finally:
        conn.close()
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    ledger_path = tmp_path / "cleanup.jsonl"
    assert invoke(["cleanup", "apply", "--plan", str(plan_file), "--yes",
                   "--dry-run", "--ledger", str(ledger_path)], db) == 0
    capsys.readouterr()
    assert not ledger_path.exists(), "a dry run must not write the audit ledger"
    conn, ledger = open_ledger(db)
    try:
        assert ledger.get_unit(first).state == "active"
        assert ledger.get_unit(second).state == "active"
    finally:
        conn.close()
