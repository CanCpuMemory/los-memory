"""Writable ledger MCP: handshake, tools, write→read, scope and errors.

The server is the client-facing replacement surface for Nowledge; the properties
that matter are (a) the stdio handshake is a real MCP handshake, (b) a write via
MCP is visible to every later read and goes through the ledger's admission
(not a bypass), and (c) an invalid call is a typed MCP error, never a traceback.

Every test uses a temp ledger; nothing reads the operator's profile databases.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from memory_tool import ledger_mcp  # noqa: E402
from memory_tool.ledger import schema  # noqa: E402


def open_conn(path: Path):
    return schema.connect(str(path), create=True)


def rpc(conn, method: str, params=None, request_id: int = 1, db_path: str = "") -> dict:
    request = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        request["params"] = params
    response = ledger_mcp.dispatch(conn, request, db_path=db_path)
    assert response is not None
    return response


def call(conn, name: str, arguments: dict, db_path: str = "") -> dict:
    return rpc(conn, "tools/call", {"name": name, "arguments": arguments}, db_path=db_path)


def payload(response: dict):
    result = response["result"]
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


def test_initialize_and_tool_catalog(tmp_path: Path) -> None:
    conn = open_conn(tmp_path / "ledger.sqlite3")
    try:
        init = rpc(conn, "initialize", {"protocolVersion": "2025-06-18"})
        assert init["result"]["serverInfo"]["name"] == "los-memory-ledger"
        assert "lexical" in init["result"]["instructions"].lower()
        listed = rpc(conn, "tools/list")["result"]["tools"]
        names = {entry["name"] for entry in listed}
        assert names == {
            "memory_search", "memory_list", "memory_get", "memory_status",
            "memory_add", "memory_replace", "memory_archive", "memory_retract",
            "memory_receipt",
        }
        by_name = {entry["name"]: entry for entry in listed}
        assert by_name["memory_search"]["annotations"]["readOnlyHint"] is True
        assert by_name["memory_add"]["annotations"]["readOnlyHint"] is False
        assert by_name["memory_archive"]["annotations"]["destructiveHint"] is True
        assert by_name["memory_retract"]["annotations"]["destructiveHint"] is True
        assert by_name["memory_receipt"]["annotations"]["readOnlyHint"] is True
    finally:
        conn.close()


def test_add_then_read_through_the_same_surface(tmp_path: Path) -> None:
    db = str(tmp_path / "ledger.sqlite3")
    conn = open_conn(tmp_path / "ledger.sqlite3")
    try:
        added = payload(call(conn, "memory_add", {"track": "memory", "content": "MCP 写入：端口 10090"}))
        unit_id = added["id"]
        assert added["created"] is True

        expanded = payload(call(conn, "memory_get", {"id": unit_id}))
        assert expanded["content"] == "MCP 写入：端口 10090"
        assert expanded["current_revision"] == 1

        found = payload(call(conn, "memory_search", {"query": "10090"}))
        assert unit_id in {item["id"] for item in found["results"]}
        assert found["meta"]["mode"] in {"index+filter", "scan"}

        listed = payload(call(conn, "memory_list", {"limit": 10}))
        assert unit_id in {item["id"] for item in listed["units"]}

        status = payload(call(conn, "memory_status", {}, db_path=db))
        assert status["db"] == str(Path(db).resolve())
        assert status["counts"]["memory"]["active"] == 1
    finally:
        conn.close()


def test_replace_and_archive_are_real_ledger_operations(tmp_path: Path) -> None:
    conn = open_conn(tmp_path / "ledger.sqlite3")
    try:
        unit_id = payload(call(conn, "memory_add", {"track": "memory", "content": "初始"}))["id"]
        replaced = payload(call(conn, "memory_replace", {"id": unit_id, "content": "修订后"}))
        assert replaced["revision"] == 2
        assert payload(call(conn, "memory_get", {"id": unit_id}))["content"] == "修订后"

        archived = payload(call(conn, "memory_archive", {"id": unit_id, "reason": "测试归档"}))
        assert archived["state"] == "archived"
        active = payload(call(conn, "memory_list", {"state": "active"}))
        assert unit_id not in {item["id"] for item in active["units"]}
        archived_list = payload(call(conn, "memory_list", {"state": "archived"}))
        assert unit_id in {item["id"] for item in archived_list["units"]}
    finally:
        conn.close()


def test_invalid_calls_are_typed_errors_not_tracebacks(tmp_path: Path) -> None:
    conn = open_conn(tmp_path / "ledger.sqlite3")
    try:
        missing = call(conn, "memory_add", {"track": "memory"})
        assert missing["error"]["code"] == -32602
        assert "missing argument" in missing["error"]["message"]

        unknown = call(conn, "memory_nope", {})
        assert unknown["error"]["code"] == -32602

        absent = call(conn, "memory_get", {"id": "unit_ffffffffffff"})
        assert absent["result"]["isError"] is True
        assert "unit_not_found" in absent["result"]["content"][0]["text"]
    finally:
        conn.close()


def test_notification_has_no_response(tmp_path: Path) -> None:
    conn = open_conn(tmp_path / "ledger.sqlite3")
    try:
        assert ledger_mcp.dispatch(conn, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    finally:
        conn.close()


def test_stdio_handshake_and_write(tmp_path: Path) -> None:
    db = tmp_path / "ledger.sqlite3"
    open_conn(db).close()
    process = subprocess.Popen(
        [sys.executable, "-m", "memory_tool.ledger_mcp", "--db", str(db)],
        cwd=REPO_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdin is not None and process.stdout is not None

        def send(request: dict) -> dict:
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            return json.loads(process.stdout.readline())

        init = send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2025-06-18"}})
        assert init["result"]["serverInfo"]["name"] == "los-memory-ledger"
        added = send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                      "params": {"name": "memory_add",
                                 "arguments": {"track": "memory", "content": "stdio 写入"}}})
        assert added["result"]["isError"] is False
        unit_id = json.loads(added["result"]["content"][0]["text"])["id"]
        fetched = send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "memory_get", "arguments": {"id": unit_id}}})
        assert json.loads(fetched["result"]["content"][0]["text"])["content"] == "stdio 写入"
    finally:
        if process.stdin is not None:
            process.stdin.close()
        process.wait(timeout=5)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    assert process.returncode in (0, None)


def test_missing_database_fails_fast(tmp_path: Path) -> None:
    missing = tmp_path / "missing.sqlite3"
    result = subprocess.run(
        [sys.executable, "-m", "memory_tool.ledger_mcp", "--db", str(missing)],
        cwd=REPO_ROOT,
        input="",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "cannot open" in result.stderr
    assert not missing.exists(), "the MCP server must not create a ledger"


def test_mcp_search_records_a_query_tap_event(tmp_path: Path) -> None:
    """A client's search must be visible to B6's per-source gate.

    The tap was CLI-only: `mem search` wrote it, MCP's `memory_search` did not, so
    B6 could only ever see source=cli (measured 2026-12-06: 2 events, 0 clients).
    """
    db = str(tmp_path / "ledger.sqlite3")
    conn = open_conn(tmp_path / "ledger.sqlite3")
    try:
        payload(call(conn, "memory_add", {"track": "memory", "content": "端口 10090"}))
        payload(call(conn, "memory_search", {"query": "10090"}, db_path=db))

        rows = [json.loads(line) for line in
                (tmp_path / "query-tap.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        assert rows, "MCP search wrote no tap event"
        assert rows[-1]["source"] == "mcp"
        assert rows[-1]["query"] == "10090"
        assert rows[-1]["hits"] >= 1
    finally:
        conn.close()


def test_mcp_search_without_a_db_path_does_not_touch_the_operator_tap(tmp_path: Path) -> None:
    """A fixture must not derive a tap path from the operator's home directory."""
    conn = open_conn(tmp_path / "ledger.sqlite3")
    try:
        payload(call(conn, "memory_add", {"track": "memory", "content": "端口 10090"}))
        payload(call(conn, "memory_search", {"query": "10090"}))
        assert not (tmp_path / "query-tap.jsonl").exists()
    finally:
        conn.close()


def test_write_receipt_retract_and_history_through_mcp(tmp_path: Path) -> None:
    """The new client surface: idempotent write, receipt stages, retract, history read."""
    conn = open_conn(tmp_path / "ledger.sqlite3")
    try:
        added = payload(call(conn, "memory_add", {
            "track": "memory",
            "content": "withdraw me 7788",
            "client_event_id": "mcp-evt-1",
        }))
        assert added["receipt"]["stages"] == {
            "canonical_committed": True,
            "lexical_ready": True,
            "semantic_ready": False,
            "graph_ready": False,
        }
        replayed = payload(call(conn, "memory_add", {
            "track": "memory",
            "content": "withdraw me 7788",
            "client_event_id": "mcp-evt-1",
        }))
        assert replayed["id"] == added["id"]
        assert replayed["replayed"] is True
        assert replayed["receipt"]["server_seq"] == added["receipt"]["server_seq"]

        receipt = payload(call(conn, "memory_receipt", {
            "client_event_id": "mcp-evt-1",
        }))
        assert receipt["receipt"]["receipt_id"] == added["receipt_id"]
        assert receipt["jobs"][0]["state"] == "done"

        retracted = payload(call(conn, "memory_retract", {
            "id": added["id"], "reason": "wrong fact",
        }))
        assert retracted["state"] == "retracted"
        assert payload(call(conn, "memory_search", {"query": "7788"}))["results"] == []
        refused = call(conn, "memory_get", {"id": added["id"]})
        assert refused["result"]["isError"] is True
        assert "RetractedRecordError" in refused["result"]["content"][0]["text"]
        history = payload(call(conn, "memory_get", {"id": added["id"], "history": True}))
        assert history["lifecycle"] == "retracted"
        assert history["content"] == "withdraw me 7788"
    finally:
        conn.close()


def test_busy_lock_is_a_tool_error_not_a_crash(tmp_path: Path, monkeypatch) -> None:
    """A locked ledger returns isError, so the server stays alive for the retry."""
    monkeypatch.setenv("MEMORY_SERVICE_BUSY_MS", "100")
    db = tmp_path / "busy-mcp.sqlite3"
    conn = open_conn(db)
    holder = schema.connect(str(db))
    holder.execute("BEGIN IMMEDIATE")
    try:
        response = call(conn, "memory_add", {"track": "memory", "content": "busy"})
        assert response["result"]["isError"] is True
        assert "LedgerBusyError" in response["result"]["content"][0]["text"]
    finally:
        holder.rollback()
        holder.close()
        conn.close()
