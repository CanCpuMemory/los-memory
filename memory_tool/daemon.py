"""Read-only Unix-socket daemon prototype for the memory CLI.

Why this exists: every `python -m memory_tool ...` pays ~48 ms of interpreter and
import startup, and the parser adds another 20–50 ms. A resident process can
serve the *read* commands in a few milliseconds — but only callers that speak the
socket directly benefit; a Python CLI invocation still pays its own startup.

Scope (Stage B, deliberately narrow):
  * read-only commands only (see `READ_ONLY`); writes are refused with rc=2;
  * one database per daemon (`--db`); requests may not override `--db/--profile`;
  * one request per connection, one connection at a time (single-threaded);
  * each request creates/destroys the CLI's own connection, so an external writer
    is visible on the next request and no cursor/transaction is kept open;
  * a wall-clock deadline interrupts the request (`SIGALRM`), and a timeout is
    reported as rc=2 — **never replayed** (a write could have committed; this
    prototype does not accept writes at all);
  * Unix socket only, 0600 in a 0700 state dir, peer uid must equal ours
    (`getpeereid` on macOS/BSD, `SO_PEERCRED` on Linux; unsupported platforms
    refuse to start), single-instance lock, stale-socket checks.

The request/response protocol is one JSON object per line:
  request:  {"v":1,"op":"exec","argv":["mem","list","--limit","1"]}
            {"v":1,"op":"status"}
  response: {"v":1,"rc":0,"stdout":"…","stderr":"…","ms":1.2}

Usage:
  python -m memory_tool.daemon serve --db PATH [--state-dir DIR] [--idle 300]
  python -m memory_tool.daemon status [--state-dir DIR]
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import io
import json
import os
import signal
import socket
import stat
import struct
import sys
import time
from collections import deque
from pathlib import Path

from . import cli

DEFAULT_STATE_DIR = Path.home() / ".local" / "share" / "los-memory" / "daemon"
DEFAULT_IDLE_SECONDS = 300.0
DEFAULT_REQUEST_TIMEOUT = 5.0
MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_LOG_BYTES = 8 * 1024 * 1024
SOCKET_PATH_LIMIT = 100  # macOS sun_path is 104 bytes including the NUL

# Only these (command, action) pairs are served. Everything else is refused
# before the CLI runs, so a typo cannot become a write on a read-only daemon.
READ_ONLY: dict[str, set[str]] = {
    "mem": {"list", "expand", "search", "status", "conflicts"},
}
FORBIDDEN_OVERRIDES = ("--db", "--profile")


class DaemonError(RuntimeError):
    """A startup or protocol error with a stable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class DaemonUnavailable(RuntimeError):
    """The client could not reach a daemon; callers should fall back in-process."""


class _RequestTimeout(Exception):
    pass


class Metrics:
    def __init__(self, db: str) -> None:
        self.db = db
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.pid = os.getpid()
        self.requests = 0
        self.rejected = 0
        self.errors = 0
        self.timeouts = 0
        self.peer_rejected = 0
        self._durations: deque[float] = deque(maxlen=500)

    def record(self, ms: float) -> None:
        self.requests += 1
        self._durations.append(ms)

    def percentile(self, fraction: float) -> float | None:
        if not self._durations:
            return None
        ordered = sorted(self._durations)
        index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
        return round(ordered[index], 2)

    def snapshot(self) -> dict:
        return {
            "ok": True,
            "pid": self.pid,
            "started_at": self.started_at,
            "db": self.db,
            "requests": self.requests,
            "rejected": self.rejected,
            "errors": self.errors,
            "timeouts": self.timeouts,
            "peer_rejected": self.peer_rejected,
            "p50_ms": self.percentile(0.50),
            "p95_ms": self.percentile(0.95),
        }


def default_paths(state_dir: str | os.PathLike[str] | None = None) -> tuple[Path, Path, Path]:
    root = Path(state_dir).expanduser() if state_dir else DEFAULT_STATE_DIR
    return root / "daemon.sock", root / "daemon.lock", root / "daemon.log.jsonl"


def _ctypes_getpeereid(fd: int) -> int | None:
    """macOS/BSD getpeereid(2) via libc: Python's socket object does not expose it."""
    try:
        import ctypes
        import ctypes.util

        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        function = libc.getpeereid
    except (OSError, AttributeError):
        return None
    uid = ctypes.c_uint()
    gid = ctypes.c_uint()
    if function(fd, ctypes.byref(uid), ctypes.byref(gid)) != 0:
        return None
    return int(uid.value)


def _peer_uid(conn: socket.socket) -> int | None:
    """Best-effort peer uid; None means 'cannot tell', which must fail closed.

    macOS/BSD: getpeereid(2) — Python does not expose it on every build, so the
    libc call is the portable path. Linux: SO_PEERCRED. `socket.getpeereid()`
    (uid, gid) is used first when the build does expose it.
    """
    getpeereid = getattr(conn, "getpeereid", None)
    if callable(getpeereid):
        try:
            uid, _gid = getpeereid()
            return int(uid)
        except OSError:
            return None
    if hasattr(socket, "SO_PEERCRED"):
        try:
            raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", raw)
            return int(uid)
        except OSError:
            return None
    try:
        return _ctypes_getpeereid(conn.fileno())
    except (OSError, AttributeError):
        return None


def _peer_auth_supported() -> bool:
    first, second = socket.socketpair()
    try:
        return _peer_uid(first) is not None
    finally:
        first.close()
        second.close()


def _prepare_state_dir(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise DaemonError("state_dir_not_a_directory", str(root))
    if info.st_uid != os.geteuid():
        raise DaemonError("state_dir_wrong_owner", str(root))
    os.chmod(root, 0o700)


def _check_socket_path(path: Path) -> None:
    encoded = str(path).encode("utf-8")
    if len(encoded) >= SOCKET_PATH_LIMIT:
        raise DaemonError(
            "socket_path_too_long",
            f"{len(encoded)} bytes >= {SOCKET_PATH_LIMIT}; use a shorter --state-dir",
        )


def _claim_socket(path: Path) -> None:
    """Refuse to delete anything but a stale socket owned by us."""
    if not os.path.lexists(path):
        return
    info = os.lstat(path)
    if not stat.S_ISSOCK(info.st_mode):
        raise DaemonError("socket_path_not_a_socket", str(path))
    if info.st_uid != os.geteuid():
        raise DaemonError("socket_wrong_owner", str(path))
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(str(path))
    except OSError:
        os.unlink(path)
        return
    finally:
        probe.close()
    raise DaemonError("already_running", str(path))


@contextlib.contextmanager
def _deadline(seconds: float):
    """Interrupt the in-process CLI after `seconds` (main thread, Unix only)."""

    def handler(_signum, _frame):
        raise _RequestTimeout()

    previous = signal.signal(signal.SIGALRM, handler)
    signal.setitimer(signal.ITIMER_REAL, max(0.001, seconds))
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    """Run the exact CLI entry point with argv, capturing output and exit code."""
    out, err = io.StringIO(), io.StringIO()
    previous = sys.argv
    previous_auto = os.environ.get("LOS_MEMORY_DAEMON")
    os.environ["LOS_MEMORY_DAEMON"] = "off"  # a daemon must never forward to itself
    rc = 0
    try:
        sys.argv = ["los-memory", *argv]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main()
    except SystemExit as exc:  # argparse errors and explicit exits
        code = exc.code
        rc = code if isinstance(code, int) else (0 if code is None else 1)
    finally:
        sys.argv = previous
        if previous_auto is None:
            os.environ.pop("LOS_MEMORY_DAEMON", None)
        else:
            os.environ["LOS_MEMORY_DAEMON"] = previous_auto
    return int(rc), out.getvalue(), err.getvalue()


def _command_and_action(argv: list[str]) -> tuple[str, str]:
    located = cli._locate_command(argv)
    if located is None:
        raise DaemonError("command_not_recognized")
    index, command = located
    tail = argv[index + 1 :]
    if not tail or tail[0].startswith("-"):
        raise DaemonError("action_required")
    return command, tail[0]


def _validate_request(request: object) -> tuple[str, list[str] | None]:
    """Return (op, argv) or raise DaemonError; also enforces the read-only scope."""
    if not isinstance(request, dict):
        raise DaemonError("request_must_be_object")
    if request.get("v") != 1:
        raise DaemonError("unsupported_protocol_version")
    op = request.get("op", "exec")
    if op == "status":
        return "status", None
    if op != "exec":
        raise DaemonError("unknown_op")
    argv = request.get("argv")
    if not isinstance(argv, list) or not argv or len(argv) > 200:
        raise DaemonError("argv_must_be_a_short_list")
    if not all(isinstance(item, str) and 0 < len(item) <= 4096 for item in argv):
        raise DaemonError("argv_items_must_be_strings")
    _validate_argv_scope(argv)
    return "exec", argv


def _validate_argv_scope(argv: list[str]) -> tuple[str, str]:
    """Shared by the daemon and the CLI's auto-forwarder (one rule, two callers)."""
    for item in argv:
        if item in FORBIDDEN_OVERRIDES or any(
            item.startswith(f"{flag}=") for flag in FORBIDDEN_OVERRIDES
        ):
            raise DaemonError("db_scope_is_fixed_by_the_daemon")
    command, action = _command_and_action(argv)
    if action not in READ_ONLY.get(command, set()):
        raise DaemonError("read_only_daemon", f"{command} {action}")
    return command, action


def _debug(event: str, reason: str) -> None:
    if os.environ.get("LOS_MEMORY_DAEMON_DEBUG"):
        print(json.dumps({"daemon": event, "reason": reason}, ensure_ascii=False), file=sys.stderr)


def maybe_forward(argv: list[str]) -> dict | None:
    """Forward a read-only command to the daemon when LOS_MEMORY_DAEMON=auto.

    Returns the daemon response, or None when the command must run in-process
    (env off, write scope, DB override, missing socket, unreachable daemon, or a
    daemon that unexpectedly refused the scope). Any read-only command that is
    re-run after a transport failure is safe; a delivered response is never
    re-run here.
    """
    if os.environ.get("LOS_MEMORY_DAEMON", "off").strip().lower() != "auto":
        return None
    try:
        _validate_argv_scope(argv)
    except DaemonError as exc:
        _debug("fallback", exc.code)
        return None
    socket_override = os.environ.get("LOS_MEMORY_DAEMON_SOCKET") or None
    _root, socket_file, _lock, _log = _paths(None, socket_override)
    if not socket_file.exists():
        _debug("fallback", "socket_absent")
        return None
    try:
        response = request({"v": 1, "op": "exec", "argv": list(argv)}, socket_path=socket_override, timeout=2.0)
    except DaemonUnavailable as exc:
        _debug("fallback", f"unavailable:{exc}")
        return None
    stderr = response.get("stderr") or ""
    if response.get("rc") == 2 and (
        "read_only_daemon" in stderr or "db_scope_is_fixed_by_the_daemon" in stderr
    ):
        # The two validators disagreed; in-process execution preserves behaviour.
        _debug("fallback", "daemon_refused_scope")
        return None
    return response


def _append_log(path: Path, row: dict) -> None:
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        if path.stat().st_size > MAX_LOG_BYTES:
            os.replace(path, path.with_suffix(path.suffix + ".1"))
    except OSError:
        # A broken log must not break the response.
        pass


def _send(conn: socket.socket, payload: dict) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
    conn.sendall(data)


def _handle(conn: socket.socket, db: str, metrics: Metrics, log_path: Path, deadline: float) -> None:
    started = time.perf_counter()
    argv: list[str] | None = None
    uid = _peer_uid(conn)
    if uid is None or uid != os.geteuid():
        metrics.peer_rejected += 1
        _send(conn, {"v": 1, "rc": 2, "stdout": "", "stderr": "peer_uid_rejected"})
        return
    raw = bytearray()
    conn.settimeout(deadline)
    try:
        while b"\n" not in raw:
            chunk = conn.recv(65536)
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > MAX_REQUEST_BYTES:
                raise DaemonError("request_too_large")
    except socket.timeout:
        metrics.errors += 1
        _send(conn, {"v": 1, "rc": 2, "stdout": "", "stderr": "request_read_timeout"})
        return

    try:
        request = json.loads(bytes(raw).split(b"\n", 1)[0] or b"{}")
        op, argv = _validate_request(request)
        if op == "status":
            _send(conn, {"v": 1, **metrics.snapshot()})
            return
        full_argv = ["--db", db, *argv]
        try:
            with _deadline(deadline):
                rc, stdout, stderr = _run_cli(full_argv)
        except _RequestTimeout:
            metrics.timeouts += 1
            rc, stdout, stderr = 2, "", f"request_timeout_after_{deadline:.1f}s"
        except Exception as exc:  # never leak a traceback to the client
            metrics.errors += 1
            rc, stdout, stderr = 1, "", f"internal_error: {exc.__class__.__name__}"
    except DaemonError as exc:
        metrics.rejected += 1
        rc, stdout, stderr = 2, "", str(exc)
    except json.JSONDecodeError:
        metrics.rejected += 1
        rc, stdout, stderr = 2, "", "invalid_json"
    ms = (time.perf_counter() - started) * 1000
    if len(stdout) + len(stderr) > MAX_RESPONSE_BYTES:
        rc, stdout, stderr = 2, "", "response_too_large"
        metrics.errors += 1
    metrics.record(ms)
    _append_log(
        log_path,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "argv": (argv or [])[:8],
            "rc": rc,
            "ms": round(ms, 2),
            "uid": uid,
        },
    )
    _send(conn, {"v": 1, "rc": rc, "stdout": stdout, "stderr": stderr, "ms": round(ms, 2)})


def serve(
    db: str,
    *,
    state_dir: str | os.PathLike[str] | None = None,
    socket_path: str | os.PathLike[str] | None = None,
    idle_seconds: float = DEFAULT_IDLE_SECONDS,
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
    max_requests: int | None = None,
) -> int:
    db_path = str(Path(db).expanduser().resolve())
    if not os.path.isfile(db_path):
        raise DaemonError("db_not_a_file", db_path)
    if not _peer_auth_supported():
        raise DaemonError("peer_auth_unsupported", "getpeereid/SO_PEERCRED unavailable")
    root, socket_file, lock_path, log_path = _paths(state_dir, socket_path)
    _prepare_state_dir(root)
    if socket_file.parent != root:
        _prepare_state_dir(socket_file.parent)
    _check_socket_path(socket_file)

    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(lock_fd)
        raise DaemonError("already_running", str(lock_path)) from exc

    _claim_socket(socket_file)
    # Warm the core parser so the first request is not ~20 ms slower than the rest.
    cli._cached_parser(set())
    # The query tap is an append-only CLI instrument, not part of the memory DB;
    # a daemon that claims "read-only" should not write it either. Restored below.
    previous_tap = os.environ.get("LOS_MEMORY_QUERY_TAP")
    os.environ["LOS_MEMORY_QUERY_TAP"] = "off"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stopping = {"value": False}

    def stop(_signum, _frame):
        stopping["value"] = True

    previous_term = signal.signal(signal.SIGTERM, stop)
    previous_int = signal.signal(signal.SIGINT, stop)
    metrics = Metrics(db_path)
    try:
        server.bind(str(socket_file))
        os.chmod(socket_file, 0o600)
        server.listen(8)
        server.settimeout(1.0)
        last_activity = time.monotonic()
        handled = 0
        while not stopping["value"]:
            try:
                conn, _addr = server.accept()
            except socket.timeout:
                if idle_seconds and time.monotonic() - last_activity >= idle_seconds:
                    break
                continue
            try:
                with conn:
                    try:
                        _handle(conn, db_path, metrics, log_path, request_timeout)
                    except (BrokenPipeError, ConnectionResetError):
                        # A probe or an aborted client must not take the daemon down.
                        metrics.errors += 1
            finally:
                handled += 1
                last_activity = time.monotonic()
            if max_requests is not None and handled >= max_requests:
                break
        return 0
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)
        server.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(socket_file)
        if previous_tap is None:
            os.environ.pop("LOS_MEMORY_QUERY_TAP", None)
        else:
            os.environ["LOS_MEMORY_QUERY_TAP"] = previous_tap
        os.close(lock_fd)


def _paths(state_dir: str | os.PathLike[str] | None, socket_path: str | os.PathLike[str] | None):
    root = Path(state_dir).expanduser() if state_dir else DEFAULT_STATE_DIR
    socket_file = Path(socket_path).expanduser() if socket_path else root / "daemon.sock"
    return root, socket_file, root / "daemon.lock", root / "daemon.log.jsonl"


def request(payload: dict, socket_path: str | os.PathLike[str] | None = None, timeout: float = 5.0) -> dict:
    """Send one request to the daemon; raise DaemonUnavailable when it cannot answer."""
    _root, socket_file, _lock, _log = _paths(None, socket_path)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(socket_file))
            client.sendall(data)
            raw = bytearray()
            while b"\n" not in raw:
                chunk = client.recv(65536)
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise DaemonUnavailable("response_too_large")
    except (OSError, socket.timeout) as exc:
        raise DaemonUnavailable(str(exc)) from exc
    try:
        return json.loads(bytes(raw).split(b"\n", 1)[0])
    except json.JSONDecodeError as exc:
        raise DaemonUnavailable("invalid_response") from exc


def call(argv: list[str], socket_path: str | os.PathLike[str] | None = None, timeout: float = 5.0) -> dict:
    """Execute one read-only command; the caller should fall back on DaemonUnavailable."""
    return request({"v": 1, "op": "exec", "argv": argv}, socket_path=socket_path, timeout=timeout)


def status(socket_path: str | os.PathLike[str] | None = None) -> dict:
    return request({"v": 1, "op": "status"}, socket_path=socket_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m memory_tool.daemon")
    sub = parser.add_subparsers(dest="op", required=True)
    serve_parser = sub.add_parser("serve", help="Serve read-only commands on a Unix socket")
    serve_parser.add_argument("--db", required=True, help="Database this daemon is bound to")
    serve_parser.add_argument("--state-dir", default=None, help="Directory for socket/lock/log (0700)")
    serve_parser.add_argument("--socket", default=None, help="Override the socket path")
    serve_parser.add_argument("--idle", type=float, default=DEFAULT_IDLE_SECONDS)
    serve_parser.add_argument("--request-timeout", type=float, default=DEFAULT_REQUEST_TIMEOUT)
    serve_parser.add_argument("--max-requests", type=int, default=None, help="Exit after N requests (tests)")
    status_parser = sub.add_parser("status", help="Print the daemon metrics")
    status_parser.add_argument("--state-dir", default=None)
    status_parser.add_argument("--socket", default=None)
    args = parser.parse_args(argv)
    try:
        if args.op == "serve":
            return serve(
                args.db,
                state_dir=args.state_dir,
                socket_path=args.socket,
                idle_seconds=args.idle,
                request_timeout=args.request_timeout,
                max_requests=args.max_requests,
            )
        response = status(socket_path=args.socket or (Path(args.state_dir) / "daemon.sock" if args.state_dir else None))
        print(json.dumps(response, ensure_ascii=False, indent=2))
        return 0 if response.get("ok") else 2
    except DaemonError as exc:
        print(f"daemon: {exc}", file=sys.stderr)
        return 2
    except DaemonUnavailable as exc:
        print(f"daemon unavailable: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
