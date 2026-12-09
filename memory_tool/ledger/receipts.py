"""Write receipts and the projection outbox for the writable ledger (B3).

The ledger's ``events`` table already records *what happened*.  A receipt is the
client-facing answer to *one write attempt*: it carries the idempotency key, the
payload hash, a stable ``server_seq`` (the event id) and three independent stage
bits.  Keeping the stage bits in their own columns is the point: ``accepted``
must not be read as "lexical search can find it" or "the semantic index saw it".

This runtime executes lexical projection inline, so a committed unit leaves a
``done`` outbox job behind.  Semantic projection has no worker yet (B2 is not
green), so no semantic job is fabricated; the receipt says ``semantic_ready =
false`` and names the degradation instead of implying a pending job that no
worker will ever pick up.

The module is storage-only: it never opens a connection, never starts a
transaction and never reads a clock on its own (the caller passes ``now``).  The
lease on transaction boundaries stays in :class:`memory_tool.ledger.store.Ledger`.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from collections.abc import Mapping
from typing import Any

#: Receipt states.  ``queued`` is the only state a client may mint for itself.
RECEIPT_STATES = ("accepted", "refused", "queued")

#: Projection job states.  ``blocked`` is explicit: a missing capability is not
#: a job that is silently never run.
OUTBOX_STATES = ("pending", "done", "failed", "blocked")

#: The three (plus graph) stage bits, in the order the design names them.
STAGE_NAMES = ("canonical_committed", "lexical_ready", "semantic_ready", "graph_ready")

#: The local ledger has one implicit principal.  This is a namespace label, not
#: authentication; the service layer owns real principals and grants.
DEFAULT_PRINCIPAL = "local"

#: A client event id is an opaque key, not a document.  200 characters is well
#: above any UUID/ULID and keeps a hostile payload from becoming the key.
MAX_CLIENT_EVENT_ID = 200


def new_receipt_id() -> str:
    """Return a random receipt id (stable for the life of the row)."""
    return f"receipt_{secrets.token_hex(8)}"


def new_job_id() -> str:
    """Return a random outbox job id."""
    return f"job_{secrets.token_hex(8)}"


def payload_hash(payload: Mapping[str, Any]) -> str:
    """Hash a write payload canonically.

    The hash is the idempotency comparison: same key + same canonical payload is
    a replay; same key + a different hash is a conflict.  Nothing about the
    payload (which may contain a secret-shaped body) is stored twice here.
    """
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_client_event_id(value: Any) -> str | None:
    """Validate an optional client idempotency key.

    Args:
        value: Raw CLI/MCP argument.

    Returns:
        The stripped key, or ``None`` when absent/empty (legacy writes keep
        working; they simply have no replay identity).

    Raises:
        ValueError: The key is not a bounded, non-whitespace string.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("client_event_id_must_be_text")
    key = value.strip()
    if not key:
        return None
    if len(key) > MAX_CLIENT_EVENT_ID:
        raise ValueError("client_event_id_too_long")
    return key


def _load_json(row: sqlite3.Row, key: str) -> dict[str, Any]:
    """Decode one JSON column, tolerating a legacy/corrupt empty value."""
    keys = row.keys()
    raw = row[key] if key in keys else None
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def receipt_from_row(row: sqlite3.Row) -> dict[str, Any]:
    """Render one receipt row for the wire.

    ``server_seq`` is the event id, not a receipt-local counter: replaying the
    same key returns the same number, and a restore cannot renumber history.
    """
    detail = _load_json(row, "detail_json")
    stages = {name: bool(row[name]) for name in STAGE_NAMES}
    degradations: list[dict[str, str]] = []
    if row["state"] == "refused":
        degradations.append(
            {
                "name": "not_admitted",
                "detail": str(
                    detail.get("reason")
                    or "the write was refused; its audit event is durable"
                ),
            }
        )
    if row["state"] != "refused" and stages["canonical_committed"] and not stages["lexical_ready"]:
        degradations.append(
            {
                "name": "lexical_projection_pending",
                "detail": (
                    "the canonical state is durable; the lexical projection is not ready"
                ),
            }
        )
    if row["state"] != "refused" and not stages["semantic_ready"]:
        degradations.append(
            {
                "name": "semantic_unavailable",
                "detail": (
                    "no semantic index is wired in this runtime (B2 is not green); "
                    "search is lexical only"
                ),
            }
        )
    return {
        "receipt_id": str(row["receipt_id"]),
        "state": str(row["state"]),
        "operation": str(row["operation"]),
        "client_event_id": row["client_event_id"],
        "principal": str(row["principal"]),
        "payload_hash": str(row["payload_hash"]),
        "created_at": str(row["created_at"]),
        "server_seq": None if row["event_id"] is None else int(row["event_id"]),
        "unit_id": row["unit_id"],
        "revision_id": row["revision_id"],
        "stages": stages,
        "degradations": degradations,
        "detail": detail,
    }


def find_receipt(
    conn: sqlite3.Connection,
    client_event_id: str,
    *,
    principal: str = DEFAULT_PRINCIPAL,
) -> dict[str, Any] | None:
    """Return the receipt for ``(principal, client_event_id)``, or ``None``."""
    row = conn.execute(
        "SELECT * FROM write_receipts WHERE principal=? AND client_event_id=?",
        (principal, client_event_id),
    ).fetchone()
    return None if row is None else receipt_from_row(row)


def get_receipt(conn: sqlite3.Connection, receipt_id: str) -> dict[str, Any] | None:
    """Return one receipt by id, or ``None``."""
    row = conn.execute(
        "SELECT * FROM write_receipts WHERE receipt_id=?", (receipt_id,)
    ).fetchone()
    return None if row is None else receipt_from_row(row)


def insert_receipt(
    conn: sqlite3.Connection,
    *,
    operation: str,
    payload: Mapping[str, Any],
    now: str,
    state: str = "accepted",
    client_event_id: str | None = None,
    principal: str = DEFAULT_PRINCIPAL,
    canonical_committed: bool = False,
    lexical_ready: bool = False,
    semantic_ready: bool = False,
    graph_ready: bool = False,
    event_id: int | None = None,
    unit_id: str | None = None,
    revision_id: str | None = None,
    detail: Mapping[str, Any] | None = None,
    receipt_id: str | None = None,
) -> dict[str, Any]:
    """Insert one receipt row and return its wire shape.

    The caller must already hold the write transaction; the insert must roll
    back with the write it describes.
    """
    if state not in RECEIPT_STATES:
        raise ValueError("unknown_receipt_state")
    rid = receipt_id or new_receipt_id()
    conn.execute(
        "INSERT INTO write_receipts (receipt_id, client_event_id, principal, operation, "
        "payload_hash, state, canonical_committed, lexical_ready, semantic_ready, "
        "graph_ready, created_at, event_id, unit_id, revision_id, detail_json) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            rid,
            client_event_id,
            principal,
            operation,
            payload_hash(payload),
            state,
            int(bool(canonical_committed)),
            int(bool(lexical_ready)),
            int(bool(semantic_ready)),
            int(bool(graph_ready)),
            now,
            event_id,
            unit_id,
            revision_id,
            json.dumps(dict(detail or {}), ensure_ascii=False, sort_keys=True, default=str),
        ),
    )
    row = conn.execute(
        "SELECT * FROM write_receipts WHERE receipt_id=?", (rid,)
    ).fetchone()
    assert row is not None
    return receipt_from_row(row)


def insert_job(
    conn: sqlite3.Connection,
    *,
    receipt_id: str | None,
    operation: str,
    idempotency_key: str,
    now: str,
    target: str | None = None,
    state: str = "done",
    detail: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Insert one projection job and return its wire shape.

    ``idempotency_key`` is unique so a replayed write cannot enqueue the same
    projection twice; the caller composes it from the target (for example
    ``project.index:<unit>:<revision>``).
    """
    if state not in OUTBOX_STATES:
        raise ValueError("unknown_outbox_state")
    job_id = new_job_id()
    completed_at = now if state in ("done", "failed", "blocked") else None
    conn.execute(
        "INSERT OR IGNORE INTO write_outbox (job_id, receipt_id, operation, "
        "idempotency_key, target, state, attempts, created_at, completed_at, detail_json) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            job_id,
            receipt_id,
            operation,
            idempotency_key,
            target,
            state,
            1 if state == "done" else 0,
            now,
            completed_at,
            json.dumps(dict(detail or {}), ensure_ascii=False, sort_keys=True, default=str),
        ),
    )
    row = conn.execute(
        "SELECT * FROM write_outbox WHERE idempotency_key=?", (idempotency_key,)
    ).fetchone()
    assert row is not None
    return job_from_row(row)


def job_from_row(row: sqlite3.Row) -> dict[str, Any]:
    """Render one outbox row for the wire."""
    return {
        "job_id": str(row["job_id"]),
        "receipt_id": row["receipt_id"],
        "operation": str(row["operation"]),
        "idempotency_key": str(row["idempotency_key"]),
        "target": row["target"],
        "state": str(row["state"]),
        "attempts": int(row["attempts"]),
        "created_at": str(row["created_at"]),
        "completed_at": row["completed_at"],
        "detail": _load_json(row, "detail_json"),
    }


def jobs_for(conn: sqlite3.Connection, receipt_id: str) -> list[dict[str, Any]]:
    """Return the projection jobs belonging to one receipt."""
    rows = conn.execute(
        "SELECT * FROM write_outbox WHERE receipt_id=? ORDER BY created_at, job_id",
        (receipt_id,),
    ).fetchall()
    return [job_from_row(row) for row in rows]


def outbox_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Count outbox jobs per state (every declared state is present)."""
    counts = dict.fromkeys(OUTBOX_STATES, 0)
    for row in conn.execute(
        "SELECT state, COUNT(*) AS count FROM write_outbox GROUP BY state"
    ):
        counts[str(row["state"])] = int(row["count"])
    return counts


def receipt_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Count receipts per state."""
    counts = dict.fromkeys(RECEIPT_STATES, 0)
    for row in conn.execute(
        "SELECT state, COUNT(*) AS count FROM write_receipts GROUP BY state"
    ):
        counts[str(row["state"])] = int(row["count"])
    return counts


def latest_receipts(conn: sqlite3.Connection, limit: int = 5) -> list[dict[str, Any]]:
    """Return the newest receipts (bounded, newest first)."""
    rows = conn.execute(
        "SELECT * FROM write_receipts ORDER BY rowid DESC LIMIT ?",
        (max(0, int(limit)),),
    ).fetchall()
    return [receipt_from_row(row) for row in rows]


__all__ = [
    "DEFAULT_PRINCIPAL",
    "MAX_CLIENT_EVENT_ID",
    "OUTBOX_STATES",
    "RECEIPT_STATES",
    "STAGE_NAMES",
    "find_receipt",
    "get_receipt",
    "insert_job",
    "insert_receipt",
    "job_from_row",
    "jobs_for",
    "latest_receipts",
    "new_job_id",
    "new_receipt_id",
    "normalize_client_event_id",
    "outbox_counts",
    "payload_hash",
    "receipt_counts",
    "receipt_from_row",
]
