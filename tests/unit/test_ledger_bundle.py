"""B4 working-context bundle: budget, scope, provenance, invalidation.

The failure modes this file is about are the quiet ones: a budget charged for the
wrong thing (the body instead of the emitted summary), a bundle that silently
crosses projects, a source that cannot be resolved back to a revision, and a
"valid" check that never goes stale. Every property therefore has a negative
control, and the bundle is always built from a temporary ledger.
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
from memory_tool.ledger.bundle import BundleOptions, build_bundle, check_bundle  # noqa: E402
from memory_tool.ledger.store import Ledger  # noqa: E402

PROJECT = "abc123def456"
OTHER = "fffeee111222"


def open_ledger(path: Path) -> tuple[object, Ledger]:
    conn = schema.connect(str(path), create=True)
    return conn, Ledger(conn)


def seed(ledger: Ledger) -> dict[str, str]:
    with ledger.transaction():
        user = ledger.add("user", "用户偏好：中文回答，先给结论")["id"]
    with ledger.transaction():
        key = ledger.add("key", "[summary:部署端口 8080] 网关端口是 8080",
                         project=PROJECT)["id"]
    with ledger.transaction():
        memory = ledger.add("memory", "全局事实：账本在 ~/.local/share/los-memory")["id"]
    with ledger.transaction():
        project_log = ledger.add("project", "项目日志：今天修了 bundle", project=PROJECT)["id"]
    return {"user": user, "key": key, "memory": memory, "project": project_log}


def options(**overrides) -> BundleOptions:
    base = {"cwd": "/tmp/not-a-repo", "project": PROJECT, "alias_map": None,
            "max_tokens": 400}
    base.update(overrides)
    return BundleOptions(**base)


def invoke(argv: list[str], db: Path) -> int:
    parser = argparse.ArgumentParser(prog="los-memory mem")
    actions = parser.add_subparsers(dest="mem_action", required=True)
    cli._register_actions(actions)  # noqa: SLF001 - exercising the real registration
    args = parser.parse_args(argv)
    args.db = str(db)
    return cli.run(args)


def test_budget_is_never_exceeded_and_accounts_for_every_unit(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        for index in range(12):
            with ledger.transaction():
                ledger.add("memory", f"条目 {index}：" + "说明" * 12)
        bundle = build_bundle(ledger, options(max_tokens=60))
        assert bundle["budget"]["used_tokens"] <= 60
        considered = sum(section["count"] for section in bundle["sections"].values())
        assert len(bundle["entries"]) + bundle["omitted"]["count"] == considered
        assert bundle["omitted"]["count"] > 0, "a 60-token budget must drop something"
    finally:
        conn.close()


def test_budget_charges_the_emitted_summary_not_the_body(tmp_path: Path) -> None:
    """340 short summaries once "exceeded" a 1 MB body budget — the old bug."""
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            uid = ledger.add("memory", "[summary:短摘要] " + "正文" * 4000)["id"]
        bundle = build_bundle(ledger, options(max_tokens=30))
        assert [entry["unit_id"] for entry in bundle["entries"]] == [uid]
        assert bundle["budget"]["used_tokens"] <= 30
    finally:
        conn.close()


def test_scope_keeps_projects_apart_but_keeps_global_tracks(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        ids = seed(ledger)
        with ledger.transaction():
            ledger.add("key", "另一个项目的 KEY", project=OTHER)
        bundle = build_bundle(ledger, options())
        emitted = {entry["unit_id"] for entry in bundle["entries"]}
        assert ids["user"] in emitted and ids["memory"] in emitted
        assert ids["key"] in emitted
        assert bundle["sections"]["project_facts"]["count"] == 1, \
            "the other project's KEY unit must not even be considered"
        assert all("另一个项目" not in entry["summary"] for entry in bundle["entries"])
    finally:
        conn.close()


def test_branch_scope_filters_key_facts(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            main = ledger.add("key", "main 专属事实", project=PROJECT, branch="main")["id"]
            dev = ledger.add("key", "dev 专属事实", project=PROJECT, branch="dev")["id"]
            shared = ledger.add("key", "所有分支可见", project=PROJECT)["id"]
        on_main = {entry["unit_id"] for entry in
                   build_bundle(ledger, options(branch="main"))["entries"]}
        on_dev = {entry["unit_id"] for entry in
                  build_bundle(ledger, options(branch="dev"))["entries"]}
        assert main in on_main and main not in on_dev
        assert dev in on_dev and dev not in on_main
        assert shared in on_main and shared in on_dev
    finally:
        conn.close()


def test_every_entry_resolves_to_a_real_revision(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        seed(ledger)
        bundle = build_bundle(ledger, options())
        for entry in bundle["entries"]:
            row = conn.execute(
                "SELECT revision, digest FROM revisions WHERE revision_id=?",
                (entry["revision_id"],),
            ).fetchone()
            assert row is not None, entry
            assert row["revision"] == entry["revision"]
            assert row["digest"] == entry["digest"]
            assert entry["expand"] == f"mem expand --id {entry['unit_id']}"
    finally:
        conn.close()


def test_bundle_is_deterministic(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        seed(ledger)
        first = build_bundle(ledger, options())
        second = build_bundle(ledger, options())
        assert first["invalidation"]["generation_key"] == second["invalidation"]["generation_key"]
        assert [entry["unit_id"] for entry in first["entries"]] == \
            [entry["unit_id"] for entry in second["entries"]]
    finally:
        conn.close()


def test_check_is_valid_when_nothing_changed(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        seed(ledger)
        bundle = build_bundle(ledger, options())
        result = check_bundle(ledger, bundle)
        assert result["valid"] is True
        assert result["stale"] is False
        assert result["counts"].get("ok") == len(bundle["entries"])
    finally:
        conn.close()


def test_check_detects_a_revision_change(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        ids = seed(ledger)
        bundle = build_bundle(ledger, options())
        with ledger.transaction():
            ledger.replace(ids["key"], "[summary:部署端口 9090] 网关端口是 9090")
        result = check_bundle(ledger, bundle)
        assert result["valid"] is False
        assert result["counts"].get("changed") == 1
        assert "source_revision" in result["reasons"]
    finally:
        conn.close()


def test_check_detects_archive_and_erase(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        ids = seed(ledger)
        bundle = build_bundle(ledger, options(max_tokens=1000))
        with ledger.transaction():
            ledger.archive(ids["memory"], reason="test")
        with ledger.transaction():
            ledger.erase(ids["project"], reason="test")
        result = check_bundle(ledger, bundle)
        states = {item["unit_id"]: item["state"] for item in result["sources"]}
        assert states[ids["memory"]] == "retired"
        assert states[ids["project"]] == "missing"
        assert "withdrawal_or_archive" in result["reasons"]
        assert "source_missing" in result["reasons"]
    finally:
        conn.close()


def test_a_new_unit_makes_the_old_bundle_stale(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        seed(ledger)
        bundle = build_bundle(ledger, options(max_tokens=1000))
        with ledger.transaction():
            ledger.add("memory", "新到的全局事实")
        result = check_bundle(ledger, bundle)
        assert result["valid"] is False
        assert "canonical_change_cursor" in result["reasons"] or \
            "source_set" in result["reasons"]
    finally:
        conn.close()


def test_open_conflicts_are_ids_not_proposed_text(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            ledger.add("memory", "槽位一的事实", slot="s1")
            ledger.add("memory", "槽位一（未裁决的提案）", slot="s1", on_conflict="escalate")
        bundle = build_bundle(ledger, options())
        assert bundle["conflicts"]["open"] == 1
        assert bundle["conflicts"]["ids"]
        assert "未裁决的提案" not in json.dumps(bundle, ensure_ascii=False)
    finally:
        conn.close()


def test_principal_is_recorded_but_reported_as_not_enforced(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        seed(ledger)
        bundle = build_bundle(ledger, options(principal="agent:main"))
        assert bundle["principal"] == "agent:main"
        assert "principal_not_enforced" in bundle["degraded"]
    finally:
        conn.close()


def test_cli_bundle_on_a_missing_ledger_exits_2_and_creates_nothing(tmp_path: Path) -> None:
    db = tmp_path / "absent.sqlite3"
    assert invoke(["bundle", "--cwd", "/tmp/x", "--project", PROJECT], db) == 2
    assert not db.exists(), "a read command must never create the ledger it reads"


def test_cli_check_stale_exits_1(tmp_path: Path, capsys) -> None:
    db = tmp_path / "s.sqlite3"
    conn, ledger = open_ledger(db)
    try:
        ids = seed(ledger)
        bundle = build_bundle(ledger, options())
        saved = tmp_path / "bundle.json"
        saved.write_text(json.dumps(bundle), encoding="utf-8")
        with ledger.transaction():
            ledger.replace(ids["key"], "新文本")
    finally:
        conn.close()
    assert invoke(["bundle", "--check", str(saved)], db) == 1


def test_cli_output_can_be_checked_back(tmp_path: Path, capsys) -> None:
    """`mem bundle > f.json && mem bundle --check f.json` must be the same artifact."""
    db = tmp_path / "s.sqlite3"
    conn, ledger = open_ledger(db)
    try:
        seed(ledger)
    finally:
        conn.close()
    assert invoke(["bundle", "--cwd", "/tmp/x", "--project", PROJECT,
                   "--max-tokens", "500"], db) == 0
    envelope = json.loads(capsys.readouterr().out)
    saved = tmp_path / "bundle.json"
    saved.write_text(json.dumps(envelope), encoding="utf-8")
    assert invoke(["bundle", "--check", str(saved)], db) == 0


def test_blank_project_is_refused_not_treated_as_no_filter(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        seed(ledger)
        with pytest.raises(ValueError) as raised:
            build_bundle(ledger, options(project="   "))
        assert "project_required" in str(raised.value)
    finally:
        conn.close()


def test_recent_project_takes_the_newest_40_not_the_oldest(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        ids = []
        for index in range(45):
            with ledger.transaction():
                uid = ledger.add("project", f"项目日志 {index}", project=PROJECT)["id"]
                # Distinct timestamps: `created_at` is second-precision, so 45 adds
                # in one second would make "newest" depend on the random unit id.
                ledger.conn.execute(
                    "UPDATE units SET created_at=? WHERE id=?",
                    (f"2026-01-01T00:00:{index:02d}Z", uid),
                )
                ids.append(uid)
        bundle = build_bundle(ledger, options(max_tokens=100_000))
        emitted = {entry["unit_id"] for entry in bundle["entries"]}
        assert bundle["sections"]["recent_project"]["count"] == 40
        assert ids[-1] in emitted, "the newest log entry must be selected before the cap"
        assert ids[0] not in emitted, "the oldest entry must fall outside the 40-entry window"
    finally:
        conn.close()


def test_a_new_open_conflict_invalidates_a_saved_bundle(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        seed(ledger)
        bundle = build_bundle(ledger, options(max_tokens=1000))
        assert bundle["conflicts"]["open"] == 0
        with ledger.transaction():
            ledger.add("memory", "槽位一", slot="s1")
            ledger.add("memory", "同一槽位的另一说法", slot="s1", on_conflict="escalate")
        result = check_bundle(ledger, bundle)
        assert result["valid"] is False
        assert "generation_key" in result["reasons"]
    finally:
        conn.close()


def test_a_corrupt_entry_source_is_cannot_judge_not_valid(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        seed(ledger)
        bundle = build_bundle(ledger, options())
        assert bundle["entries"], "precondition: at least one entry"
        bundle["entries"][0]["revision_id"] = "rev_does_not_exist"
        with pytest.raises(ValueError) as raised:
            check_bundle(ledger, bundle)
        assert "bundle_source_corrupt" in str(raised.value)
    finally:
        conn.close()


def test_an_empty_ledger_bundle_is_valid(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        bundle = build_bundle(ledger, options())
        assert bundle["entries"] == []
        result = check_bundle(ledger, bundle)
        assert result["valid"] is True
        assert result["counts"] == {}
    finally:
        conn.close()


def test_rendered_block_is_within_the_budgeted_tokens(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        seed(ledger)
        bundle = build_bundle(ledger, options(max_tokens=80))
        assert bundle["budget"]["rendered_tokens"] <= bundle["budget"]["used_tokens"] <= 80
        assert bundle["rendered"].count("\n") + 1 == len(bundle["entries"]) if bundle["entries"] else True
    finally:
        conn.close()
