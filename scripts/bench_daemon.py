#!/usr/bin/env python3
"""Measure the read-only daemon against the cold CLI on the same database.

Reports two different numbers on purpose:
  * server_ms — the daemon's own handling time (from the response), which is what
    a direct socket client that does not start Python would see;
  * cold CLI — a full `python -m memory_tool ...` run, i.e. what a Python CLI
    invocation still pays even with the daemon available.

Usage:
  python scripts/bench_daemon.py --db PATH [--runs 20] [--max-p50-ms 5]
  python scripts/bench_daemon.py --db PATH --json

Exit codes: 0 measured (gates passed) / 1 a gate failed / 2 cannot measure.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
ARGV = ["mem", "list", "--limit", "1", "--format", "json"]


def pct(samples: list[float], fraction: float) -> float:
    ordered = sorted(samples)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return ordered[index]


def cold_cli(db: Path, runs: int) -> list[float]:
    samples = []
    for _ in range(runs):
        started = time.perf_counter()
        result = subprocess.run(
            [sys.executable, "-m", "memory_tool", "--db", str(db), *ARGV],
            cwd=REPO_ROOT,
            capture_output=True,
        )
        samples.append((time.perf_counter() - started) * 1000)
        if result.returncode != 0:
            raise SystemExit(f"cold CLI failed: {result.stderr.decode('utf-8', 'replace')[:400]}")
    return samples


def daemon_run(db: Path, runs: int) -> tuple[list[float], list[float], dict]:
    state = Path(tempfile.mkdtemp(prefix="lmd-bench-", dir="/tmp"))
    process = subprocess.Popen(
        [
            sys.executable, "-m", "memory_tool.daemon", "serve",
            "--db", str(db), "--state-dir", str(state), "--idle", "60",
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        socket_path = state / "daemon.sock"
        from memory_tool import daemon

        deadline = time.time() + 8
        while time.time() < deadline:
            if process.poll() is not None:
                raise SystemExit(f"daemon exited: {process.stderr.read() if process.stderr else ''}")
            if socket_path.exists():
                try:
                    if daemon.status(socket_path).get("ok"):
                        break
                except daemon.DaemonUnavailable:
                    pass
            time.sleep(0.05)
        else:
            raise SystemExit("daemon did not become ready")
        daemon.call(ARGV, socket_path)  # warm; first request builds nothing now
        server_ms: list[float] = []
        wall_ms: list[float] = []
        for _ in range(runs):
            started = time.perf_counter()
            response = daemon.call(ARGV, socket_path)
            wall_ms.append((time.perf_counter() - started) * 1000)
            if response.get("rc") != 0:
                raise SystemExit(f"daemon request failed: {response.get('stderr')}")
            server_ms.append(float(response.get("ms") or 0.0))
        return server_ms, wall_ms, daemon.status(socket_path)
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        if process.stderr is not None:
            process.stderr.close()
        shutil.rmtree(state, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, help="Existing ledger database (the daemon refuses to create one)")
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--max-p50-ms", type=float, default=None, help="Fail when server p50 exceeds this")
    args = parser.parse_args()
    if args.runs < 2:
        parser.error("--runs must be >= 2")
    db = Path(args.db).expanduser().resolve()
    if not db.is_file():
        parser.error(f"--db is not a file: {db}")

    server_ms, wall_ms, status = daemon_run(db, args.runs)
    cold_ms = cold_cli(db, args.runs)
    result = {
        "db": str(db),
        "runs": args.runs,
        "daemon_server_ms": {"p50": pct(server_ms, 0.5), "p95": pct(server_ms, 0.95)},
        "daemon_wall_ms": {"p50": pct(wall_ms, 0.5), "p95": pct(wall_ms, 0.95)},
        "cold_cli_ms": {"p50": pct(cold_ms, 0.5), "p95": pct(cold_ms, 0.95)},
        "speedup_server": pct(cold_ms, 0.5) / max(pct(server_ms, 0.5), 1e-6),
        "status": status,
        "gate": None if args.max_p50_ms is None else {"max_p50_ms": args.max_p50_ms},
    }
    failed = args.max_p50_ms is not None and pct(server_ms, 0.5) > args.max_p50_ms
    result["gate"]["failed"] = failed
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"runs: {args.runs}   db: {db}")
        print(f"daemon server ms  p50 {pct(server_ms, 0.5):6.2f}   p95 {pct(server_ms, 0.95):6.2f}")
        print(f"daemon wall  ms   p50 {pct(wall_ms, 0.5):6.2f}   p95 {pct(wall_ms, 0.95):6.2f}")
        print(f"cold CLI     ms   p50 {pct(cold_ms, 0.5):6.2f}   p95 {pct(cold_ms, 0.95):6.2f}")
        print(f"server-side speedup vs cold CLI: {result['speedup_server']:.1f}x")
        if args.max_p50_ms is not None:
            print(f"gate: server p50 <= {args.max_p50_ms} ms -> {'FAIL' if failed else 'ok'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
