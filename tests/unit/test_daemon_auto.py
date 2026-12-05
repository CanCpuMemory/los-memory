"""`LOS_MEMORY_DAEMON=auto`: forward read-only commands, never writes, always fall back.

The opt-in path has three invariants that matter more than the speedup:

  1. only the daemon's read-only whitelist is forwarded (a write must never be
     rejected by the daemon when the CLI could have run it in-process);
  2. any transport problem falls back to the in-process CLI (the daemon is an
     optimisation, never a dependency);
  3. the daemon itself executes with forwarding forced off, so a leaked `auto`
     in the daemon environment cannot cause self-recursion.

The tests measure "was it forwarded" by the daemon's own `requests` counter, not
by timing, so they cannot pass because of a slow first call.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from memory_tool import daemon

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]
READ = ["mem", "list", "--limit", "1", "--format", "json"]


WRITE_ACTIONS = {"add", "replace", "supersede", "archive", "merge", "split", "erase", "resolve", "import"}


def run_cli(argv: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    # The profile ledger is the operator's production DB. A write test that
    # forgets --db must fail here, not silently append a unit (2026-12-05: one
    # did; the unit was erased with receipt erase_abe5d74eee61).
    if any(token in WRITE_ACTIONS for token in argv) and not (
        "--db" in argv or any(token.startswith("--db=") for token in argv)
    ):
        raise AssertionError("write test must pin --db to a temp ledger")
    merged = {**os.environ, "LOS_MEMORY_DAEMON": "off", **(env or {})}
    return subprocess.run(
        [sys.executable, "-m", "memory_tool", *argv],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=merged,
    )


def make_db(tmp_path: Path) -> Path:
    db = tmp_path / "ledger.sqlite3"
    created = run_cli(["mem", "init", "--db", str(db)])
    assert created.returncode == 0, created.stderr
    seeded = run_cli(["mem", "add", "--db", str(db), "--track", "memory", "--content", "网关 10090"])
    assert seeded.returncode == 0, seeded.stderr
    return db


def start_daemon(state: Path, db: Path) -> tuple[subprocess.Popen, Path]:
    sock = state / "daemon.sock"
    process = subprocess.Popen(
        [
            sys.executable, "-m", "memory_tool.daemon", "serve",
            "--db", str(db), "--state-dir", str(state), "--idle", "30",
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 8
    while time.time() < deadline:
        if process.poll() is not None:
            stderr = process.stderr.read() if process.stderr else ""
            raise AssertionError(f"daemon exited rc={process.returncode}: {stderr}")
        if sock.exists():
            try:
                if daemon.status(sock).get("ok"):
                    return process, sock
            except daemon.DaemonUnavailable:
                pass
        time.sleep(0.05)
    process.kill()
    raise AssertionError("daemon did not become ready")


def stop_daemon(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    if process.stderr is not None:
        process.stderr.close()


@pytest.fixture()
def running(tmp_path: Path):
    state = Path(tempfile.mkdtemp(prefix="lmd-", dir="/tmp"))
    db = make_db(tmp_path)
    process, sock = start_daemon(state, db)
    try:
        yield state, db, sock, process
    finally:
        stop_daemon(process)
        shutil.rmtree(state, ignore_errors=True)


def auto_env(sock: Path, **extra: str) -> dict[str, str]:
    return {
        "LOS_MEMORY_DAEMON": "auto",
        "LOS_MEMORY_DAEMON_SOCKET": str(sock),
        "LOS_MEMORY_DAEMON_DEBUG": "1",
        **extra,
    }


def test_auto_forwards_a_read_command(running) -> None:
    _state, db, sock, _process = running
    before = daemon.status(sock)["requests"]
    forwarded = run_cli(READ, auto_env(sock))
    assert forwarded.returncode == 0, forwarded.stderr
    local = run_cli(["--db", str(Path(db).resolve()), *READ])
    assert forwarded.stdout == local.stdout
    assert daemon.status(sock)["requests"] == before + 1, "the daemon, not the CLI, served it"


def test_auto_output_is_byte_identical_to_the_local_cli(running) -> None:
    _state, db, sock, _process = running
    for argv in (READ, ["mem", "search", "网关", "--limit", "5", "--format", "json"]):
        forwarded = run_cli(argv, auto_env(sock))
        local = run_cli(["--db", str(Path(db).resolve()), *argv])
        assert forwarded.returncode == local.returncode
        assert forwarded.stdout == local.stdout


def test_auto_does_not_forward_a_write(running) -> None:
    _state, db, sock, _process = running
    before = daemon.status(sock)["requests"]
    # Pinned to the temp ledger. The --db override is itself a reason not to
    # forward; the read-only guard for a *write without* --db is covered directly
    # below, where it cannot touch any database.
    result = run_cli(["mem", "add", "--db", str(db), "--track", "memory", "--content", "不许进 daemon"], auto_env(sock))
    assert result.returncode == 0, result.stderr
    assert daemon.status(sock)["requests"] == before


def test_auto_does_not_forward_a_db_override(tmp_path: Path, running) -> None:
    _state, db, sock, _process = running
    before = daemon.status(sock)["requests"]
    result = run_cli(["--db", str(db), *READ], auto_env(sock))
    assert result.returncode == 0, result.stderr
    assert daemon.status(sock)["requests"] == before
    assert "fallback" in result.stderr and "db_scope" in result.stderr


def test_auto_falls_back_when_the_socket_is_absent(monkeypatch, capsys) -> None:
    absent = Path(tempfile.mkdtemp(prefix="lmd-", dir="/tmp")) / "nope.sock"
    monkeypatch.setenv("LOS_MEMORY_DAEMON", "auto")
    monkeypatch.setenv("LOS_MEMORY_DAEMON_SOCKET", str(absent))
    monkeypatch.setenv("LOS_MEMORY_DAEMON_DEBUG", "1")
    assert daemon.maybe_forward(READ) is None
    assert "socket_absent" in capsys.readouterr().err
    shutil.rmtree(absent.parent, ignore_errors=True)


def test_maybe_forward_is_off_by_default(monkeypatch) -> None:
    monkeypatch.delenv("LOS_MEMORY_DAEMON", raising=False)
    assert daemon.maybe_forward(READ) is None


def test_maybe_forward_refuses_writes_before_touching_the_socket(monkeypatch, capsys) -> None:
    monkeypatch.setenv("LOS_MEMORY_DAEMON", "auto")
    monkeypatch.setenv("LOS_MEMORY_DAEMON_DEBUG", "1")
    assert daemon.maybe_forward(["mem", "add", "--track", "memory", "--content", "x"]) is None
    assert "read_only_daemon" in capsys.readouterr().err


def test_daemon_internal_run_never_forwards(running) -> None:
    _state, db, sock, _process = running
    before = daemon.status(sock)["requests"]
    previous = os.environ.get("LOS_MEMORY_DAEMON")
    os.environ["LOS_MEMORY_DAEMON"] = "auto"
    os.environ["LOS_MEMORY_DAEMON_SOCKET"] = str(sock)
    try:
        # Pin --db: an unpinned CLI call would read the operator's profile ledger
        # locally and fail on CI where that ledger does not exist.
        rc, stdout, stderr = daemon._run_cli(
            ["--db", str(Path(db).resolve()), "mem", "list", "--limit", "1", "--format", "json"]
        )
    finally:
        if previous is None:
            os.environ.pop("LOS_MEMORY_DAEMON", None)
        else:
            os.environ["LOS_MEMORY_DAEMON"] = previous
        os.environ.pop("LOS_MEMORY_DAEMON_SOCKET", None)
    assert rc == 0, stderr
    assert '"ok": true' in stdout
    assert daemon.status(sock)["requests"] == before, "the daemon must not forward to itself"
