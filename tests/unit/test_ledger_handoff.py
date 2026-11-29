"""B4 handoff: evidence resolution, low-confidence separation, invalidation.

A handoff is authored, so the tool's job is not to invent content but to refuse to
let an unverifiable claim look verified, and to make the artifact checkable later.
The negative controls are therefore the point: missing/retired evidence must land
in the low-confidence section, a changed evidence revision must make the handoff
stale, and a code revision that cannot be resolved must be named.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from memory_tool.ledger import cli, schema  # noqa: E402
from memory_tool.ledger.handoff import build_handoff, check_handoff  # noqa: E402
from memory_tool.ledger.store import Ledger  # noqa: E402


def open_ledger(path: Path) -> tuple[object, Ledger]:
    conn = schema.connect(str(path), create=True)
    return conn, Ledger(conn)


def seed(ledger: Ledger) -> tuple[str, str]:
    with ledger.transaction():
        first = ledger.add("memory", "证据一：端口 8080")["id"]
    with ledger.transaction():
        second = ledger.add("memory", "证据二：账本路径")["id"]
    return first, second


def payload(evidence: list[str] | None = None) -> dict:
    return {
        "goal": "把 A 做完",
        "completed": [
            {"claim": "端口已改", "evidence": evidence or []},
            {"claim": "无证据的结论", "evidence": []},
        ],
        "remaining": ["跑测试"],
        "failures": ["一次超时"],
        "constraints": ["不动生产"],
        "threads": ["deepseek-harness-session-x"],
    }


def invoke(argv: list[str], db: Path) -> int:
    parser = argparse.ArgumentParser(prog="los-memory mem")
    actions = parser.add_subparsers(dest="mem_action", required=True)
    cli._register_actions(actions)  # noqa: SLF001 - exercising the real registration
    args = parser.parse_args(argv)
    args.db = str(db)
    return cli.run(args)


def git_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.com",
                    "-c", "user.name=t", "commit", "-qm", "x"], check=True)
    rev = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.strip()
    return repo, rev


def test_verified_claim_records_the_revision_it_resolved(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, _second = seed(ledger)
        handoff = build_handoff(ledger, payload([first]))
        claim = handoff["completed"][0]
        assert claim["status"] == "verified"
        evidence = claim["evidence"][0]
        assert evidence["unit_id"] == first
        assert evidence["revision"] == 1
        assert evidence["revision_id"].startswith("rev_")
        assert len(evidence["digest"]) == 64
        assert "已完成（有来源，1）" in handoff["rendered"]
    finally:
        conn.close()


def test_a_claim_without_evidence_is_low_confidence_not_verified(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, _ = seed(ledger)
        handoff = build_handoff(ledger, payload([first]))
        assert handoff["completed"][1]["status"] == "unverified"
        assert handoff["completed"][1]["reason"] == "no_evidence"
        assert "待验证（不可作为高可信，1）" in handoff["rendered"]
    finally:
        conn.close()


def test_missing_evidence_keeps_its_name(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        seed(ledger)
        handoff = build_handoff(ledger, payload(["unit_does_not_exist"]))
        assert handoff["completed"][0]["status"] == "unverified"
        assert handoff["completed"][0]["reason"] == "missing_evidence"
        assert handoff["completed"][0]["evidence"][0]["state"] == "missing"
        assert "claim_unverified" in handoff["degraded"]
    finally:
        conn.close()


def test_archived_evidence_is_not_verified(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, _ = seed(ledger)
        with ledger.transaction():
            ledger.archive(first, reason="retired")
        handoff = build_handoff(ledger, payload([first]))
        assert handoff["completed"][0]["evidence"][0]["state"] == "retired"
        assert handoff["completed"][0]["status"] == "unverified"
    finally:
        conn.close()


def test_check_is_valid_when_nothing_changed(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, _ = seed(ledger)
        handoff = build_handoff(ledger, payload([first]))
        result = check_handoff(ledger, handoff)
        assert result["valid"] is True
        assert result["counts"] == {"ok": 1}
    finally:
        conn.close()


def test_check_detects_a_changed_evidence_revision(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, _ = seed(ledger)
        handoff = build_handoff(ledger, payload([first]))
        with ledger.transaction():
            ledger.replace(first, "证据一：端口 9090")
        result = check_handoff(ledger, handoff)
        assert result["valid"] is False
        assert result["counts"].get("changed") == 1
        assert "evidence_changed" in result["reasons"]
    finally:
        conn.close()


def test_check_detects_retired_and_missing_evidence(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = seed(ledger)
        handoff = build_handoff(ledger, payload([first, second]))
        with ledger.transaction():
            ledger.archive(first, reason="retired")
        with ledger.transaction():
            ledger.erase(second, reason="request")
        result = check_handoff(ledger, handoff)
        states = {item["unit_id"]: item["state"] for item in result["evidence"]}
        assert states[first] == "retired"
        assert states[second] == "missing"
        assert result["valid"] is False
    finally:
        conn.close()


def test_missing_goal_is_a_bad_request(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with pytest.raises(ValueError) as raised:
            build_handoff(ledger, {"completed": []})
        assert "handoff_goal_required" in str(raised.value)
    finally:
        conn.close()


def test_code_revision_is_verified_against_git(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        repo, rev = git_repo(tmp_path)
        raw = payload([])
        raw["code_revision"] = {"repo": str(repo), "revision": rev}
        handoff = build_handoff(ledger, raw)
        assert handoff["code_revision"]["status"] == "ok"
        assert handoff["code_revision"]["commit"].startswith(rev)
        assert "code_revision_missing" not in handoff["degraded"]

        raw["code_revision"]["revision"] = "0" * 40
        missing = build_handoff(ledger, raw)
        assert missing["code_revision"]["status"] == "missing"
        assert "code_revision_missing" in missing["degraded"]

        raw["code_revision"]["repo"] = str(tmp_path / "absent")
        unverified = build_handoff(ledger, raw)
        assert unverified["code_revision"]["status"] == "unverified"
        assert "code_revision_unverified" in unverified["degraded"]
    finally:
        conn.close()


def test_check_reports_a_removed_code_repo_as_unverified_not_stale(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        repo, rev = git_repo(tmp_path)
        raw = payload([])
        raw["code_revision"] = {"repo": str(repo), "revision": rev}
        handoff = build_handoff(ledger, raw)
        shutil.rmtree(repo)
        result = check_handoff(ledger, handoff)
        assert result["valid"] is True, result
        assert any(item.startswith("code_revision_") for item in result["degraded"])
    finally:
        conn.close()


def test_cli_build_and_check_round_trip(tmp_path: Path, capsys) -> None:
    db = tmp_path / "s.sqlite3"
    conn, ledger = open_ledger(db)
    try:
        first, _ = seed(ledger)
    finally:
        conn.close()
    src = tmp_path / "input.json"
    src.write_text(json.dumps(payload([first])), encoding="utf-8")
    assert invoke(["handoff", "--from-file", str(src), "--format", "text"], db) == 0
    rendered = capsys.readouterr().out
    assert "已完成（有来源，1）" in rendered
    saved = tmp_path / "handoff.json"
    saved.write_text(rendered, encoding="utf-8")
    # Text output is the rendered markdown, not JSON; the check path needs JSON.
    assert invoke(["handoff", "--check", str(saved)], db) == 2


def test_cli_json_envelope_can_be_checked_back(tmp_path: Path, capsys) -> None:
    db = tmp_path / "s.sqlite3"
    conn, ledger = open_ledger(db)
    try:
        first, _ = seed(ledger)
    finally:
        conn.close()
    src = tmp_path / "input.json"
    src.write_text(json.dumps(payload([first])), encoding="utf-8")
    assert invoke(["handoff", "--from-file", str(src)], db) == 0
    envelope = json.loads(capsys.readouterr().out)
    saved = tmp_path / "handoff.json"
    saved.write_text(json.dumps(envelope), encoding="utf-8")
    assert invoke(["handoff", "--check", str(saved)], db) == 0


def test_cli_requires_exactly_one_input(tmp_path: Path) -> None:
    db = tmp_path / "s.sqlite3"
    conn, _ = open_ledger(db)
    conn.close()
    assert invoke(["handoff"], db) == 2
    src = tmp_path / "input.json"
    src.write_text("{}", encoding="utf-8")
    assert invoke(["handoff", "--from-file", str(src), "--check", str(src)], db) == 2


def test_cli_rejects_broken_json(tmp_path: Path) -> None:
    db = tmp_path / "s.sqlite3"
    conn, _ = open_ledger(db)
    conn.close()
    src = tmp_path / "broken.json"
    src.write_text("{not json", encoding="utf-8")
    assert invoke(["handoff", "--from-file", str(src)], db) == 2


def test_a_bogus_revision_id_is_corrupt_not_valid(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, _ = seed(ledger)
        handoff = build_handoff(ledger, payload([first]))
        handoff["completed"][0]["evidence"][0]["revision_id"] = "rev_does_not_exist"
        result = check_handoff(ledger, handoff)
        assert result["valid"] is False
        assert result["counts"].get("corrupt") == 1
        assert "evidence_corrupt" in result["reasons"]
    finally:
        conn.close()


def test_editing_the_goal_makes_the_key_mismatch(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, _ = seed(ledger)
        handoff = build_handoff(ledger, payload([first]))
        handoff["goal"] = "换了一个目标"
        result = check_handoff(ledger, handoff)
        assert result["valid"] is False
        assert "generation_key" in result["reasons"]
    finally:
        conn.close()


def test_hand_edited_claim_status_is_drift(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, _ = seed(ledger)
        handoff = build_handoff(ledger, payload([first]))
        target = next(c for c in handoff["completed"] if c["status"] == "unverified")
        target["status"] = "verified"
        result = check_handoff(ledger, handoff)
        assert result["valid"] is False
        assert "claim_status_changed" in result["reasons"]
    finally:
        conn.close()


def test_a_revision_id_belonging_to_another_unit_is_corrupt(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, second = seed(ledger)
        handoff = build_handoff(ledger, payload([first]))
        borrowed = ledger.get_unit(second).revision_id
        handoff["completed"][0]["evidence"][0]["revision_id"] = borrowed
        result = check_handoff(ledger, handoff)
        assert result["valid"] is False
        assert result["counts"].get("corrupt") == 1
    finally:
        conn.close()


def test_code_reference_appearing_later_makes_the_handoff_stale(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        repo = tmp_path / "empty"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        raw = payload([])
        raw["code_revision"] = {"repo": str(repo), "revision": "main"}
        handoff = build_handoff(ledger, raw)
        assert handoff["code_revision"]["status"] == "missing"
        (repo / "a.txt").write_text("x", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.com",
                        "-c", "user.name=t", "commit", "-qm", "x"], check=True)
        result = check_handoff(ledger, handoff)
        assert result["valid"] is False
        assert "generation_key" in result["reasons"]
    finally:
        conn.close()


def test_a_build_envelope_can_be_rebuilt_with_from_file(tmp_path: Path, capsys) -> None:
    """Feeding a build envelope back must not turn evidence objects into ids."""
    db = tmp_path / "s.sqlite3"
    conn, ledger = open_ledger(db)
    try:
        first, _ = seed(ledger)
    finally:
        conn.close()
    src = tmp_path / "input.json"
    src.write_text(json.dumps(payload([first])), encoding="utf-8")
    assert invoke(["handoff", "--from-file", str(src)], db) == 0
    envelope = json.loads(capsys.readouterr().out)
    again = tmp_path / "again.json"
    again.write_text(json.dumps(envelope), encoding="utf-8")
    assert invoke(["handoff", "--from-file", str(again)], db) == 0
    rebuilt = json.loads(capsys.readouterr().out)["data"]
    assert rebuilt["completed"][0]["status"] == "verified"
    assert rebuilt["completed"][0]["evidence"][0]["unit_id"] == first


def test_current_key_after_a_change_equals_a_fresh_build(tmp_path: Path) -> None:
    """`--check`'s current key must describe today's ledger, not the saved copy."""
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        first, _ = seed(ledger)
        authored = payload([first])
        handoff = build_handoff(ledger, authored)
        with ledger.transaction():
            ledger.replace(first, "证据一：端口 9090")
        result = check_handoff(ledger, handoff)
        fresh = build_handoff(ledger, authored)
        assert result["current_generation_key"] == fresh["invalidation"]["generation_key"]
    finally:
        conn.close()
