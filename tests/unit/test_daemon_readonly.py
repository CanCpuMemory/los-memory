"""Read-only daemon prototype: parity, scope, failure modes and permissions.

The daemon is only worth having if it is observably the *same* CLI on the other
side of a socket. These tests therefore treat a direct `python -m memory_tool
--db …` run as the control and compare stdout/rc, then pin the scope (writes and
`--db/--profile` overrides refused), the failure modes (stale socket, second
instance, idle exit, unsupported peer auth) and the filesystem contract (0600
socket in a 0700 directory).

Every test uses a temp database and a short /tmp state directory (AF_UNIX paths
on macOS are limited to ~100 bytes); nothing touches the operator's ledger.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from memory_tool import daemon

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]


def run_cli(argv: list[str], db: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "memory_tool", "--db", str(Path(db).resolve()), *argv],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )


def make_db(tmp_path: Path) -> Path:
    db = tmp_path / "ledger.sqlite3"
    created = subprocess.run(
        [sys.executable, "-m", "memory_tool", "mem", "init", "--db", str(db)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert created.returncode == 0, created.stderr
    seeded = subprocess.run(
        [
            sys.executable, "-m", "memory_tool", "--db", str(db),
            "mem", "add", "--track", "memory", "--content", "网关端口已改为 10090",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert seeded.returncode == 0, seeded.stderr
    return db


def start_daemon(state: Path, db: Path, *extra: str) -> tuple[subprocess.Popen, Path]:
    sock = state / "daemon.sock"
    process = subprocess.Popen(
        [
            sys.executable, "-m", "memory_tool.daemon", "serve",
            "--db", str(db), "--state-dir", str(state), *extra,
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    # A stale socket file may already exist; readiness means "status answers",
    # not "the path exists" (otherwise the first client races the bind).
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
    raise AssertionError("daemon did not answer status within 8s")


def stop_daemon(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    if process.stderr is not None:
        process.stderr.close()
    if process.stdout is not None:
        process.stdout.close()


@pytest.fixture()
def running(tmp_path: Path):
    state = Path(tempfile.mkdtemp(prefix="lmd-", dir="/tmp"))
    db = make_db(tmp_path)
    process, sock = start_daemon(state, db, "--idle", "30")
    try:
        yield state, db, sock, process
    finally:
        stop_daemon(process)
        shutil.rmtree(state, ignore_errors=True)


@pytest.mark.parametrize(
    "argv",
    [
        ["mem", "list", "--limit", "5", "--format", "json"],
        ["mem", "search", "网关", "--limit", "5", "--format", "json"],
        ["mem", "status", "--format", "json"],
    ],
)
def test_daemon_matches_the_direct_cli(running, argv: list[str]) -> None:
    _state, db, sock, _process = running
    remote = daemon.call(argv, sock)
    local = run_cli(argv, db)
    assert remote["rc"] == local.returncode, remote.get("stderr")
    assert remote["stdout"] == local.stdout


def test_external_writer_is_visible_on_the_next_request(running) -> None:
    _state, db, sock, _process = running
    added = run_cli(["mem", "add", "--track", "memory", "--content", "外部写：端口 10091"], db)
    assert added.returncode == 0, added.stderr
    remote = daemon.call(["mem", "search", "10091", "--limit", "5", "--format", "json"], sock)
    assert remote["rc"] == 0
    assert "10091" in remote["stdout"], "a fresh per-request connection must see the write"


@pytest.mark.parametrize(
    "argv",
    [
        ["mem", "add", "--track", "memory", "--content", "不许写"],
        ["mem", "archive", "unit_deadbeefcafe"],
    ],
)
def test_write_commands_are_refused(running, argv: list[str]) -> None:
    _state, _db, sock, _process = running
    remote = daemon.call(argv, sock)
    assert remote["rc"] == 2
    assert "read_only_daemon" in remote["stderr"]


@pytest.mark.parametrize(
    "argv",
    [
        ["mem", "list", "--db", "/tmp/other.sqlite3"],
        ["mem", "list", "--db=/tmp/other.sqlite3"],
        ["--profile", "codex", "mem", "list"],
    ],
)
def test_database_scope_cannot_be_overridden(running, argv: list[str]) -> None:
    _state, _db, sock, _process = running
    remote = daemon.call(argv, sock)
    assert remote["rc"] == 2
    assert "db_scope_is_fixed_by_the_daemon" in remote["stderr"]


def test_status_reports_requests_and_the_bound_database(running) -> None:
    _state, db, sock, _process = running
    assert daemon.call(["mem", "list", "--limit", "1", "--format", "json"], sock)["rc"] == 0
    status = daemon.status(sock)
    assert status["ok"] is True
    assert status["db"] == str(Path(db).resolve())
    assert status["requests"] >= 1
    assert status["p50_ms"] is not None


def test_socket_is_0600_in_a_0700_directory(running) -> None:
    state, _db, sock, _process = running
    assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(state).st_mode) == 0o700


def test_stale_socket_is_reclaimed_under_the_lock(tmp_path: Path) -> None:
    state = Path(tempfile.mkdtemp(prefix="lmd-", dir="/tmp"))
    db = make_db(tmp_path)
    stale = state / "daemon.sock"
    placeholder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    placeholder.bind(str(stale))
    placeholder.close()  # leaves the filesystem entry behind
    process, sock = start_daemon(state, db, "--idle", "30")
    try:
        assert daemon.call(["mem", "list", "--limit", "1", "--format", "json"], sock)["rc"] == 0
    finally:
        stop_daemon(process)
        shutil.rmtree(state, ignore_errors=True)


def test_a_second_instance_is_refused(running) -> None:
    state, db, _sock, _process = running
    second = subprocess.run(
        [
            sys.executable, "-m", "memory_tool.daemon", "serve",
            "--db", str(db), "--state-dir", str(state), "--idle", "5",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert second.returncode == 2, second.stderr
    assert "already_running" in second.stderr


def test_idle_daemon_exits_and_removes_its_socket(tmp_path: Path) -> None:
    state = Path(tempfile.mkdtemp(prefix="lmd-", dir="/tmp"))
    db = make_db(tmp_path)
    process, sock = start_daemon(state, db, "--idle", "0.2")
    try:
        deadline = time.time() + 6
        while time.time() < deadline and process.poll() is None:
            time.sleep(0.1)
        assert process.poll() == 0, "idle daemon should exit cleanly"
        assert not sock.exists(), "the socket must be removed on exit"
    finally:
        stop_daemon(process)
        shutil.rmtree(state, ignore_errors=True)


def test_peer_uid_is_the_current_user() -> None:
    first, second = socket.socketpair()
    try:
        assert daemon._peer_uid(first) == os.geteuid()
    finally:
        first.close()
        second.close()


def test_unsupported_peer_auth_fails_closed(tmp_path: Path, monkeypatch) -> None:
    db = make_db(tmp_path)
    monkeypatch.setattr(daemon, "_peer_auth_supported", lambda: False)
    with pytest.raises(daemon.DaemonError) as excinfo:
        daemon.serve(str(db), state_dir=tempfile.mkdtemp(prefix="lmd-", dir="/tmp"))
    assert excinfo.value.code == "peer_auth_unsupported"


def test_status_subcommand_reads_the_running_daemon(running) -> None:
    state, _db, _sock, _process = running
    result = subprocess.run(
        [sys.executable, "-m", "memory_tool.daemon", "status", "--state-dir", str(state)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["requests"] >= 0


def test_deadline_interrupts_slow_work() -> None:
    import time as _time

    started = _time.monotonic()
    with pytest.raises(daemon._RequestTimeout):
        with daemon._deadline(0.05):
            _time.sleep(0.5)
    assert _time.monotonic() - started < 0.4
