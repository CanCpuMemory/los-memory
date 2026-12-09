"""JSON-line stdio MCP for the writable los-memory ledger.

This is the client-facing replacement surface for Nowledge: a local stdio server
with the same shape a memory MCP is expected to have (search / get / list /
status) plus the writes the ledger actually owns (add / replace / archive).
It never talks to Nowledge and never opens a profile database; the ledger path is
pinned at startup and every write goes through the same admission/transaction
path as ``mem add``.

Honesty in the tool descriptions matters here: search is **lexical** (trigram +
CJK bigrams), not semantic. Until B2 is green, a paraphrase query will miss; the
instructions say so, so a client does not read an empty result as "no memory".
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from .ledger import schema
from .ledger import receipts as ledger_receipts
from .ledger.schema import LedgerBusyError, LedgerRefusedError, LedgerUnavailableError
from .ledger.store import MAX_RESULTS, Ledger

INSTRUCTIONS = (
    "This is the local los-memory ledger, the writable replacement for Nowledge. "
    "It is a single-user SQLite ledger; the server is bound to one database at startup.\n"
    "SEARCH IS LEXICAL, NOT SEMANTIC: memory_search uses trigram/CJK-bigram substring matching. "
    "It is strong for identifiers, paths, versions, hostnames, filenames and short CJK terms, and "
    "weak for paraphrases. An empty result means 'not found lexically', not 'no such memory'.\n"
    "WRITES ARE REAL: memory_add / memory_replace / memory_archive change the ledger. memory_add "
    "runs the ledger's admission rules; a same-slot collision may return outranked/escalate instead "
    "of creating a unit. memory_replace appends a revision; archived/deprecated units refuse it. "
    "memory_archive is reversible only through the CLI (mem restore), not through this server.\n"
    "SCOPE: memory/key/project facts are filtered by project; a missing project is not a wildcard. "
    "Use memory_list to see what is actually active before concluding a scope is empty.\n"
    "Every result carries a unit id; memory_get expands it with full revisions and events. "
    "WRITE RECEIPTS: write tools accept client_event_id. Reusing it with the same payload returns "
    "the same receipt; a different payload is refused (idempotency conflict). memory_receipt shows "
    "the canonical_committed / lexical_ready / semantic_ready bits separately; semantic_ready is "
    "false because this runtime has no semantic index.\n"
    "RETRACTION: memory_retract blocks canonical reads and removes the unit from lexical search; "
    "memory_get history=true is the only read that still returns it."
)


def tool(name: str, description: str, properties: dict, required: list[str], *,
         read_only: bool, destructive: bool = False, idempotent: bool = False) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "idempotentHint": idempotent,
        },
    }


TRACK = {"type": "string", "enum": ["memory", "user", "key", "project", "daily"]}
PROJECT = {"type": "string", "minLength": 1, "maxLength": 64}
BRANCH = {"type": "string", "minLength": 1, "maxLength": 200}
SLOT = {"type": "string", "minLength": 1, "maxLength": 200}
UNIT_ID = {"type": "string", "minLength": 6, "maxLength": 64}
EVENT_ID = {"type": "string", "minLength": 1, "maxLength": 200}

TOOLS = [
    tool(
        "memory_search",
        "Lexical substring search over active ledger units (trigram at >=3 chars, CJK bigrams at 2, "
        "full scan otherwise). Returns {results, meta}; meta.paths names the index path per term and "
        "meta.mode is 'index+filter' or 'scan'. Not semantic: paraphrases may miss.",
        {
            "query": {"type": "string", "minLength": 1, "maxLength": 500},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS, "default": 10},
            "track": TRACK,
            "project": PROJECT,
            "include_archived": {"type": "boolean", "default": False},
        },
        ["query"],
        read_only=True,
    ),
    tool(
        "memory_list",
        "List units by track/state/project. Defaults to active units, newest last.",
        {
            "track": TRACK,
            "state": {
                "type": "string",
                "enum": ["active", "archived", "deprecated", "retracted", "all"],
                "default": "active",
            },
            "project": PROJECT,
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
        },
        [],
        read_only=True,
    ),
    tool(
        "memory_get",
        "Expand one unit: current content, full revision history and lifecycle events. A retracted "
        "unit is refused unless history=true (the history face).",
        {"id": UNIT_ID, "history": {"type": "boolean", "default": False}},
        ["id"],
        read_only=True,
    ),
    tool(
        "memory_status",
        "Counts by track/state, write receipts, outbox jobs and the bound database path. Read this "
        "before treating an empty project-scoped list as a product gap.",
        {},
        [],
        read_only=True,
    ),
    tool(
        "memory_add",
        "Create a unit through the ledger's admission rules. A same-slot collision may return "
        "outranked/escalate instead of creating a unit; sensitive shapes are blocked.",
        {
            "track": TRACK,
            "content": {"type": "string", "minLength": 1, "maxLength": 100_000},
            "project": PROJECT,
            "branch": BRANCH,
            "slot": SLOT,
            "day": {"type": "string", "minLength": 10, "maxLength": 10},
            "claim_status": {"type": "string", "minLength": 1, "maxLength": 32},
            "client_event_id": EVENT_ID,
        },
        ["track", "content"],
        read_only=False,
    ),
    tool(
        "memory_replace",
        "Append a revision to an active unit. Archived or deprecated units refuse replacement.",
        {
            "id": UNIT_ID,
            "content": {"type": "string", "minLength": 1, "maxLength": 100_000},
            "base_revision": {"type": "string", "minLength": 1, "maxLength": 64},
            "client_event_id": EVENT_ID,
        },
        ["id", "content"],
        read_only=False,
        idempotent=True,
    ),
    tool(
        "memory_archive",
        "Move a unit to archived (hidden from default recall, still readable by id). Reversible "
        "only through the CLI (`mem restore`).",
        {
            "id": UNIT_ID,
            "reason": {"type": "string", "minLength": 1, "maxLength": 500},
            "client_event_id": EVENT_ID,
        },
        ["id"],
        read_only=False,
        destructive=True,
        idempotent=True,
    ),
    tool(
        "memory_retract",
        "Withdraw a fact: block canonical reads, remove it from lexical search, keep its history "
        "readable through memory_get history=true. Not reversible through this server.",
        {
            "id": UNIT_ID,
            "reason": {"type": "string", "minLength": 1, "maxLength": 500},
            "client_event_id": EVENT_ID,
        },
        ["id", "reason"],
        read_only=False,
        destructive=True,
        idempotent=True,
    ),
    tool(
        "memory_receipt",
        "Read one write receipt by receipt id, client event id, or the newest one. Reports the "
        "canonical_committed / lexical_ready / semantic_ready stage bits and outbox jobs.",
        {
            "receipt_id": {"type": "string", "minLength": 1, "maxLength": 64},
            "client_event_id": EVENT_ID,
            "last": {"type": "boolean"},
        },
        [],
        read_only=True,
    ),
]


class ToolInputError(ValueError):
    """Invalid tool arguments (reported as a JSON-RPC invalid-params error)."""


def _check_schema(schema: dict, arguments: Any) -> None:
    if not isinstance(arguments, dict):
        raise ToolInputError("arguments must be an object")
    properties = schema["properties"]
    required = schema.get("required") or []
    unknown = set(arguments) - set(properties)
    if unknown:
        raise ToolInputError(f"unexpected argument(s): {', '.join(sorted(unknown))}")
    missing = set(required) - set(arguments)
    if missing:
        raise ToolInputError(f"missing argument(s): {', '.join(sorted(missing))}")
    for key, value in arguments.items():
        spec = properties[key]
        kind = spec.get("type")
        if kind == "string" and not isinstance(value, str):
            raise ToolInputError(f"{key} must be a string")
        if kind == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
            raise ToolInputError(f"{key} must be an integer")
        if kind == "boolean" and not isinstance(value, bool):
            raise ToolInputError(f"{key} must be a boolean")
        if kind == "string":
            if "minLength" in spec and len(value) < spec["minLength"]:
                raise ToolInputError(f"{key} is shorter than {spec['minLength']}")
            if "maxLength" in spec and len(value) > spec["maxLength"]:
                raise ToolInputError(f"{key} is longer than {spec['maxLength']}")
        if kind == "integer":
            if "minimum" in spec and value < spec["minimum"]:
                raise ToolInputError(f"{key} is below {spec['minimum']}")
            if "maximum" in spec and value > spec["maximum"]:
                raise ToolInputError(f"{key} is above {spec['maximum']}")
        if "enum" in spec and value not in spec["enum"]:
            raise ToolInputError(f"{key} must be one of {spec['enum']}")


def _row(ledger_row) -> dict[str, Any]:
    content = ledger_row.content or ""
    return {
        "id": ledger_row.id,
        "track": ledger_row.track,
        "project": ledger_row.project,
        "branch": ledger_row.branch,
        "state": "retracted" if ledger_row.retracted_at else ledger_row.state,
        "retracted": ledger_row.retracted_at is not None,
        "slot": ledger_row.slot,
        "revision": ledger_row.revision,
        "created_at": ledger_row.created_at,
        "excerpt": content[:240],
        "content_len": len(content),
    }


def _status(conn, db_path: str) -> dict[str, Any]:
    counts: dict[str, dict[str, int]] = {}
    for row in conn.execute(
        "SELECT track, CASE WHEN retracted_at IS NOT NULL THEN 'retracted' ELSE state END "
        "AS state, COUNT(*) AS count FROM units GROUP BY track, state ORDER BY track, state"
    ):
        counts.setdefault(row["track"], {})[row["state"]] = int(row["count"])
    retracted = conn.execute(
        "SELECT COUNT(*) FROM units WHERE retracted_at IS NOT NULL"
    ).fetchone()[0]
    return {
        "db": db_path,
        "counts": counts,
        "total": sum(sum(bucket.values()) for bucket in counts.values()),
        "retracted": int(retracted),
        "receipts": ledger_receipts.receipt_counts(conn),
        "outbox": ledger_receipts.outbox_counts(conn),
    }


def _call_tool(ledger: Ledger, name: str, arguments: dict[str, Any], db_path: str) -> Any:
    if name == "memory_search":
        result = ledger.search(
            arguments["query"],
            limit=arguments.get("limit", 10),
            track=arguments.get("track"),
            project=arguments.get("project"),
            include_archived=arguments.get("include_archived", False),
        )
        # B6 collects "real queries" per form and per source from the tap. The
        # CLI writes it; without this line an MCP client's searches are invisible
        # and the gate can only ever see `cli` events (measured 2026-12-06: 2
        # events, 0 from any client). Skipped when `db_path` is empty so a
        # fixture cannot derive a path from the operator's home directory.
        if db_path:
            try:
                from .ledger import tap as query_tap

                query_tap.record(
                    arguments["query"],
                    source="mcp",
                    db_path=db_path,
                    track=arguments.get("track"),
                    project=arguments.get("project"),
                    hits=len(result.get("results") or []),
                    mode=(result.get("meta") or {}).get("mode"),
                )
            except Exception:  # noqa: BLE001 - a tap failure must not fail a search
                pass
        return result
    if name == "memory_list":
        rows = ledger.list_units(
            track=arguments.get("track"),
            state=arguments.get("state", "active"),
            project=arguments.get("project"),
            limit=arguments.get("limit", 20),
        )
        return {"units": [_row(row) for row in rows], "count": len(rows)}
    if name == "memory_get":
        return ledger.expand(
            arguments["id"], allow_retracted=bool(arguments.get("history", False))
        )
    if name == "memory_status":
        return _status(ledger.conn, db_path)
    if name == "memory_add":
        with ledger.transaction():
            return ledger.add(
                arguments["track"],
                arguments["content"],
                project=arguments.get("project"),
                branch=arguments.get("branch"),
                slot=arguments.get("slot"),
                day=arguments.get("day"),
                claim_status=arguments.get("claim_status"),
                origin="mcp",
                actor="mcp",
                client_event_id=arguments.get("client_event_id"),
            )
    if name == "memory_replace":
        with ledger.transaction():
            return ledger.replace(
                arguments["id"],
                arguments["content"],
                actor="mcp",
                base_revision=arguments.get("base_revision"),
                client_event_id=arguments.get("client_event_id"),
            )
    if name == "memory_archive":
        with ledger.transaction():
            return ledger.archive(
                arguments["id"],
                actor="mcp",
                reason=arguments.get("reason"),
                client_event_id=arguments.get("client_event_id"),
            )
    if name == "memory_retract":
        with ledger.transaction():
            return ledger.retract(
                arguments["id"],
                reason=arguments["reason"],
                actor="mcp",
                client_event_id=arguments.get("client_event_id"),
            )
    if name == "memory_receipt":
        receipt = None
        if arguments.get("last"):
            rows = ledger_receipts.latest_receipts(ledger.conn, 1)
            receipt = rows[0] if rows else None
        elif arguments.get("receipt_id"):
            receipt = ledger_receipts.get_receipt(ledger.conn, arguments["receipt_id"])
        elif arguments.get("client_event_id"):
            receipt = ledger_receipts.find_receipt(ledger.conn, arguments["client_event_id"])
        else:
            raise ToolInputError("memory_receipt needs receipt_id, client_event_id or last")
        if receipt is None:
            raise LedgerRefusedError(
                "receipt_not_found",
                receipt_id=arguments.get("receipt_id"),
                client_event_id=arguments.get("client_event_id"),
            )
        return {
            "receipt": receipt,
            "jobs": ledger_receipts.jobs_for(ledger.conn, receipt["receipt_id"]),
        }
    raise ToolInputError(f"unknown tool: {name}")


def dispatch(conn, request: Any, db_path: str = "") -> dict | None:
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in request:
        return None
    response: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
    method = request.get("method")
    params = request.get("params", {})
    try:
        if not isinstance(params, dict):
            raise ToolInputError("params must be an object")
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in ("2024-11-05", "2025-03-26", "2025-06-18") else "2025-06-18"
            response["result"] = {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "los-memory-ledger", "version": "0.1.0"},
                "instructions": INSTRUCTIONS,
            }
            return response
        if method == "ping":
            response["result"] = {}
            return response
        if method == "tools/list":
            response["result"] = {"tools": TOOLS}
            return response
        if method != "tools/call":
            response["error"] = {"code": -32601, "message": "Method not found"}
            return response
        name = params.get("name")
        arguments = params.get("arguments", {})
        definition = next((entry for entry in TOOLS if entry["name"] == name), None)
        if definition is None:
            raise ToolInputError(f"unknown tool: {name}")
        _check_schema(definition["inputSchema"], arguments)
        ledger = Ledger(conn)
        try:
            payload = _call_tool(ledger, name, arguments, db_path)
        except sqlite3.OperationalError as exc:
            if schema.is_busy_error(exc):
                busy = LedgerBusyError(
                    "ledger_busy",
                    hint="another writer holds the ledger; retry with the same client_event_id",
                )
                response["result"] = {
                    "content": [{"type": "text", "text": f"{type(busy).__name__}: {busy}"}],
                    "isError": True,
                }
            else:
                unavailable = LedgerUnavailableError("ledger_unavailable", detail=str(exc))
                response["result"] = {
                    "content": [{"type": "text", "text": f"{type(unavailable).__name__}: {unavailable}"}],
                    "isError": True,
                }
            return response
        except (LedgerRefusedError, LedgerUnavailableError, ValueError) as exc:
            response["result"] = {
                "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                "isError": True,
            }
            return response
        response["result"] = {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": False,
        }
        return response
    except ToolInputError as exc:
        response["error"] = {"code": -32602, "message": str(exc)}
        return response


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        default=os.environ.get(schema.DB_ENV) or str(Path(schema.DEFAULT_DB_PATH).expanduser()),
        help="Ledger database (default: MEMORY_SERVICE_DB or ~/.local/share/los-memory/service.sqlite3)",
    )
    args = parser.parse_args(argv)
    os.umask(0o077)
    db_path = str(Path(args.db).expanduser().resolve())
    try:
        conn = schema.connect(db_path, create=False)
    except Exception as exc:  # LedgerUnavailableError and filesystem failures
        print(f"los-memory ledger MCP: cannot open {db_path}: {exc}", file=sys.stderr)
        return 2
    try:
        for line in sys.stdin:
            try:
                request = json.loads(line)
                result = dispatch(conn, request, db_path=db_path)
            except json.JSONDecodeError:
                result = {"jsonrpc": "2.0", "id": None,
                          "error": {"code": -32700, "message": "Parse error"}}
            if result is not None:
                print(json.dumps(result, ensure_ascii=False), flush=True)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
