#!/usr/bin/env python3
"""Cold-start latency of the real CLI, with an optional pass/fail gate.

This is the observable behind the latency work: it measures the same
`python -m memory_tool ...` a caller runs, reports p50/p95, and can fail the
invocation when a command regresses past a threshold.

Usage:
  python scripts/bench_cli.py --runs 10
  python scripts/bench_cli.py --runs 10 --max-p50 mem-list=100 --max-p50 mem-search=100
  python scripts/bench_cli.py --json

Exit codes: 0 measured (all gates passed) / 1 a gate failed / 2 bad arguments.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

COMMANDS: dict[str, list[str]] = {
    "mem-list": ["mem", "list", "--limit", "1", "--format", "json"],
    "mem-search": ["mem", "search", "网关", "--limit", "5", "--format", "json"],
    "mem-snapshot": ["mem", "snapshot", "--json", "--summary-chars", "80"],
    "mem-help": ["mem", "--help"],
    "help": ["--help"],
}


def parse_gate(raw: str) -> tuple[str, float]:
    name, _, value = raw.partition("=")
    if not name or not value:
        raise argparse.ArgumentTypeError(f"expected NAME=MS, got {raw!r}")
    try:
        return name, float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number") from exc


def measure(argv: list[str], runs: int) -> dict[str, float]:
    samples: list[float] = []
    for _ in range(runs):
        started = time.perf_counter()
        result = subprocess.run(
            [sys.executable, "-m", "memory_tool", *argv],
            cwd=REPO_ROOT,
            capture_output=True,
        )
        samples.append((time.perf_counter() - started) * 1000)
        if result.returncode != 0:
            raise SystemExit(
                f"command failed (rc={result.returncode}): {' '.join(argv)}\n"
                f"{result.stderr.decode('utf-8', 'replace')[:800]}"
            )
    ordered = sorted(samples)
    return {
        "p50": statistics.median(ordered),
        "p95": ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))],
        "min": ordered[0],
        "max": ordered[-1],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=10, help="samples per command (default 10)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--max-p50",
        action="append",
        default=[],
        type=parse_gate,
        metavar="NAME=MS",
        help="fail when this command's p50 exceeds MS (repeatable)",
    )
    parser.add_argument("--only", action="append", default=[], choices=sorted(COMMANDS), help="limit to these commands")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be >= 1")
    gates = dict(args.max_p50)
    unknown = sorted(set(gates) - set(COMMANDS))
    if unknown:
        parser.error(f"unknown gate command(s): {', '.join(unknown)}")

    names = args.only or list(COMMANDS)
    results = {name: measure(COMMANDS[name], args.runs) for name in names}
    failures = [
        {"command": name, "p50": results[name]["p50"], "max": gates[name]}
        for name in names
        if name in gates and results[name]["p50"] > gates[name]
    ]

    if args.json:
        print(json.dumps({"runs": args.runs, "results": results, "gates": gates, "failures": failures}, indent=2))
    else:
        print(f"{'command':14s} {'p50':>8s} {'p95':>8s} {'min':>8s} {'max':>8s}")
        for name in names:
            row = results[name]
            mark = "  FAIL" if name in gates and row["p50"] > gates[name] else ""
            print(f"{name:14s} {row['p50']:7.1f}ms {row['p95']:7.1f}ms {row['min']:7.1f}ms {row['max']:7.1f}ms{mark}")
        for failure in failures:
            print(
                f"gate failed: {failure['command']} p50 {failure['p50']:.1f} ms > {failure['max']:.1f} ms",
                file=sys.stderr,
            )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
