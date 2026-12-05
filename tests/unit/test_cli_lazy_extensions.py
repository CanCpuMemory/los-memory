"""Selective extension registration: the parser must import only what the argv needs.

Why this exists: `_build_parser()` used to import all four extension CLI modules on
every invocation (~49 ms of a 123 ms command). The fix is behavioural only if the
help/error text does not drift, so these tests pin both sides:

  * a core command registers no extension group (including a legacy alias);
  * help *after* a command registers only that command's group;
  * top-level help (and help *before* the command) still registers everything;
  * an unknown/disabled command falls back to the full parser (parity of the
    "invalid choice" choices list);
  * the fast path really does not import the heavy modules.

The tests use a temp `--db` (initialised in the fixture) so they never read or
create the operator's profile database.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memory_tool import cli

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]


def run(argv: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    merged = {**os.environ, "LOS_MEMORY_TIMING": "1", **(env or {})}
    return subprocess.run(
        [sys.executable, "-m", "memory_tool", *argv],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=merged,
    )


def timing(result: subprocess.CompletedProcess) -> dict:
    """The opt-in timing line is the observable for 'which groups did this pay for'."""
    lines = [line for line in result.stderr.splitlines() if line.startswith("{")]
    assert lines, f"no timing line in stderr: {result.stderr!r}"
    return json.loads(lines[-1])


@pytest.fixture()
def ledger_db(tmp_path: Path) -> str:
    path = str(tmp_path / "ledger.sqlite3")
    created = run(["mem", "init", "--db", path])
    assert created.returncode == 0, created.stderr
    return path


@pytest.fixture()
def legacy_db(tmp_path: Path) -> str:
    path = str(tmp_path / "legacy.sqlite3")
    created = run(["--db", path, "init"])
    assert created.returncode == 0, created.stderr
    return path


def test_mem_command_registers_no_extension_group(ledger_db: str) -> None:
    result = run(["--db", ledger_db, "mem", "list", "--limit", "1", "--format", "json"])
    assert result.returncode == 0, result.stderr
    assert timing(result)["extensions"] == []


def test_legacy_alias_uses_the_core_parser(legacy_db: str) -> None:
    result = run(["--db", legacy_db, "search", "网关", "--limit", "1"])
    assert result.returncode == 0, result.stderr
    assert timing(result)["extensions"] == []


def test_top_level_help_registers_everything() -> None:
    result = run(["--help"])
    assert result.returncode == 0, result.stderr
    assert timing(result)["extensions"] == "all"
    for name in ("incident", "recovery", "knowledge", "approval"):
        assert name in result.stdout, f"{name} missing from top-level help"


def test_help_after_a_command_registers_only_that_group() -> None:
    result = run(["knowledge", "--help"])
    assert result.returncode == 0, result.stderr
    assert timing(result)["extensions"] == ["knowledge"]
    assert "knowledge" in result.stdout


def test_help_before_the_command_is_top_level_help() -> None:
    result = run(["--help", "mem"])
    assert result.returncode == 0, result.stderr
    assert timing(result)["extensions"] == "all"


def test_mem_help_is_the_core_parser_only() -> None:
    result = run(["mem", "--help"])
    assert result.returncode == 0, result.stderr
    assert timing(result)["extensions"] == []
    assert "mem" in result.stdout


def test_attribution_is_a_subcommand_not_a_group() -> None:
    # `attribution` is registered under `incident`; it must not look like a
    # top-level choice, so the parser falls back to full for identical errors.
    result = run(["attribution", "--help"])
    assert result.returncode == 2, result.stderr
    assert timing(result)["extensions"] == "all"
    assert "invalid choice" in result.stderr


def test_disabled_extension_falls_back_to_the_full_parser() -> None:
    result = run(["knowledge", "list"], env={"MEMORY_DISABLE_EXTENSIONS": "knowledge"})
    assert result.returncode == 2, result.stderr
    assert timing(result)["extensions"] == "all"
    assert "invalid choice" in result.stderr


def test_fast_parser_really_does_not_import_the_heavy_modules() -> None:
    code = (
        "import sys, memory_tool.cli as cli;"
        "cli._build_parser(set());"
        "assert 'memory_tool.cli_knowledge' not in sys.modules;"
        "assert 'memory_tool.knowledge_base' not in sys.modules;"
        "assert 'memory_tool.recovery_executor' not in sys.modules"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_selecting_one_group_imports_exactly_that_module() -> None:
    code = (
        "import sys, memory_tool.cli as cli;"
        "cli._build_parser({'knowledge'});"
        "assert 'memory_tool.cli_knowledge' in sys.modules;"
        "assert 'memory_tool.cli_recovery' not in sys.modules"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_selective_parser_matches_the_full_parser_for_a_core_help(capsys) -> None:
    """The full parser is the control: selective registration may not change output."""
    for extensions in (set(), None):
        with pytest.raises(SystemExit):
            cli._build_parser(extensions).parse_args(["mem", "--help"])
        selective = capsys.readouterr().out
        if extensions is None:
            assert selective == full, "mem --help drifted between selective and full"
        else:
            full = selective


def test_selective_parser_matches_the_full_parser_for_an_extension_help(capsys) -> None:
    for extensions in ({"knowledge"}, None):
        with pytest.raises(SystemExit):
            cli._build_parser(extensions).parse_args(["knowledge", "--help"])
        selective = capsys.readouterr().out
        if extensions is None:
            assert selective == full, "knowledge --help drifted between selective and full"
        else:
            full = selective
