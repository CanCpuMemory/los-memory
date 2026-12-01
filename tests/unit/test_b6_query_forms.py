"""`b6_query_forms.py` is the gate's own number, and a missing tap is not green.

The script exists because B6's acceptance sentence ("at least 30 real queries per
form") had no producer: six weeks produced two comparison samples. These tests
pin the three-state exit and the gap arithmetic, so a green gate cannot come from
an empty or unreadable file.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "b6_query_forms.py"


def run(*argv: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, **(env or {})}
    return subprocess.run([sys.executable, str(SCRIPT), *argv],
                          capture_output=True, text=True, env=merged, timeout=60)


def write_tap(path: Path, counts: dict[str, int]) -> None:
    rows = []
    stamp = 1.0
    for form, count in counts.items():
        for index in range(count):
            stamp += 1
            rows.append(json.dumps({"ts": stamp, "source": "dsh", "form": form,
                                    "query": f"{form}-{index}", "hits": 0}))
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def test_short_gate_exits_one(tmp_path: Path) -> None:
    path = tmp_path / "tap.jsonl"
    write_tap(path, {"literal_anchor": 2, "short_cjk": 30, "conceptual": 30})

    result = run("--json", "--path", str(path))

    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["gap_total"] == 28
    assert report["by_form"]["short_cjk"]["satisfied"] is True
    assert report["by_form"]["literal_anchor"]["gap"] == 28


def test_satisfied_gate_exits_zero(tmp_path: Path) -> None:
    path = tmp_path / "tap.jsonl"
    write_tap(path, {"literal_anchor": 30, "short_cjk": 30, "conceptual": 30})

    result = run("--path", str(path))

    assert result.returncode == 0
    assert "B6 gate: satisfied" in result.stdout


def test_cli_only_events_do_not_satisfy_the_gate(tmp_path: Path) -> None:
    path = tmp_path / "tap.jsonl"
    path.write_text("\n".join(
        json.dumps({"ts": 1.0 + index, "source": "cli", "form": form, "query": f"{form}-{index}"})
        for form in ("literal_anchor", "short_cjk", "conceptual") for index in range(30)) + "\n",
        encoding="utf-8")

    result = run("--path", str(path))

    assert result.returncode == 1
    assert "short by 90 client queries" in result.stdout


def test_missing_tap_is_short_not_green(tmp_path: Path) -> None:
    result = run("--json", "--path", str(tmp_path / "absent.jsonl"))

    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["exists"] is False
    assert report["events"] == 0
    assert report["satisfied"] is False


def test_unreadable_path_is_unjudgeable(tmp_path: Path) -> None:
    """A directory is not an empty tap: folding it into "short" would hide it."""
    result = run("--json", "--path", str(tmp_path))

    assert result.returncode == 2
    assert "cannot judge" in result.stderr


def test_disabled_tap_is_unjudgeable(tmp_path: Path) -> None:
    result = run("--json", env={"LOS_MEMORY_QUERY_TAP": "off"})

    assert result.returncode == 2
    assert "switched off" in result.stderr


def test_threshold_is_the_argument(tmp_path: Path) -> None:
    path = tmp_path / "tap.jsonl"
    write_tap(path, {"literal_anchor": 5, "short_cjk": 5, "conceptual": 5})

    assert run("--path", str(path), "--threshold", "5").returncode == 0
    assert run("--path", str(path), "--threshold", "6").returncode == 1
