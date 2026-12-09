"""The writable ledger: units, revisions, lifecycle and search.

One write path, one read path. Every mutation appends to ``events`` (append-only)
and every content change appends a ``revisions`` row, so nothing rewrites
history. The derived search structures (``units_fts``, ``cjk_bigrams``) are
maintained here and can be rebuilt from ``revisions`` at any time.

Exit-code mapping is the caller's job (see ``memory_tool/ledger/cli.py``), but the
exception split *is* the contract:

* :class:`~memory_tool.ledger.schema.LedgerUnavailableError` — cannot judge (exit 2).
* :class:`~memory_tool.ledger.schema.LedgerRefusedError` — a real refusal (exit 1).
* ``ValueError`` — the request itself is not well formed (exit 2).
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from . import admission, receipts
from .evolve_md import parse_entry
from .schema import (
    BRANCH_SCOPED_TRACKS,
    PROJECT_TRACKS,
    SCOPE_SEPARATOR,
    STATES,
    TRACKS,
    IdempotencyConflictError,
    LedgerRefusedError,
    RetractedRecordError,
    RevisionConflictError,
)

__all__ = ["Ledger", "utc_now"]

#: trigram tokenizer cannot match patterns shorter than 3 characters.
FTS_MIN_TERM = 3
#: 2-character CJK terms (trigram cannot serve them) route to the bigram index.
CJK_CHAR = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]")
#: Snippet window around the first hit, in characters each side.
SNIPPET_RADIUS = 80
#: Search result cap, so a broad query cannot turn into a corpus dump.
MAX_RESULTS = 50


def utc_now() -> str:
    """Return the current UTC time as an ISO-8601 string (``...Z``)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_local() -> str:
    """Return today's local date (``YYYY-MM-DD``) for the daily track."""
    return datetime.now().strftime("%Y-%m-%d")


def canonical_content(raw: str) -> str:
    """Normalise entry text for storage, refusing an empty entry.

    Raises:
        ValueError: ``empty_content`` — an empty entry is not a writable fact.
    """
    if not isinstance(raw, str):
        raise ValueError("content_must_be_text")
    text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ValueError("empty_content")
    return text


def content_digest(content: str) -> str:
    """Return the sha256 of the canonical content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def fts_rowid(unit_id: str) -> int:
    """Stable FTS rowid so reindexing a unit is a primary-key delete, not a scan.

    Same reason ``memory_tool/shadow.py`` derives its rowid: ``units_fts`` keeps a
    copy of the text, and replacing an entry must remove the previous row in O(1).
    """
    digest = hashlib.sha256(unit_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") & ((1 << 63) - 1)


def searchable_text(content: str) -> str:
    """Derive the indexed text from stored content.

    Program tokens (``[id:…] [slot:…] [supersedes:…] [2026-01-01]``) are metadata
    and stay out of the index; human-facing tokens such as ``[summary:…]`` and
    ``[<project>]`` are kept, because they are how the corpus titles an entry.
    """
    entry = parse_entry(content)
    return entry.searchable_text or entry.body


def build_scope_key(track: str, project: str | None, branch: str | None, day: str | None) -> str:
    """Build the unambiguous scope key of a unit."""
    return SCOPE_SEPARATOR.join([track, project or "", branch or "", day or ""])


def validate_scope(
    track: str,
    project: str | None,
    branch: str | None,
    day: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Validate a scope request and return its normalised parts.

    Validation is fail-closed on purpose: a missing project for a project track is
    refused rather than defaulted, because guessing a project is how cross-project
    isolation breaks silently (the same rule the contract layer states).

    Raises:
        ValueError: The scope is not well formed. The message is the machine code.
    """
    if track not in TRACKS:
        raise ValueError("unknown_track")
    project = _clean(project)
    branch = _clean(branch)
    day = _clean(day)
    for name, value in (("project", project), ("branch", branch), ("day", day)):
        if value is not None and SCOPE_SEPARATOR in value:
            raise ValueError(f"reserved_separator_in_{name}")
    if track in PROJECT_TRACKS:
        if project is None:
            raise ValueError("project_required")
    elif project is not None:
        raise ValueError("project_not_applicable")
    if branch is not None:
        if track not in BRANCH_SCOPED_TRACKS:
            raise ValueError("branch_not_applicable")
        branch = normalize_branches(branch)
    if track == "daily":
        if day is None:
            day = today_local()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError("invalid_day")
    elif day is not None:
        raise ValueError("day_not_applicable")
    return project, branch, day


def normalize_branches(branch: str | None) -> str | None:
    """Normalise a branch scope to ``"a,b"`` form; ``None``/empty means every branch.

    ``evolve`` writes ``[branch:main,dev]`` and treats an absent tag as "visible in
    every branch", so a single column can hold the whole list: ``NULL`` = all
    branches, otherwise a comma-separated set.
    """
    if branch is None:
        return None
    parts = [part.strip() for part in str(branch).split(",") if part.strip()]
    if not parts:
        raise ValueError("invalid_branch")
    for part in parts:
        if SCOPE_SEPARATOR in part:
            raise ValueError("reserved_separator_in_branch")
    return ",".join(dict.fromkeys(parts))


def _clean(value: str | None) -> str | None:
    """Strip a scope value, mapping an empty string to ``None``."""
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped or None


def _new_id(prefix: str) -> str:
    """Return a short opaque identifier (random, so two devices cannot collide)."""
    return f"{prefix}_{secrets.token_hex(6)}"


@dataclass(frozen=True)
class LedgerRow:
    """One unit joined with its current revision, as read by ``list``/``search``."""

    id: str
    track: str
    project: str | None
    branch: str | None
    scope_key: str
    state: str
    slot: str | None
    superseded_by: str | None
    created_at: str
    updated_at: str
    day: str | None
    origin: str
    origin_key: str | None
    revision: int
    revision_id: str
    digest: str
    content: str
    retracted_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> LedgerRow:
        """Build a row from a ``units JOIN revisions`` result."""
        return cls(
            id=row["id"],
            track=row["track"],
            project=row["project"],
            branch=row["branch_scope"],
            scope_key=row["scope_key"],
            state=row["state"],
            slot=row["slot"],
            superseded_by=row["superseded_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            day=row["day"],
            origin=row["origin"],
            origin_key=row["origin_key"],
            revision=row["revision"],
            revision_id=row["revision_id"],
            digest=row["digest"],
            content=row["content"],
            retracted_at=row["retracted_at"],
        )

    def brief(self, excerpt: int = 160) -> dict[str, Any]:
        """Return the list-shaped projection (no full body)."""
        return {
            "id": self.id,
            "track": self.track,
            "project": self.project,
            "branch": self.branch,
            "state": "retracted" if self.retracted_at else self.state,
            "slot": self.slot,
            "superseded_by": self.superseded_by,
            "day": self.day,
            "revision": self.revision,
            "origin": self.origin,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "retracted_at": self.retracted_at,
            "retracted": self.retracted_at is not None,
            "excerpt": _excerpt(self.content, excerpt),
        }


def _excerpt(content: str, limit: int) -> str:
    """Return a single-line excerpt of an entry."""
    flat = re.sub(r"\s+", " ", content).strip()
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


_LATEST_REVISION_SQL = (
    "SELECT u.*, r.revision AS revision, r.revision_id AS revision_id, "
    "r.content AS content, r.digest AS digest "
    "FROM units u JOIN revisions r ON r.unit_id = u.id "
    "AND r.revision = (SELECT MAX(r2.revision) FROM revisions r2 WHERE r2.unit_id = u.id) "
)


class Ledger:
    """Writable memory ledger bound to one open SQLite connection."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        project_slugs: dict[str, str] | None = None,
        record_receipts: bool = True,
    ) -> None:
        """Bind the ledger to an open, schema-initialised connection.

        Args:
            conn: Open connection with the ledger schema installed.
            project_slugs: Optional ``{evolve directory hash: registry key}`` map. It
                only *resolves* the identifiers a caller uses: the stored identity of
                a project-scoped unit is always the evolve hash, so the same fact
                cannot end up addressable under two names depending on which flags an
                import used.
            record_receipts: Whether write methods mint receipts.  The importer
                turns this off: 6,700 historical entries are not 6,700 client
                write attempts, and a receipt per entry would double the import
                write volume for no client that will ever read it.
        """
        self.conn = conn
        self.project_slugs = dict(project_slugs or {})
        self._slug_to_hash = {slug: digest for digest, slug in self.project_slugs.items()}
        self.record_receipts = bool(record_receipts)

    def resolve_project(self, project: str | None) -> str | None:
        """Resolve a project reference (hash or registry key) to the stored identity."""
        if project is None:
            return None
        value = str(project).strip()
        if not value:
            return None
        if value in self.project_slugs:
            return value
        return self._slug_to_hash.get(value, value)

    def project_aliases(self, project: str | None) -> list[str]:
        """Return every store-level value that refers to this project.

        A slug and its hash are the same project, so a query must match either; this
        keeps ``list --project dsfolder`` and ``list --project 2d4994d462af``
        equivalent once a registry mapping is loaded.
        """
        resolved = self.resolve_project(project)
        if resolved is None:
            return []
        aliases = [resolved]
        slug = self.project_slugs.get(resolved)
        if slug and slug not in aliases:
            aliases.append(slug)
        raw = None if project is None else str(project).strip()
        if raw and raw not in aliases:
            aliases.append(raw)
        return aliases

    # --------------------------------------------------------- write receipts

    def _attach_receipt(self, result: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
        """Attach a receipt to a write result without nesting it inside itself."""
        result["receipt_id"] = receipt["receipt_id"]
        result["receipt"] = receipt
        return result

    def _replay(
        self,
        operation: str,
        client_event_id: str | None,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Return the stored result for a replayed key, or ``None``.

        A key reused with a different payload is refused here, before any unit,
        revision or event is touched.  ``server_seq`` in the refusal is the
        stored receipt's event id, so the caller can point at the write that
        already owns the key.
        """
        if client_event_id is None:
            return None
        stored = receipts.find_receipt(self.conn, client_event_id)
        if stored is None:
            return None
        submitted_hash = receipts.payload_hash(payload)
        if stored["operation"] != operation or stored["payload_hash"] != submitted_hash:
            raise IdempotencyConflictError(
                "the idempotency key was already used with a different payload; "
                "nothing was overwritten",
                client_event_id=client_event_id,
                stored_operation=stored["operation"],
                submitted_operation=operation,
                stored_payload_hash=stored["payload_hash"],
                submitted_payload_hash=submitted_hash,
                stored_receipt=stored,
            )
        detail = stored.get("detail") or {}
        # A refused revision conflict is an exception at the live call site.  A
        # replay must return the same refusal (exit 1 / HTTP 409), not a success
        # shape with only a receipt: the original base revision is still stale.
        if stored.get("state") == "refused" and detail.get("reason") == "revision_conflict":
            raise RevisionConflictError(
                "the base revision is no longer current; nothing was merged or overwritten "
                "(replayed refusal)",
                current_revision=detail.get("current_revision"),
                current_revision_id=detail.get("current_revision_id"),
                base_revision=detail.get("base_revision"),
                conflict_event_id=detail.get("conflict_event_id"),
                receipt=stored,
                replayed=True,
            )
        original = detail.get("result") if isinstance(detail, dict) else None
        replayed = dict(original) if isinstance(original, dict) else {}
        replayed["replayed"] = True
        return self._attach_receipt(replayed, stored)

    def _record(
        self,
        *,
        operation: str,
        payload: dict[str, Any],
        now: str,
        state: str = "accepted",
        client_event_id: str | None = None,
        canonical: bool = True,
        lexical: bool = False,
        semantic: bool = False,
        graph: bool = False,
        event_id: int | None = None,
        unit_id: str | None = None,
        revision_id: str | None = None,
        detail: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        jobs: Sequence[dict[str, Any]] = (),
        receipt_id: str | None = None,
    ) -> dict[str, Any]:
        """Record one receipt (and its projection jobs) inside the write transaction."""
        if not self.record_receipts:
            return {}
        stored_detail = dict(detail or {})
        if result is not None:
            stored_detail["result"] = {
                key: value for key, value in result.items() if key not in ("receipt", "receipt_id")
            }
        receipt = receipts.insert_receipt(
            self.conn,
            operation=operation,
            payload=payload,
            now=now,
            state=state,
            client_event_id=client_event_id,
            canonical_committed=canonical,
            lexical_ready=lexical,
            semantic_ready=semantic,
            graph_ready=graph,
            event_id=event_id,
            unit_id=unit_id,
            revision_id=revision_id,
            detail=stored_detail,
            receipt_id=receipt_id,
        )
        for job in jobs:
            receipts.insert_job(
                self.conn,
                receipt_id=receipt["receipt_id"],
                operation=str(job["operation"]),
                idempotency_key=str(job["key"]),
                now=now,
                target=job.get("target"),
                state=str(job.get("state", "done")),
                detail=job.get("detail"),
            )
        if result is not None:
            self._attach_receipt(result, receipt)
        return receipt

    def _receipt_payload(self, **fields: Any) -> dict[str, Any]:
        """Canonical client payload for idempotency (opaque values are hashed)."""
        return dict(fields)

    def _base_revision_matches(
        self, row: LedgerRow, base_revision: str | int | None
    ) -> bool:
        """Whether ``base_revision`` names this unit's current revision.

        Both the numeric revision and the opaque ``revision_id`` are accepted:
        the CLI exposes the number, while the MCP client already holds ids.
        """
        if base_revision is None:
            return True
        text = str(base_revision).strip()
        if not text:
            return False
        if text == row.revision_id:
            return True
        return bool(text.isdigit() and int(text) == row.revision)

    def _revision_conflict(
        self,
        *,
        operation: str = "memory.revise",
        unit_id: str,
        row: LedgerRow,
        base_revision: str | int | None,
        text: str,
        digest: str,
        actor: str,
        now: str,
        receipt_payload: dict[str, Any],
        client_event_id: str | None,
    ) -> None:
        """Record the losing proposal, then refuse with the current revision.

        The proposal is kept as an event (not as a revision): it is evidence a
        reviewer can inspect, while ``current_revision`` stays the only head.
        """
        event_id = self._event(
            "revision_conflict",
            unit_id,
            None,
            actor,
            now,
            {
                "base_revision": None if base_revision is None else str(base_revision),
                "current_revision": row.revision,
                "current_revision_id": row.revision_id,
                "submitted_content": text,
                "submitted_digest": digest,
            },
        )
        receipt = self._record(
            operation=operation,
            payload=receipt_payload,
            now=now,
            state="refused",
            client_event_id=client_event_id,
            event_id=event_id,
            canonical=True,
            unit_id=unit_id,
            revision_id=row.revision_id,
            detail={
                "reason": "revision_conflict",
                "base_revision": None if base_revision is None else str(base_revision),
                "current_revision": row.revision,
                "current_revision_id": row.revision_id,
                "conflict_event_id": event_id,
            },
            # Keep a stable result in the receipt itself: a same-key/same-payload
            # retry must be able to name the refused write (id/changed/reason),
            # even though the retry still raises RevisionConflictError.
            result={
                "id": unit_id,
                "created": False,
                "changed": False,
                "refused": True,
                "reason": "revision_conflict",
                "base_revision": None if base_revision is None else str(base_revision),
                "current_revision": row.revision,
                "current_revision_id": row.revision_id,
                "conflict_event_id": event_id,
            },
        )
        raise RevisionConflictError(
            "the base revision is no longer current; nothing was merged or overwritten",
            current_revision=row.revision,
            current_revision_id=row.revision_id,
            base_revision=None if base_revision is None else str(base_revision),
            conflict_event_id=event_id,
            receipt=receipt,
        )

    # ------------------------------------------------------------------ writes

    @contextmanager
    def transaction(self, dry_run: bool = False) -> Iterator[None]:
        """Run a unit of work atomically; a dry run rolls everything back.

        ``SAVEPOINT`` is used rather than ``BEGIN`` because the driver may already
        be inside an implicit transaction; rolling back to the savepoint is what
        makes ``--dry-run`` a real "wrote nothing" guarantee instead of a claim.

        A conflict whose refusal receipt is itself the audit trail (a stale
        ``base_revision``) marks the exception ``keep_audit``: the audit event and
        the refused receipt commit, then the exception propagates.  A dry run
        still rolls the savepoint back, so ``--dry-run`` writes nothing.
        """
        if dry_run:
            self.conn.execute("SAVEPOINT ledger_dry_run")
            try:
                yield
            finally:
                self.conn.execute("ROLLBACK TO ledger_dry_run")
                self.conn.execute("RELEASE ledger_dry_run")
            return
        try:
            yield
            self.conn.commit()
        except BaseException as exc:
            if getattr(exc, "keep_audit", False):
                self.conn.commit()
            else:
                self.conn.rollback()
            raise

    def add(
        self,
        track: str,
        content: str,
        *,
        project: str | None = None,
        branch: str | None = None,
        slot: str | None = None,
        day: str | None = None,
        claim_status: str | None = None,
        origin: str = "cli",
        origin_key: str | None = None,
        actor: str = "cli",
        payload: dict[str, Any] | None = None,
        dedupe: bool = True,
        asserted_at: str | None = None,
        on_conflict: str = "auto",
        client_event_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a unit (or update the unit identified by ``origin_key``).

        Admission is **conflict-centric, not confirmation-centric** (see
        :mod:`memory_tool.ledger.admission`): a write that overlaps nothing lands
        immediately; only a same-``slot`` collision is judged, and it is judged
        mechanically by ``(authority, asserted_at, recorded_at)``. The four
        outcomes that are not "just write it":

        * ``block`` — sensitive shape (private key / ``sk-`` / password assignment):
          refused, nothing written.
        * ``dedupe`` — identical body already active in scope: returns that unit.
        * ``outranked`` — the existing occupant wins (e.g. an owner assertion vs a
          sub-agent write): refused, content kept in the event ledger for audit.
        * ``escalate`` — same authority *and* same event time with different bodies:
          the only case that needs a human; recorded as ``conflict_escalated`` and
          listed by ``mem conflicts``.

        ``on_conflict`` overrides the decision for flow control: ``auto`` (default),
        ``escalate`` (always ask), ``reject`` (refuse any slot collision),
        ``append`` (bypass, used by historical imports).

        Two idempotency rules, both required by the write contract:

        * same content + same scope (track/project/branch/day) + still active ⇒
          return the existing unit and append nothing (``created: false``);
        * a given ``origin_key`` identifies one unit forever; a changed digest
          appends a new revision instead of creating a second unit.

        A slot behaves like evolve's ``[slot:]``: activating a slot deactivates
        whatever else was active in that slot *in the same scope*.

        ``client_event_id`` is the optional idempotency key (B3).  A replay with
        the same canonical payload returns the stored receipt and result; the
        same key with a different payload raises
        :class:`~memory_tool.ledger.schema.IdempotencyConflictError` and writes
        nothing.  Absent keys keep the legacy behaviour (content dedupe still
        applies, but a retry of a *different* body is a new write).

        Returns:
            A JSON-ready dict describing what happened.
        """
        client_event_id = receipts.normalize_client_event_id(client_event_id)
        # The hash is built from the *submitted* values, before server defaults
        # (daily's day) or project-slug resolution, so a retry is compared to the
        # request the client actually made.
        receipt_payload = self._receipt_payload(
            track=track,
            content=content,
            project=project,
            branch=branch,
            slot=slot,
            day=day,
            claim_status=claim_status,
            origin=origin,
            origin_key=origin_key,
            actor=actor,
            asserted_at=asserted_at,
            on_conflict=on_conflict,
            payload=payload,
        )
        # Read-then-write: take the write lock before the dedupe/slot reads, or two
        # connections can both admit the same slot (two active successors were
        # reproduced with two concurrent supersedes, 2026-12-05).
        self._begin_write()
        replayed = self._replay("memory.add", client_event_id, receipt_payload)
        if replayed is not None:
            return replayed
        project, branch, day = validate_scope(track, project, branch, day)
        project = self.resolve_project(project)
        text = canonical_content(content)
        digest = content_digest(text)
        slot = _clean(slot)
        scope_key = build_scope_key(track, project, branch, day)
        now = utc_now()

        if origin_key is not None:
            existing = self._by_origin_key(origin_key)
            if existing is not None:
                return self._update_existing(
                    existing,
                    text,
                    digest,
                    claim_status,
                    actor,
                    now,
                    payload,
                    client_event_id=client_event_id,
                    receipt_payload=receipt_payload,
                )

        if dedupe:
            duplicate = self._find_active_duplicate(scope_key, digest)
            if duplicate is not None:
                event_id = self._event(
                    "add_deduped",
                    duplicate.id,
                    None,
                    actor,
                    now,
                    {"digest": digest, "scope_key": scope_key, **(payload or {})},
                )
                result = {
                    "id": duplicate.id,
                    "created": False,
                    "deduped": True,
                    "changed": False,
                    "track": track,
                    "project": project,
                    "branch": branch,
                    "day": day,
                    "slot": duplicate.slot,
                    "state": duplicate.state,
                    "revision": duplicate.revision,
                }
                self._record(
                    operation="memory.add",
                    payload=receipt_payload,
                    now=now,
                    client_event_id=client_event_id,
                    event_id=event_id,
                    unit_id=duplicate.id,
                    revision_id=duplicate.revision_id,
                    lexical=True,
                    detail={"outcome": "deduped", "digest": digest},
                    result=result,
                    jobs=[
                        {
                            "operation": "project.index",
                            "key": f"project.index:{duplicate.id}:{duplicate.revision_id}",
                            "target": duplicate.id,
                            "detail": {"mode": "reused"},
                        }
                    ],
                )
                return result

        # ── 准入：写入自由，只有 slot 冲突才判（见 memory_tool/ledger/admission.py）
        if on_conflict not in ("auto", "escalate", "reject", "append"):
            raise ValueError("unknown_on_conflict")
        decision = admission.decide(
            admission.Incoming(
                track=track,
                scope_key=scope_key,
                digest=digest,
                content=text,
                slot=slot,
                actor=actor,
                asserted_at=asserted_at,
                recorded_at=now,
            ),
            self._scope_actives(scope_key),
            force=("append" if on_conflict == "append" else
                   "escalate" if on_conflict == "escalate" else None),
        )
        if decision.action == "dedupe" and not dedupe:
            decision = admission.Decision("append", "duplicate_ignored")
        if decision.action == "block":
            event_id = self._event(
                "add_blocked", None, None, actor, now,
                {"track": track, "scope_key": scope_key, "digest": digest,
                 "reason": decision.reason, "detail": dict(decision.detail or {})},
            )
            result = {
                "admitted": False,
                "action": "block",
                "reason": "sensitive_content_refused",
                "pattern": (decision.detail or {}).get("pattern"),
                "hint": "remove the secret (or split it out) before writing to memory",
                "track": track,
            }
            self._record(
                operation="memory.add",
                payload=receipt_payload,
                now=now,
                state="refused",
                client_event_id=client_event_id,
                event_id=event_id,
                canonical=True,
                detail={
                    "reason": "sensitive_content_refused",
                    "pattern": (decision.detail or {}).get("pattern"),
                },
                result=result,
            )
            return result
        if decision.action == "outranked":
            event_id = self._event(
                "add_outranked", decision.existing_id, None, actor, now,
                {"track": track, "scope_key": scope_key, "slot": slot,
                 "digest": digest, "content": text, "reason": decision.reason,
                 "detail": dict(decision.detail or {})},
            )
            result = {
                "admitted": False,
                "action": "outranked",
                "reason": "outranked_by_slot",
                "existing_id": decision.existing_id,
                "slot": slot,
                "detail": dict(decision.detail or {}),
                "hint": "the active entry in this slot has higher authority or newer event time; "
                        "use `mem supersede <id>` if you really must override it",
                "track": track,
            }
            self._record(
                operation="memory.add",
                payload=receipt_payload,
                now=now,
                state="refused",
                client_event_id=client_event_id,
                event_id=event_id,
                canonical=True,
                unit_id=decision.existing_id,
                detail={"reason": "outranked_by_slot", "existing_id": decision.existing_id},
                result=result,
            )
            return result
        if decision.action == "escalate":
            event_id = self._event(
                "conflict_escalated", None, None, actor, now,
                {"track": track, "scope_key": scope_key, "slot": slot, "digest": digest,
                 "content": text, "reason": decision.reason,
                 "existing_id": decision.existing_id, "actor": actor,
                 "asserted_at": asserted_at, "detail": dict(decision.detail or {}),
                 # scope 三元组必须随事件走：resolve 要重建"同 scope"的写入，
                 # 否则 key/project 轨会因为缺 project 被 validate_scope 拒掉。
                 "project": project, "branch": branch, "day": day},
            )
            conflict_id = "conflict-%d" % event_id
            result = {
                "admitted": False,
                "action": "escalate",
                "reason": "conflict_undecidable",
                "conflict_id": conflict_id,
                "existing_id": decision.existing_id,
                "detail": dict(decision.detail or {}),
                "hint": "same authority and same event time with different bodies; "
                        "adjudicate with `mem conflicts` / `mem resolve`",
                "track": track,
            }
            self._record(
                operation="memory.add",
                payload=receipt_payload,
                now=now,
                state="refused",
                client_event_id=client_event_id,
                event_id=event_id,
                canonical=True,
                unit_id=decision.existing_id,
                detail={"reason": "conflict_undecidable", "conflict_id": conflict_id},
                result=result,
            )
            return result
        if decision.action == "supersede":
            payload = {
                **(payload or {}),
                "admission": {"action": "supersede", "existing_id": decision.existing_id,
                              "reason": decision.reason},
            }

        unit_id = _new_id("unit")
        # The new row goes in first: the slot hand-off points the old row's
        # ``superseded_by`` at it, and the foreign key must already resolve.
        self.conn.execute(
            "INSERT INTO units (id, track, project, branch_scope, scope_key, state, slot, "
            "superseded_by, created_at, updated_at, day, origin, origin_key) "
            "VALUES (?,?,?,?,?,'active',?,NULL,?,?,?,?,?)",
            (unit_id, track, project, branch, scope_key, slot, now, now, day, origin, origin_key),
        )
        deprecated: list[str] = []
        if slot is not None:
            deprecated = self._deprecate_slot(scope_key, slot, unit_id, actor, now)
        revision_id = self._insert_revision(unit_id, 1, text, digest, claim_status, now)
        self._index_unit(unit_id, text)
        event_id = self._event(
            "add",
            unit_id,
            revision_id,
            actor,
            now,
            {
                "track": track,
                "project": project,
                "branch": branch,
                "slot": slot,
                "day": day,
                "digest": digest,
                "origin": origin,
                "origin_key": origin_key,
                # 事件时间随 add 事件一起落账：权威/时间两维都必须可回溯，
                # 否则「同一事实的新旧」只能看写入顺序（乱序导入会倒置）。
                "asserted_at": asserted_at,
                **(payload or {}),
            },
        )
        result = {
            "id": unit_id,
            "created": True,
            "deduped": False,
            "changed": True,
            "track": track,
            "project": project,
            "branch": branch,
            "day": day,
            "slot": slot,
            "state": "active",
            "revision": 1,
            "digest": digest,
            "deprecated": deprecated,
        }
        self._record(
            operation="memory.add",
            payload=receipt_payload,
            now=now,
            client_event_id=client_event_id,
            event_id=event_id,
            unit_id=unit_id,
            revision_id=revision_id,
            lexical=True,
            detail={"outcome": "created", "digest": digest, "deprecated": deprecated},
            result=result,
            jobs=[
                {
                    "operation": "project.index",
                    "key": f"project.index:{unit_id}:{revision_id}",
                    "target": unit_id,
                    "detail": {"mode": "indexed"},
                }
            ],
        )
        return result

    def replace(
        self,
        unit_id: str,
        content: str,
        *,
        claim_status: str | None = None,
        actor: str = "cli",
        payload: dict[str, Any] | None = None,
        base_revision: str | int | None = None,
        client_event_id: str | None = None,
    ) -> dict[str, Any]:
        """Append a new revision to an active unit.

        Replacing archived or deprecated content is refused: those states exist so
        a retired fact cannot be edited back into the default recall set through a
        side door.

        ``base_revision`` is the optimistic-concurrency guard: when supplied, a
        mismatch is a :class:`RevisionConflictError` (HTTP 409 at the transport
        boundary) that names the current revision and keeps the losing proposal
        in the event ledger.  ``client_event_id`` adds replay semantics on top.
        """
        client_event_id = receipts.normalize_client_event_id(client_event_id)
        receipt_payload = self._receipt_payload(
            unit_id=unit_id,
            content=content,
            claim_status=claim_status,
            actor=actor,
            base_revision=None if base_revision is None else str(base_revision),
            payload=payload,
        )
        # Take the write lock before reading the revision: otherwise two
        # connections read revision N and both try N+1 (one gets a raw
        # IntegrityError from the unique revision index).
        self._begin_write()
        replayed = self._replay("memory.revise", client_event_id, receipt_payload)
        if replayed is not None:
            return replayed
        row = self._require_unit(unit_id)
        if row.retracted_at:
            raise RetractedRecordError(
                "the record was retracted; revisions are blocked (history remains readable)",
                id=unit_id,
            )
        if row.state != "active":
            raise LedgerRefusedError("unit_not_active", id=unit_id, state=row.state)
        text = canonical_content(content)
        digest = content_digest(text)
        now = utc_now()
        if not self._base_revision_matches(row, base_revision):
            self._revision_conflict(
                unit_id=unit_id,
                row=row,
                base_revision=base_revision,
                text=text,
                digest=digest,
                actor=actor,
                now=now,
                receipt_payload=receipt_payload,
                client_event_id=client_event_id,
            )
        if digest == row.digest:
            result = {
                "id": unit_id,
                "created": False,
                "changed": False,
                "revision": row.revision,
                "digest": digest,
            }
            self._record(
                operation="memory.revise",
                payload=receipt_payload,
                now=now,
                client_event_id=client_event_id,
                unit_id=unit_id,
                revision_id=row.revision_id,
                lexical=True,
                detail={"outcome": "unchanged", "digest": digest},
                result=result,
            )
            return result
        revision_id = self._insert_revision(
            unit_id, row.revision + 1, text, digest, claim_status, now
        )
        self.conn.execute("UPDATE units SET updated_at=? WHERE id=?", (now, unit_id))
        self._index_unit(unit_id, text)
        event_id = self._event(
            "replace",
            unit_id,
            revision_id,
            actor,
            now,
            {"from_revision": row.revision, "to_revision": row.revision + 1, "digest": digest,
             **(payload or {})},
        )
        result = {
            "id": unit_id,
            "created": False,
            "changed": True,
            "revision": row.revision + 1,
            "digest": digest,
        }
        self._record(
            operation="memory.revise",
            payload=receipt_payload,
            now=now,
            client_event_id=client_event_id,
            event_id=event_id,
            unit_id=unit_id,
            revision_id=revision_id,
            lexical=True,
            detail={
                "outcome": "revised",
                "from_revision": row.revision,
                "to_revision": row.revision + 1,
            },
            result=result,
            jobs=[
                {
                    "operation": "project.index",
                    "key": f"project.index:{unit_id}:{revision_id}",
                    "target": unit_id,
                    "detail": {"mode": "indexed"},
                }
            ],
        )
        return result

    def supersede(
        self,
        unit_id: str,
        content: str,
        *,
        slot: str | None = None,
        claim_status: str | None = None,
        actor: str = "cli",
        payload: dict[str, Any] | None = None,
        base_revision: str | int | None = None,
        client_event_id: str | None = None,
    ) -> dict[str, Any]:
        """Write a replacement unit and mark the old one ``deprecated``.

        The old unit keeps its revisions and gains ``superseded_by``; history is
        never rewritten, and ``expand`` still reads the retired content.

        ``base_revision`` guards the old unit's head exactly as ``replace`` does;
        ``client_event_id`` makes the whole hand-off replayable.
        """
        client_event_id = receipts.normalize_client_event_id(client_event_id)
        receipt_payload = self._receipt_payload(
            unit_id=unit_id,
            content=content,
            slot=slot,
            claim_status=claim_status,
            actor=actor,
            base_revision=None if base_revision is None else str(base_revision),
            payload=payload,
        )
        # Same read-then-write rule as replace: without the lock, two
        # supersedes leave two active successors for one slot.
        self._begin_write()
        replayed = self._replay("memory.supersede", client_event_id, receipt_payload)
        if replayed is not None:
            return replayed
        old = self._require_unit(unit_id)
        if old.retracted_at:
            raise RetractedRecordError(
                "the record was retracted; supersede is blocked (history remains readable)",
                id=unit_id,
            )
        if old.state != "active":
            raise LedgerRefusedError("unit_not_active", id=unit_id, state=old.state)
        text = canonical_content(content)
        digest = content_digest(text)
        now = utc_now()
        if not self._base_revision_matches(old, base_revision):
            self._revision_conflict(
                operation="memory.supersede",
                unit_id=unit_id,
                row=old,
                base_revision=base_revision,
                text=text,
                digest=digest,
                actor=actor,
                now=now,
                receipt_payload=receipt_payload,
                client_event_id=client_event_id,
            )
        new_id = _new_id("unit")
        inherited_slot = _clean(slot) if slot is not None else old.slot
        self.conn.execute(
            "INSERT INTO units (id, track, project, branch_scope, scope_key, state, slot, "
            "superseded_by, created_at, updated_at, day, origin, origin_key) "
            "VALUES (?,?,?,?,?,'active',?,NULL,?,?,?,?,NULL)",
            (new_id, old.track, old.project, old.branch, old.scope_key, inherited_slot, now, now,
             old.day, old.origin),
        )
        revision_id = self._insert_revision(new_id, 1, text, digest, claim_status, now)
        self._index_unit(new_id, text)
        self.conn.execute(
            "UPDATE units SET state='deprecated', superseded_by=?, updated_at=? WHERE id=?",
            (new_id, now, unit_id),
        )
        event_id = self._event(
            "supersede",
            new_id,
            revision_id,
            actor,
            now,
            {
                "superseded_unit": unit_id,
                "slot": inherited_slot,
                "digest": digest,
                **(payload or {}),
            },
        )
        result = {
            "id": new_id,
            "superseded": unit_id,
            "created": True,
            "revision": 1,
            "digest": digest,
            "slot": inherited_slot,
        }
        self._record(
            operation="memory.supersede",
            payload=receipt_payload,
            now=now,
            client_event_id=client_event_id,
            event_id=event_id,
            unit_id=new_id,
            revision_id=revision_id,
            lexical=True,
            detail={"superseded_unit": unit_id, "slot": inherited_slot, "digest": digest},
            result=result,
            jobs=[
                {
                    "operation": "project.index",
                    "key": f"project.index:{new_id}:{revision_id}",
                    "target": new_id,
                    "detail": {"mode": "indexed", "superseded_unit": unit_id},
                }
            ],
        )
        return result

    def archive(
        self,
        unit_id: str,
        *,
        actor: str = "cli",
        reason: str | None = None,
        client_event_id: str | None = None,
    ) -> dict[str, Any]:
        """Move a unit to ``archived``: hidden from default recall, readable by id."""
        client_event_id = receipts.normalize_client_event_id(client_event_id)
        receipt_payload = self._receipt_payload(
            unit_id=unit_id, actor=actor, reason=reason
        )
        self._begin_write()
        replayed = self._replay("memory.archive", client_event_id, receipt_payload)
        if replayed is not None:
            return replayed
        row = self._require_unit(unit_id)
        if row.retracted_at:
            raise RetractedRecordError(
                "the record was retracted; archive/restore are blocked (history remains readable)",
                id=unit_id,
            )
        if row.state == "archived":
            result = {"id": unit_id, "state": "archived", "changed": False}
            self._record(
                operation="memory.archive",
                payload=receipt_payload,
                now=utc_now(),
                client_event_id=client_event_id,
                unit_id=unit_id,
                revision_id=row.revision_id,
                lexical=True,
                detail={"outcome": "unchanged"},
                result=result,
            )
            return result
        now = utc_now()
        self.conn.execute(
            "UPDATE units SET state='archived', updated_at=? WHERE id=?", (now, unit_id)
        )
        event_id = self._event(
            "archive", unit_id, None, actor, now, {"from_state": row.state, "reason": reason}
        )
        result = {"id": unit_id, "state": "archived", "changed": True, "from_state": row.state}
        self._record(
            operation="memory.archive",
            payload=receipt_payload,
            now=now,
            client_event_id=client_event_id,
            event_id=event_id,
            unit_id=unit_id,
            revision_id=row.revision_id,
            lexical=True,
            detail={"from_state": row.state, "index": "retained_for_restore"},
            result=result,
        )
        return result

    def retract(
        self,
        unit_id: str,
        *,
        reason: str,
        actor: str = "cli",
        client_event_id: str | None = None,
    ) -> dict[str, Any]:
        """Withdraw a fact from canonical reads without deleting its history.

        The unit is marked ``retracted_at``, removed from both lexical indexes and
        recorded in ``tombstones`` (which carries no original text).  ``expand
        --history`` still reads the revisions; ordinary ``get``/``search``/``list``
        do not.  Repeating the retraction is idempotent by unit id; a client that
        supplies ``client_event_id`` gets the usual replay semantics.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("retract_reason_required")
        client_event_id = receipts.normalize_client_event_id(client_event_id)
        receipt_payload = self._receipt_payload(unit_id=unit_id, reason=reason, actor=actor)
        self._begin_write()
        replayed = self._replay("memory.retract", client_event_id, receipt_payload)
        if replayed is not None:
            return replayed
        row = self._require_unit(unit_id)
        now = utc_now()
        if row.retracted_at:
            result = {
                "id": unit_id,
                "state": "retracted",
                "changed": False,
                "retracted_at": row.retracted_at,
            }
            self._record(
                operation="memory.retract",
                payload=receipt_payload,
                now=now,
                client_event_id=client_event_id,
                unit_id=unit_id,
                revision_id=row.revision_id,
                lexical=True,
                detail={"outcome": "unchanged", "retracted_at": row.retracted_at},
                result=result,
            )
            return result

        receipt_id = receipts.new_receipt_id()
        self.conn.execute(
            "UPDATE units SET state='archived', retracted_at=?, updated_at=? WHERE id=?",
            (now, now, unit_id),
        )
        removed = self._unindex_unit(unit_id)
        event_id = self._event(
            "retract",
            unit_id,
            None,
            actor,
            now,
            {
                "reason": reason,
                "from_state": row.state,
                "tombstone": True,
                "index_removed": removed,
                # No content: a retraction marker must not become a copy of the
                # very text it hides.
            },
        )
        self._write_tombstone(unit_id, "retract", reason, now, receipt_id)
        result = {
            "id": unit_id,
            "state": "retracted",
            "changed": True,
            "from_state": row.state,
            "retracted_at": now,
            "index_removed": removed,
            "history_readable": True,
        }
        self._record(
            operation="memory.retract",
            payload=receipt_payload,
            now=now,
            client_event_id=client_event_id,
            event_id=event_id,
            unit_id=unit_id,
            revision_id=row.revision_id,
            lexical=True,
            detail={"reason": reason, "from_state": row.state, "index_removed": removed},
            result=result,
            jobs=[
                {
                    "operation": "project.unindex",
                    "key": f"project.unindex:{unit_id}:{event_id}",
                    "target": unit_id,
                    "detail": {"mode": "unindexed", **removed},
                }
            ],
            receipt_id=receipt_id,
        )
        return result

    def restore(self, unit_id: str, *, actor: str = "cli",
                reason: str | None = None) -> dict[str, Any]:
        """Bring an archived unit back to ``active`` (the reversible side of archive).

        Revisions are untouched; the event records the previous state and why.
        """
        row = self._require_unit(unit_id)
        if row.retracted_at:
            raise RetractedRecordError(
                "the record was retracted; restore is one-way blocked (history remains readable)",
                id=unit_id,
            )
        if row.state != "archived":
            raise LedgerRefusedError("unit_not_archived", id=unit_id, state=row.state)
        now = utc_now()
        # Restoring an archived slot is an activation, not a row flip: if another
        # unit took the slot while this one was archived, the restored unit wins
        # and the occupant is deprecated (one active per slot, always).
        deprecated: list[str] = []
        if row.slot is not None:
            deprecated = self._deprecate_slot(
                row.scope_key, row.slot, unit_id, actor, now
            )
        self.conn.execute(
            "UPDATE units SET state='active', updated_at=? WHERE id=?", (now, unit_id)
        )
        self._event("restore", unit_id, None, actor, now,
                    {"from_state": row.state, "reason": reason, "deprecated": deprecated})
        return {
            "id": unit_id,
            "state": "active",
            "changed": True,
            "from_state": row.state,
            "deprecated": deprecated,
        }

    # ------------------------------------------------------------- lifecycle
    #
    # B5 (`memory-hygiene-and-consolidation.md` §5): merge / split / erase are the
    # three actions the ledger was missing. The rules implemented here are the
    # mechanical half of that contract:
    #
    # * ``merge`` never rewrites a member. It creates one new unit, deprecates the
    #   members with ``superseded_by``, and writes the **split manifest** (each
    #   member's id/revision/state/slot/digest) into the event itself. ``split``
    #   therefore restores by state, not by re-inserting text.
    # * ``erase`` is the only irreversible action, so it refuses whenever removing
    #   the row would orphan an edge (a successor, an active merge group, an open
    #   conflict) and returns a receipt that counts what is left and names what it
    #   cannot reach (backups, other units' events).

    def _begin_write(self) -> None:
        """Take the write lock before the first read in a read-then-write action.

        ``transaction()`` commits but does not open a transaction; SQLite defers it
        to the first DML. A ``split`` that reads members, waits, and only then writes
        would therefore validate against a snapshot another connection can change
        (measured with two connections, 2026-11-29). ``BEGIN IMMEDIATE`` closes that
        window; inside an existing transaction it is already held.
        """
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")

    def merge(
        self,
        unit_ids: Sequence[str],
        content: str,
        *,
        evidence: str | None = None,
        slot: str | None = None,
        claim_status: str | None = None,
        actor: str = "cli",
    ) -> dict[str, Any]:
        """Merge ≥2 active units in one scope into a new unit, keeping a split manifest."""
        self._begin_write()
        if not str(evidence or "").strip():
            raise ValueError("merge_evidence_required")
        if not isinstance(unit_ids, (list, tuple)):
            raise ValueError("unit_ids_required")
        ids: list[str] = []
        for raw in unit_ids:
            uid = str(raw or "").strip()
            if not uid:
                raise ValueError("unit_ids_required")
            if uid not in ids:
                ids.append(uid)
        if len(ids) < 2:
            raise LedgerRefusedError("merge_needs_two_units", ids=ids)
        rows = [self._require_unit(uid) for uid in ids]
        for row in rows:
            if row.state != "active":
                raise LedgerRefusedError("merge_target_not_active", id=row.id, state=row.state)
        scopes = sorted({row.scope_key for row in rows})
        if len(scopes) != 1:
            # Merging across tracks/projects/days would silently move facts between
            # scopes; that is a relocate decision, not a merge.
            raise LedgerRefusedError("merge_scope_mismatch", scopes=scopes)
        open_conflicts = self.list_conflicts()["open"]
        for row in rows:
            for conflict in open_conflicts:
                if conflict.get("existing_id") == row.id:
                    raise LedgerRefusedError("merge_target_in_open_conflict", id=row.id)
                # An escalation does not always name its holder (the decision carries
                # only the scope), so the slot is the second honest join key.
                if (row.slot and conflict.get("slot") == row.slot
                        and conflict.get("scope_key") == row.scope_key):
                    raise LedgerRefusedError(
                        "merge_target_in_open_conflict", id=row.id, slot=row.slot,
                        conflict_id=conflict.get("conflict_id"),
                    )
            merged_before = self.conn.execute(
                "SELECT 1 FROM events WHERE kind='merge_formed' AND unit_id=? LIMIT 1",
                (row.id,),
            ).fetchone()
            if merged_before:
                # One level of merging is supported (and documented as such). Allow
                # nesting would make split order-dependent; refusing here names the
                # real reason instead of the generic successor error.
                raise LedgerRefusedError(
                    "merge_target_is_merged", id=row.id,
                    hint="split the earlier merge first; nesting is not supported",
                )

        text = canonical_content(content)
        digest = content_digest(text)
        sensitive = admission.matched_sensitive_pattern(text)
        if sensitive:
            # `add` refuses these through admission; merge must not become the back
            # door that writes a secret simply because it arrived as a merge.
            raise LedgerRefusedError(
                "sensitive_content_refused", pattern=sensitive,
                hint="remove the secret before merging",
            )
        now = utc_now()
        merged_id = _new_id("unit")
        first = rows[0]
        duplicate = self.conn.execute(
            _LATEST_REVISION_SQL
            + "WHERE u.scope_key=? AND u.state='active' AND r.digest=? LIMIT 1",
            (first.scope_key, digest),
        ).fetchone()
        if duplicate is not None:
            # A direct INSERT would bypass the add-path dedupe and put two active
            # units with identical text in one scope.
            raise LedgerRefusedError(
                "merge_duplicate_content", existing=duplicate["id"],
                hint="the merged text already exists; merge into that unit instead",
            )
        clean_slot = _clean(slot)
        if clean_slot:
            occupied = [
                row for row in self._scope_actives(first.scope_key)
                if row.slot == clean_slot and row.id not in ids
            ]
            if occupied:
                raise LedgerRefusedError(
                    "slot_occupied", slot=clean_slot, holder=occupied[0].id,
                    hint="merge into that slot only after superseding its holder",
                )
        self.conn.execute(
            "INSERT INTO units (id, track, project, branch_scope, scope_key, state, slot, "
            "superseded_by, created_at, updated_at, day, origin, origin_key) "
            "VALUES (?,?,?,?,?,'active',?,NULL,?,?,?,'cli',NULL)",
            (merged_id, first.track, first.project, first.branch, first.scope_key,
             clean_slot, now, now, first.day),
        )
        revision_id = self._insert_revision(merged_id, 1, text, digest, claim_status, now)
        self._index_unit(merged_id, text)
        members: list[dict[str, Any]] = []
        for row in rows:
            self.conn.execute(
                "UPDATE units SET state='deprecated', superseded_by=?, updated_at=? WHERE id=?",
                (merged_id, now, row.id),
            )
            members.append({
                "id": row.id,
                "revision": row.revision,
                "state": row.state,
                "slot": row.slot,
                "digest": row.digest,
                "superseded_by": row.superseded_by,
                "track": row.track,
                "scope_key": row.scope_key,
            })
        self._event(
            "merge_formed", merged_id, revision_id, actor, now,
            {"merged_unit": merged_id, "members": members, "evidence": evidence,
             "scope_key": first.scope_key, "slot": clean_slot},
        )
        return {
            "id": merged_id,
            "merged_from": [member["id"] for member in members],
            "revision": 1,
            "digest": digest,
            "slot": clean_slot,
        }

    def split(self, merged_id: str, *, reason: str | None = None, actor: str = "cli") -> dict[str, Any]:
        """Undo a merge from its own manifest: members become active, the merge is archived."""
        self._begin_write()
        row = self._require_unit(merged_id)
        uid = row.id
        event = self.conn.execute(
            "SELECT id, payload_json FROM events "
            "WHERE kind='merge_formed' AND unit_id=? ORDER BY id DESC LIMIT 1",
            (uid,),
        ).fetchone()
        if event is None:
            raise LedgerRefusedError("not_a_merged_unit", id=uid)
        if row.state != "active":
            raise LedgerRefusedError("merged_unit_not_active", id=uid, state=row.state)
        payload = json.loads(event["payload_json"] or "{}")
        members = payload.get("members") or []
        if not members:
            raise LedgerRefusedError("split_manifest_empty", id=uid)
        manifest_ids = [str(member.get("id") or "") for member in members]
        if "" in manifest_ids or len(set(manifest_ids)) != len(manifest_ids):
            raise LedgerRefusedError("split_manifest_invalid", id=uid)
        actual = {
            str(row["id"]) for row in self.conn.execute(
                "SELECT id FROM units WHERE superseded_by=?", (uid,)
            )
        }
        if actual != set(manifest_ids):
            # A missing/extra member means the manifest no longer describes reality;
            # restoring a subset would leave a member orphaned under a dead merge.
            raise LedgerRefusedError(
                "split_member_set_mismatch", id=uid,
                manifest=sorted(manifest_ids), actual=sorted(actual),
            )
        # Validate the whole manifest before changing anything: a half-restored merge
        # is worse than a refused split.
        for member in members:
            current = self._require_unit(str(member.get("id") or ""))
            if current.state != "deprecated" or current.superseded_by != uid:
                raise LedgerRefusedError(
                    "member_state_drift", id=current.id, state=current.state,
                    superseded_by=current.superseded_by,
                    hint="a member changed after the merge; resolve that edit first",
                )
            if current.revision != int(member.get("revision") or -1) or \
                    current.digest != member.get("digest"):
                raise LedgerRefusedError(
                    "member_revision_drift", id=current.id,
                    manifest_revision=member.get("revision"), revision=current.revision,
                    hint="the member gained a revision after the merge",
                )
            if member.get("scope_key") and current.scope_key != member["scope_key"]:
                raise LedgerRefusedError("member_scope_drift", id=current.id)
            if member.get("track") and current.track != member["track"]:
                raise LedgerRefusedError("member_track_drift", id=current.id)
        now = utc_now()
        # Restoring a slot that someone took while the merge held it would create two
        # active units in one slot. Refuse before touching anything.
        for member in members:
            current = self._require_unit(str(member["id"]))
            if not current.slot:
                continue
            holders = self.conn.execute(
                "SELECT id FROM units WHERE scope_key=? AND slot=? AND state='active'",
                (current.scope_key, current.slot),
            ).fetchall()
            for holder in holders:
                if str(holder["id"]) not in set(manifest_ids) and str(holder["id"]) != uid:
                    raise LedgerRefusedError(
                        "slot_occupied_after_merge", id=current.id, slot=current.slot,
                        holder=str(holder["id"]),
                    )
        restored: list[str] = []
        for member in members:
            self.conn.execute(
                "UPDATE units SET state=?, superseded_by=?, updated_at=? WHERE id=?",
                (member.get("state") or "active", member.get("superseded_by"), now,
                 member["id"]),
            )
            restored.append(str(member["id"]))
        self.conn.execute(
            "UPDATE units SET state='archived', updated_at=? WHERE id=?", (now, uid)
        )
        self._event(
            "merge_split", uid, None, actor, now,
            {"restored": restored, "reason": reason, "merge_event_id": event["id"]},
        )
        return {"merged": uid, "restored": restored, "archived": True, "changed": True}

    def erase(
        self,
        unit_id: str,
        *,
        reason: str,
        actor: str = "cli",
        client_event_id: str | None = None,
    ) -> dict[str, Any]:
        """Physically remove one unit and its derived rows, returning a receipt.

        Irreversible by design (the design doc calls it the only non-reversible
        action). The receipt is honest about the copies this database cannot reach.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("erase_reason_required")
        client_event_id = receipts.normalize_client_event_id(client_event_id)
        receipt_payload = self._receipt_payload(unit_id=unit_id, reason=reason, actor=actor)
        self._begin_write()
        replayed = self._replay("memory.erase", client_event_id, receipt_payload)
        if replayed is not None:
            return replayed
        row = self._require_unit(unit_id)
        uid = row.id  # the lookup strips whitespace; every later query uses the row's id
        if self.conn.execute(
            "SELECT 1 FROM units WHERE superseded_by=? LIMIT 1", (uid,)
        ).fetchone():
            raise LedgerRefusedError(
                "erase_has_successor", id=uid,
                hint="split or supersede-detach it first; erasing would orphan the chain",
            )
        for event in self.conn.execute(
            "SELECT id, payload_json FROM events WHERE kind='merge_formed' ORDER BY id DESC"
        ):
            payload = json.loads(event["payload_json"] or "{}")
            if not any(str(m.get("id")) == uid for m in payload.get("members") or []):
                continue
            merged_id = str(payload.get("merged_unit") or "")
            merged = self.get_unit(merged_id) if merged_id else None
            if merged is not None and merged.state == "active":
                raise LedgerRefusedError(
                    "erase_merge_member", id=uid, merged_unit=merged_id,
                    hint="split the merge first",
                )
        open_conflicts = {
            item.get("existing_id") for item in self.list_conflicts()["open"]
        }
        if uid in open_conflicts:
            raise LedgerRefusedError("erase_open_conflict", id=uid)

        digests = {
            str(r["digest"]) for r in self.conn.execute(
                "SELECT digest FROM revisions WHERE unit_id=?", (uid,)
            )
        }
        before = {
            "revisions": self._count(
                "SELECT COUNT(*) FROM revisions WHERE unit_id=?", (uid,)
            ),
            "fts_rows": self._count(
                "SELECT COUNT(*) FROM units_fts WHERE unit_id=?", (uid,)
            ),
            "bigram_rows": self._count(
                "SELECT COUNT(*) FROM cjk_bigrams WHERE unit_id=?", (uid,)
            ),
            "events": self._count(
                "SELECT COUNT(*) FROM events WHERE unit_id=?", (uid,)
            ),
        }
        now = utc_now()
        redacted = self._redact_events_for(uid, digests)
        self.conn.execute("DELETE FROM units_fts WHERE unit_id=?", (uid,))
        self.conn.execute("DELETE FROM cjk_bigrams WHERE unit_id=?", (uid,))
        cursor = self.conn.execute("DELETE FROM units WHERE id=?", (uid,))
        if int(cursor.rowcount or 0) != 1:
            raise LedgerRefusedError("erase_incomplete", id=uid, deleted=int(cursor.rowcount or 0))
        remaining = {
            "revisions": self._count(
                "SELECT COUNT(*) FROM revisions WHERE unit_id=?", (uid,)
            ),
            "fts_rows": self._count(
                "SELECT COUNT(*) FROM units_fts WHERE unit_id=?", (uid,)
            ),
            "bigram_rows": self._count(
                "SELECT COUNT(*) FROM cjk_bigrams WHERE unit_id=?", (uid,)
            ),
        }
        if any(int(value) for value in remaining.values()):
            # A residual projection means the receipt would be false; roll back.
            raise LedgerRefusedError("erase_incomplete", id=uid, remaining=remaining)
        receipt_id = _new_id("erase")
        receipt = {
            "receipt_id": receipt_id,
            "id": uid,
            "track": row.track,
            "reason": reason,
            "removed": before,
            "redacted_events": redacted,
            "remaining": remaining,
            # Naming the unreachable copies is part of the contract: a receipt that
            # claims "gone everywhere" when encrypted backups still hold it is a lie.
            "residual_copies": [
                "encrypted off-host backups keep earlier snapshots until rotation",
                "other units' own text is not rewritten (it may quote the same words)",
                "exported markdown corpora outside this database are not touched",
            ],
        }
        self._write_tombstone(uid, "erase", reason, now, receipt_id)
        event_id = self._event("erase", uid, None, actor, now, receipt)
        self._record(
            operation="memory.erase",
            payload=receipt_payload,
            now=now,
            client_event_id=client_event_id,
            event_id=event_id,
            unit_id=uid,
            canonical=True,
            lexical=True,
            detail={
                "reason": reason,
                "removed": before,
                "redacted_events": redacted,
                "residual_copies": receipt["residual_copies"],
            },
            result=receipt,
            jobs=[
                {
                    "operation": "project.unindex",
                    "key": f"project.unindex:{uid}:{event_id}",
                    "target": uid,
                    "detail": {"mode": "erased", "remaining": remaining},
                }
            ],
            receipt_id=receipt_id,
        )
        return receipt

    def tombstones(self) -> list[dict[str, Any]]:
        """Return the durable erasure markers (no original text)."""
        rows = self.conn.execute(
            "SELECT unit_id, operation, reason, created_at, receipt_id "
            "FROM tombstones ORDER BY created_at, unit_id"
        ).fetchall()
        return [
            {
                "unit_id": str(row["unit_id"]),
                "operation": str(row["operation"]),
                "reason": row["reason"],
                "created_at": str(row["created_at"]),
                "receipt_id": row["receipt_id"],
            }
            for row in rows
        ]

    def replay_tombstones(
        self,
        items: Sequence[dict[str, Any]],
        *,
        actor: str = "operator",
        client_event_id: str | None = None,
    ) -> dict[str, Any]:
        """Re-apply an exported erasure list after a backup restore.

        A restore brings back rows that were erased after the backup was taken.
        Replaying the tombstones deletes those rows and their derived indexes
        again; absent ids are counted instead of treated as errors, so the same
        list can be replayed repeatedly.  The tombstone rows themselves are
        kept, so a second restore cannot resurrect the units by re-indexing.
        """
        if not items:
            raise ValueError("tombstones_required")
        client_event_id = receipts.normalize_client_event_id(client_event_id)
        payload = self._receipt_payload(
            actor=actor,
            tombstones=[
                {
                    "unit_id": str(item.get("unit_id") or ""),
                    "operation": str(item.get("operation") or "erase"),
                }
                for item in items
            ],
        )
        self._begin_write()
        replayed = self._replay("memory.erasure.replay", client_event_id, payload)
        if replayed is not None:
            return replayed
        now = utc_now()
        counts = {
            "already_absent": 0,
            "units_removed": 0,
            "fts_rows_removed": 0,
            "bigram_rows_removed": 0,
            "redacted_events": 0,
            "tombstones_added": 0,
        }
        seen: set[str] = set()
        for item in items:
            uid = str(item.get("unit_id") or "").strip()
            if not uid:
                raise ValueError("tombstone_unit_id_required")
            if uid in seen:
                continue
            seen.add(uid)
            operation = str(item.get("operation") or "erase")
            reason = item.get("reason")
            receipt_id = item.get("receipt_id")
            if self.conn.execute(
                "SELECT 1 FROM tombstones WHERE unit_id=?", (uid,)
            ).fetchone() is None:
                self._write_tombstone(uid, operation, reason, now, receipt_id)
                counts["tombstones_added"] += 1
            removed = self._unindex_unit(uid)
            counts["fts_rows_removed"] += int(removed["fts_rows"])
            counts["bigram_rows_removed"] += int(removed["bigram_rows"])
            row = self.get_unit(uid)
            if row is None:
                counts["already_absent"] += 1
                continue
            digests = {
                str(item["digest"])
                for item in self.conn.execute(
                    "SELECT digest FROM revisions WHERE unit_id=?", (uid,)
                )
            }
            counts["redacted_events"] += self._redact_events_for(uid, digests)
            self.conn.execute("DELETE FROM units WHERE id=?", (uid,))
            counts["units_removed"] += 1
        event_id = self._event("erasure_replay", None, None, actor, now, counts)
        result = {"replayed": len(seen), **counts}
        self._record(
            operation="memory.erasure.replay",
            payload=payload,
            now=now,
            client_event_id=client_event_id,
            event_id=event_id,
            canonical=True,
            lexical=True,
            detail=counts,
            result=result,
        )
        return result

    def _redact_events_for(self, unit_id: str, digests: set[str]) -> int:
        """Blank the text-bearing fields of every event that quotes one unit.

        Whole-payload replacement was wrong in two ways (2026-11-29): it dropped the
        ``conflict_id`` from a ``conflict_resolved`` event, which re-opened the
        conflict, and it never touched ``conflict_escalated`` events (they carry
        ``unit_id=NULL``), so their ``content`` could be resolved back into a new
        unit. So: keep the structure, blank only ``content``/``excerpt``/``text``,
        and join escalations by digest or by ``existing_id``.
        """
        redacted = 0
        rows = list(self.conn.execute(
            "SELECT id, kind, unit_id, payload_json FROM events "
            "WHERE unit_id=? OR kind='conflict_escalated'",
            (unit_id,),
        ))
        for event in rows:
            try:
                payload = json.loads(event["payload_json"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            quotes = event["kind"] == "conflict_escalated" and (
                str(payload.get("existing_id") or "") == unit_id
                or str(payload.get("digest") or "") in digests
            )
            if event["unit_id"] != unit_id and not quotes:
                continue
            changed = False
            for key in ("content", "excerpt", "text"):
                if payload.get(key):
                    payload[key] = "[erased]"
                    changed = True
            if changed:
                self.conn.execute(
                    "UPDATE events SET payload_json=? WHERE id=?",
                    (json.dumps(payload, ensure_ascii=False, sort_keys=True), event["id"]),
                )
                redacted += 1
        return redacted

    # ------------------------------------------------------------------- reads

    def list_units(
        self,
        *,
        track: str | None = None,
        project: str | Sequence[str] | None = None,
        state: str = "active",
        branch: str | None = None,
        day: str | None = None,
        limit: int | None = 50,
        offset: int = 0,
        newest_first: bool = False,
    ) -> list[LedgerRow]:
        """List units with their current revision, newest last.

        ``state='all'`` is the only wildcard; a missing ledger is not a wildcard,
        and callers get :class:`LedgerUnavailableError` before reaching this method.
        """
        if state not in (*STATES, "retracted", "all"):
            raise ValueError("unknown_state")
        if track is not None and track not in TRACKS:
            raise ValueError("unknown_track")
        sql = _LATEST_REVISION_SQL + "WHERE 1=1"
        params: list[Any] = []
        if state == "retracted":
            sql += " AND u.retracted_at IS NOT NULL"
        elif state != "all":
            sql += " AND u.state=? AND u.retracted_at IS NULL"
            params.append(state)
        if track is not None:
            sql += " AND u.track=?"
            params.append(track)
        if project is not None:
            wanted_projects = [project] if isinstance(project, str) else list(project)
            marks = ",".join("?" for _ in wanted_projects)
            sql += f" AND u.project IN ({marks})"
            params.extend(wanted_projects)
        if branch is not None:
            # A unit with no branch scope is visible in every branch; otherwise the
            # requested branches must intersect the unit's set. Matched with
            # `instr` on a delimited copy so `main` cannot match `main-old`.
            wanted = [part.strip() for part in str(branch).split(",") if part.strip()]
            if not wanted:
                raise ValueError("invalid_branch")
            clause = " OR ".join(
                "(u.branch_scope IS NULL OR instr(',' || u.branch_scope || ',', ?) > 0)"
                for _ in wanted
            )
            sql += f" AND ({clause})"
            params.extend(f",{part}," for part in wanted)
        if day is not None:
            sql += " AND u.day=?"
            params.append(day)
        order = "DESC" if newest_first else "ASC"
        sql += f" ORDER BY u.created_at {order}, u.id {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([max(0, limit), max(0, offset)])
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [LedgerRow.from_row(row) for row in rows]

    def expand(self, unit_id: str, *, allow_retracted: bool = False) -> dict[str, Any]:
        """Return one unit with its full history: revisions, lifecycle and events.

        A retracted unit is only readable through this history face.  The default
        refusal is the canonical-read block; ``allow_retracted=True`` is what
        ``mem expand --history`` passes.
        """
        row = self._require_unit(unit_id)
        if row.retracted_at and not allow_retracted:
            raise RetractedRecordError(
                "the record was retracted; canonical reads are blocked "
                "(use the history face to inspect it)",
                id=unit_id,
                retracted_at=row.retracted_at,
            )
        revisions = self.conn.execute(
            "SELECT revision_id, revision, digest, claim_status, created_at, content "
            "FROM revisions WHERE unit_id=? ORDER BY revision ASC",
            (unit_id,),
        ).fetchall()
        events = self.conn.execute(
            "SELECT id, kind, unit_id, revision_id, actor, at, payload_json "
            "FROM events WHERE unit_id=? ORDER BY id ASC",
            (unit_id,),
        ).fetchall()
        return {
            "unit": {
                key: getattr(row, key)
                for key in (
                    "id",
                    "track",
                    "project",
                    "branch",
                    "scope_key",
                    "state",
                    "slot",
                    "superseded_by",
                    "created_at",
                    "updated_at",
                    "day",
                    "origin",
                    "origin_key",
                    "retracted_at",
                )
            },
            "lifecycle": "retracted" if row.retracted_at else row.state,
            "content": row.content,
            "current_revision": row.revision,
            "revisions": [
                {
                    "revision_id": item["revision_id"],
                    "revision": item["revision"],
                    "digest": item["digest"],
                    "claim_status": item["claim_status"],
                    "created_at": item["created_at"],
                    "content": item["content"],
                }
                for item in revisions
            ],
            "events": [
                {
                    "id": item["id"],
                    "kind": item["kind"],
                    "revision_id": item["revision_id"],
                    "actor": item["actor"],
                    "at": item["at"],
                    "payload": json.loads(item["payload_json"] or "{}"),
                }
                for item in events
            ],
        }

    def status(self, *, project: str | None = None) -> dict[str, Any]:
        """Return counts per track/state plus index and ledger size.

        ``active_by_track`` / ``latest_by_track`` / ``bytes_by_track`` exist for the
        read-only seams (``GET /os-seams/memory``): before 2026-11-17 they counted the
        markdown corpus, which freezes the moment the ledger becomes the source. The
        three projections must therefore come from here — one producer, one call —
        rather than being recomputed by each consumer (that is how two parsers of the
        same fact start to drift).

        ``project`` scopes **only the project-scoped tracks** (``key`` / ``project``)
        to that project hash; ``memory`` / ``user`` / ``daily`` stay ledger-wide,
        because they are not "whose project" facts — a scoped ``daily=0`` would say
        "you wrote nothing today" when the real reason is that daily rows carry no
        project. ``scoped`` reports whether the key/project tracks were narrowed.
        Ledger-wide sizes (``bytes``/``revisions``/``events``) are always global.
        """
        scoped = project is not None
        per_track_sql = {
            "by_track": "SELECT track, COUNT(*) AS count FROM units WHERE {where} GROUP BY track",
            "by_state": "SELECT CASE WHEN retracted_at IS NOT NULL THEN 'retracted' ELSE state END "
                        "AS state, COUNT(*) AS count FROM units WHERE {where} GROUP BY state",
            "active_by_track": "SELECT track, COUNT(*) AS count FROM units "
                               "WHERE state='active' AND {where} GROUP BY track",
            "latest_by_track": "SELECT track, MAX(updated_at) AS latest FROM units "
                               "WHERE state='active' AND {where} GROUP BY track",
        }
        maps: dict[str, dict[str, Any]] = {}
        for name, sql in per_track_sql.items():
            maps[name] = {
                str(row[0] if name == "by_state" else row["track"]):
                    row["latest"] if name == "latest_by_track" else int(row["count"])
                for row in self.conn.execute(sql.format(where="1=1"))
            }
        bytes_by_track = {
            str(row["track"]): int(row["bytes"] or 0)
            for row in self.conn.execute(
                "SELECT u.track AS track, COALESCE(SUM(LENGTH(CAST(r.content AS BLOB))), 0) AS bytes "
                "FROM units u JOIN revisions r ON r.unit_id = u.id "
                "AND r.revision = (SELECT MAX(r2.revision) FROM revisions r2 WHERE r2.unit_id = u.id) "
                "WHERE u.state='active' GROUP BY u.track"
            )
        }
        if scoped:
            # Replace only the project-scoped tracks; everything else keeps its
            # ledger-wide value (see the docstring: two scopes in one payload would
            # otherwise mean two different questions wearing one shape).
            for name, sql in per_track_sql.items():
                if name == "by_state":
                    continue
                narrowed = {
                    str(row["track"]):
                        row["latest"] if name == "latest_by_track" else int(row["count"])
                    for row in self.conn.execute(
                        sql.format(where="project=? AND track IN ('key','project')"), (project,)
                    )
                }
                for track in ("key", "project"):
                    if track in narrowed:
                        maps[name][track] = narrowed[track]
                    else:
                        maps[name].pop(track, None)
            narrowed_bytes = {
                str(row["track"]): int(row["bytes"] or 0)
                for row in self.conn.execute(
                    "SELECT u.track AS track, COALESCE(SUM(LENGTH(CAST(r.content AS BLOB))), 0) AS bytes "
                    "FROM units u JOIN revisions r ON r.unit_id = u.id "
                    "AND r.revision = (SELECT MAX(r2.revision) FROM revisions r2 WHERE r2.unit_id = u.id) "
                    "WHERE u.state='active' AND u.project=? AND u.track IN ('key','project') "
                    "GROUP BY u.track",
                    (project,),
                )
            }
            for track in ("key", "project"):
                if track in narrowed_bytes:
                    bytes_by_track[track] = narrowed_bytes[track]
                else:
                    bytes_by_track.pop(track, None)
        by_track = maps["by_track"]
        page_count = self.conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = self.conn.execute("PRAGMA page_size").fetchone()[0]
        return {
            "units": sum(by_track.values()),
            "scoped": scoped,
            "scoped_tracks": ["key", "project"] if scoped else [],
            "by_track": by_track,
            "by_state": maps["by_state"],
            "active_by_track": maps["active_by_track"],
            "latest_by_track": maps["latest_by_track"],
            "bytes_by_track": bytes_by_track,
            "revisions": int(self.conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]),
            "events": int(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]),
            "events_last_id": self._last_event_id(),
            "fts_rows": self._count("SELECT COUNT(*) FROM units_fts"),
            "bigram_rows": self._count("SELECT COUNT(*) FROM cjk_bigrams"),
            "bytes": int(page_count) * int(page_size),
            "retracted": self._count(
                "SELECT COUNT(*) FROM units WHERE retracted_at IS NOT NULL"
            ),
            "receipts": receipts.receipt_counts(self.conn),
            "outbox": receipts.outbox_counts(self.conn),
        }

    def find_by_origin_key(self, origin_key: str) -> LedgerRow | None:
        """Return the unit registered under an import key, or ``None``."""
        return self._by_origin_key(origin_key)

    def get_unit(self, unit_id: str) -> LedgerRow | None:
        """Return one unit row, or ``None`` when it does not exist."""
        row = self.conn.execute(_LATEST_REVISION_SQL + "WHERE u.id=?", (unit_id,)).fetchone()
        return None if row is None else LedgerRow.from_row(row)

    # ------------------------------------------------------------------ search

    def search(
        self,
        query: str,
        *,
        track: str | None = None,
        project: str | Sequence[str] | None = None,
        limit: int = 10,
        include_archived: bool = False,
    ) -> dict[str, Any]:
        """Substring search over unit text, accelerated by the derived indexes.

        Indexes only narrow *which* units are loaded; the substring check in Python
        stays authoritative, so recall can never be worse than a full scan. Each
        term picks a path: trigram at >= 3 characters, CJK bigrams at exactly 2,
        and a scan for anything the indexes cannot represent. ``meta`` names the
        path per term, so "no matches" is distinguishable from "index not built".
        """
        if not isinstance(query, str):
            raise ValueError("query_must_be_text")
        query = query.strip()
        if not query:
            raise ValueError("empty_query")
        if len(query) > 500:
            raise ValueError("query_too_long")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_RESULTS:
            raise ValueError("invalid_limit")
        if track is not None and track not in TRACKS:
            raise ValueError("unknown_track")

        raw_terms = [term for term in query.split() if term]
        terms = [_casefold(term) for term in raw_terms]
        # A term whose casefold changes its length cannot be served by the index:
        # the index stores the raw text, while queries are casefolded ('ß' -> 'ss',
        # 'ﬁ' -> 'fi'). Route those to the scan; the Python filter applies the same
        # casefold, so recall stays authoritative without a reindex.
        lossy = {term for term, raw in zip(terms, raw_terms) if len(term) != len(raw)}
        paths = {term: ("scan" if term in lossy else _term_path(term)) for term in terms}
        usable = {"trigram": self._fts_has_rows(), "bigram": self._count(
            "SELECT COUNT(*) FROM cjk_bigrams"
        ) > 0}
        meta: dict[str, Any] = {
            "query": query,
            "terms": terms,
            "paths": paths,
            "usable": usable,
            "mode": "scan",
            "candidates": None,
        }

        indexed_terms = [term for term in terms if paths[term] == "trigram" and usable["trigram"]]
        bigram_terms = [term for term in terms if paths[term] == "bigram" and usable["bigram"]]
        uncovered = [
            term
            for term in terms
            if paths[term] == "scan"
            or (paths[term] == "trigram" and not usable["trigram"])
            or (paths[term] == "bigram" and not usable["bigram"])
        ]
        candidates: set[str] | None = None
        if indexed_terms or bigram_terms:
            try:
                if indexed_terms:
                    candidates = self._fts_candidates(indexed_terms)
                if bigram_terms:
                    found = self._bigram_candidates(bigram_terms)
                    candidates = found if candidates is None else candidates & found
                meta["mode"] = "index+filter"
                meta["candidates"] = None if candidates is None else len(candidates)
            except sqlite3.Error as exc:  # unusable index -> scan, never lose recall
                meta["index_error"] = str(exc)
                candidates = None
        meta["scan_terms"] = uncovered or None
        if candidates is not None and not candidates and uncovered:
            # An empty candidate set is only "no match" when every term was
            # representable. If some term could not be indexed at all, the empty
            # set is **lossy-index evidence** and the answer would be wrong:
            # measured on the live ledger 2026-12-05, '（约 3 分钟）' existed in an
            # active unit while the 2-character term '（约' was routed to the CJK
            # bigram index (which can never contain a bracket) and the early return
            # answered []. Fall back to the scan in that case; when every term is
            # representable, keep the cheap empty answer.
            meta["index_empty"] = True
            meta["mode"] = "scan"
            candidates = None

        sql = _LATEST_REVISION_SQL + "WHERE 1=1"
        params: list[Any] = []
        # A retracted unit is not a normal hit even when the caller asks for
        # archived rows: it is hidden because its fact was withdrawn, not because
        # it was retired.
        sql += " AND u.retracted_at IS NULL"
        if not include_archived:
            sql += " AND u.state != 'archived'"
        if track is not None:
            sql += " AND u.track=?"
            params.append(track)
        if project is not None:
            wanted_projects = [project] if isinstance(project, str) else list(project)
            marks = ",".join("?" for _ in wanted_projects)
            sql += f" AND u.project IN ({marks})"
            params.extend(wanted_projects)
        if candidates is not None:
            marks = ",".join("?" for _ in candidates)
            sql += f" AND u.id IN ({marks})"
            params.extend(sorted(candidates))
        rows = self.conn.execute(sql, tuple(params)).fetchall()

        scored: list[tuple[float, LedgerRow, str]] = []
        for row in rows:
            unit = LedgerRow.from_row(row)
            text = _casefold(searchable_text(unit.content))
            occurrences = 0
            matched = 0
            for term in terms:
                hits = text.count(term)
                if hits:
                    matched += 1
                    occurrences += hits
            if matched != len(terms):
                continue
            score = round(matched + min(0.999, occurrences / 1000.0), 3)
            scored.append((score, unit, text))
        scored.sort(key=lambda item: (-item[0], item[1].created_at, item[1].id))
        results = []
        for score, unit, text in scored[:limit]:
            results.append(
                {
                    "id": unit.id,
                    "track": unit.track,
                    "project": unit.project,
                    "state": unit.state,
                    "revision": unit.revision,
                    "score": score,
                    "snippet": _snippet(text, terms[0]),
                }
            )
        return {"results": results, "meta": {**meta, "hits": len(scored)}}

    def rebuild_index(self) -> dict[str, Any]:
        """Rebuild the derived search structures from ``revisions``."""
        rows = self.conn.execute(
            _LATEST_REVISION_SQL + "WHERE u.retracted_at IS NULL"
        ).fetchall()
        self.conn.execute("DELETE FROM units_fts")
        self.conn.execute("DELETE FROM cjk_bigrams")
        for row in rows:
            self._index_unit(str(row["id"]), str(row["content"]))
        self.conn.execute("INSERT INTO units_fts(units_fts) VALUES('optimize')")
        return {
            "units": len(rows),
            "fts_rows": self._count("SELECT COUNT(*) FROM units_fts"),
            "bigram_rows": self._count("SELECT COUNT(*) FROM cjk_bigrams"),
        }

    # ---------------------------------------------------------------- internals

    def _require_unit(self, unit_id: str) -> LedgerRow:
        """Return the unit or refuse: an unknown id is a real negative, not "empty"."""
        if not isinstance(unit_id, str) or not unit_id.strip():
            raise ValueError("id_required")
        row = self.get_unit(unit_id.strip())
        if row is None:
            raise LedgerRefusedError("unit_not_found", id=unit_id)
        return row

    def _by_origin_key(self, origin_key: str) -> LedgerRow | None:
        """Return the unit registered under an import key."""
        row = self.conn.execute(
            _LATEST_REVISION_SQL + "WHERE u.origin_key=?", (origin_key,)
        ).fetchone()
        return None if row is None else LedgerRow.from_row(row)

    def _find_active_duplicate(self, scope_key: str, digest: str) -> LedgerRow | None:
        """Return an active unit with this exact content in this scope."""
        row = self.conn.execute(
            _LATEST_REVISION_SQL
            + "WHERE u.scope_key=? AND u.state='active' AND r.digest=? "
            "ORDER BY u.created_at ASC, u.id ASC LIMIT 1",
            (scope_key, digest),
        ).fetchone()
        return None if row is None else LedgerRow.from_row(row)

    def _update_existing(
        self,
        existing: LedgerRow,
        text: str,
        digest: str,
        claim_status: str | None,
        actor: str,
        now: str,
        payload: dict[str, Any] | None,
        *,
        client_event_id: str | None = None,
        receipt_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append a revision to an origin-keyed unit when its source text changed."""
        if digest == existing.digest:
            result = {
                "id": existing.id,
                "created": False,
                "deduped": True,
                "changed": False,
                "track": existing.track,
                "project": existing.project,
                "branch": existing.branch,
                "day": existing.day,
                "slot": existing.slot,
                "state": existing.state,
                "revision": existing.revision,
            }
            self._record(
                operation="memory.add",
                payload=receipt_payload or {},
                now=now,
                client_event_id=client_event_id,
                unit_id=existing.id,
                revision_id=existing.revision_id,
                lexical=True,
                detail={"outcome": "origin_key_unchanged", "digest": digest},
                result=result,
            )
            return result
        revision_id = self._insert_revision(
            existing.id, existing.revision + 1, text, digest, claim_status, now
        )
        self.conn.execute("UPDATE units SET updated_at=? WHERE id=?", (now, existing.id))
        self._index_unit(existing.id, text)
        event_id = self._event(
            "import_update",
            existing.id,
            revision_id,
            actor,
            now,
            {"from_revision": existing.revision, "to_revision": existing.revision + 1,
             "digest": digest, **(payload or {})},
        )
        result = {
            "id": existing.id,
            "created": False,
            "deduped": False,
            "changed": True,
            "track": existing.track,
            "project": existing.project,
            "branch": existing.branch,
            "day": existing.day,
            "slot": existing.slot,
            "state": existing.state,
            "revision": existing.revision + 1,
            "digest": digest,
        }
        self._record(
            operation="memory.add",
            payload=receipt_payload or {},
            now=now,
            client_event_id=client_event_id,
            event_id=event_id,
            unit_id=existing.id,
            revision_id=revision_id,
            lexical=True,
            detail={"outcome": "origin_key_revised", "digest": digest},
            result=result,
            jobs=[
                {
                    "operation": "project.index",
                    "key": f"project.index:{existing.id}:{revision_id}",
                    "target": existing.id,
                    "detail": {"mode": "indexed"},
                }
            ],
        )
        return result

    def _deprecate_slot(
        self, scope_key: str, slot: str, keep_id: str, actor: str, now: str
    ) -> list[str]:
        """Deprecate every other active unit in this slot; return their ids."""
        rows = self.conn.execute(
            "SELECT id FROM units WHERE scope_key=? AND slot=? AND state='active' AND id != ?",
            (scope_key, slot, keep_id),
        ).fetchall()
        deprecated = [str(row["id"]) for row in rows]
        for unit_id in deprecated:
            self.conn.execute(
                "UPDATE units SET state='deprecated', superseded_by=?, updated_at=? WHERE id=?",
                (keep_id, now, unit_id),
            )
            self._event(
                "slot_supersede",
                unit_id,
                None,
                actor,
                now,
                {"slot": slot, "replaced_by": keep_id},
            )
        return deprecated

    # --------------------------------------------------- admission / conflicts

    def _scope_actives(self, scope_key: str) -> list[admission.Existing]:
        """Active units in one scope, shaped for :func:`admission.decide`."""
        rows = self.conn.execute(
            _LATEST_REVISION_SQL + "WHERE u.scope_key=? AND u.state='active' "
            "ORDER BY u.created_at ASC, u.id ASC",
            (scope_key,),
        ).fetchall()
        out: list[admission.Existing] = []
        for row in rows:
            unit = LedgerRow.from_row(row)
            actor, asserted_at = self._unit_provenance(unit.id)
            out.append(
                admission.Existing(
                    id=unit.id,
                    digest=unit.digest,
                    slot=unit.slot,
                    actor=actor,
                    # 事件时间缺失时退化为落库时间（import 的老条目就是这种情况；
                    # 它们 rank=0，不会因此压掉任何东西）。
                    asserted_at=asserted_at or unit.created_at,
                    recorded_at=unit.created_at,
                )
            )
        return out

    def _unit_provenance(self, unit_id: str) -> tuple[str, str | None]:
        """``(actor, asserted_at)`` for one unit, read from the append-only events.

        ``units`` deliberately carries no actor/asserted_at columns: authority and
        event time are **provenance**, and provenance belongs in the ledger, not in a
        mutable row (renaming an actor or re-dating a fact must not rewrite history).
        Missing/legacy rows read as ``("import", None)`` — rank 0 means they cannot
        outrank anything, which is the conservative direction.
        """
        row = self.conn.execute(
            "SELECT actor, payload_json FROM events WHERE unit_id=? "
            "AND kind IN ('add','import_add','merge_formed') ORDER BY id ASC LIMIT 1",
            (unit_id,),
        ).fetchone()
        if row is None:
            return ("import", None)
        payload = json.loads(row["payload_json"] or "{}")
        asserted = payload.get("asserted_at")
        return (str(row["actor"]), str(asserted) if asserted else None)

    def list_conflicts(self) -> dict[str, Any]:
        """Open conflict escalations plus a short audit tail of resolved ones.

        The queue is derived from the append-only ``events`` table — no extra table,
        no second source of truth: an escalation is open iff no ``conflict_resolved``
        event names it.
        """
        rows = self.conn.execute(
            "SELECT id, kind, at, actor, payload_json FROM events "
            "WHERE kind IN ('conflict_escalated','conflict_resolved') ORDER BY id ASC"
        ).fetchall()
        resolved: dict[str, dict[str, Any]] = {}
        open_rows: list[dict[str, Any]] = []
        for row in rows:
            payload = json.loads(row["payload_json"] or "{}")
            if row["kind"] == "conflict_resolved":
                key = str(payload.get("conflict_id") or "")
                if key:
                    resolved[key] = {"at": row["at"], **payload}
                continue
            open_rows.append(
                {
                    "conflict_id": f"conflict-{row['id']}",
                    "at": row["at"],
                    "actor": row["actor"],
                    "track": payload.get("track"),
                    "scope_key": payload.get("scope_key"),
                    "slot": payload.get("slot"),
                    "digest": payload.get("digest"),
                    "existing_id": payload.get("existing_id"),
                    "reason": payload.get("reason"),
                    "excerpt": _excerpt(str(payload.get("content") or ""), 200),
                }
            )
        open_items = [item for item in open_rows if item["conflict_id"] not in resolved]
        resolved_items = [
            {**item, "resolution": resolved[item["conflict_id"]]}
            for item in open_rows
            if item["conflict_id"] in resolved
        ]
        return {"open": open_items, "resolved": resolved_items[-20:]}

    def resolve_conflict(
        self,
        conflict_id: str,
        action: str,
        *,
        actor: str = "owner",
        note: str | None = None,
    ) -> dict[str, Any]:
        """Adjudicate one escalated conflict.

        Args:
            conflict_id: ``conflict-<events.id>`` as listed by :meth:`list_conflicts`.
            action: ``replace`` (new text wins the slot), ``drop`` (keep the existing
                entry, discard the proposed text) or ``keep_both`` (append the new
                text without taking the slot).
            actor: who adjudicated (recorded on the ``conflict_resolved`` event).
            note: free-form reason for the audit trail.

        Returns:
            A JSON-ready dict; ``written`` is the unit id when text was kept.
        """
        if action not in ("replace", "drop", "keep_both"):
            raise ValueError("unknown_resolution")
        if not str(conflict_id).startswith("conflict-"):
            raise LedgerRefusedError("conflict_not_found", conflict_id=conflict_id)
        try:
            event_id = int(str(conflict_id).split("-", 1)[1])
        except ValueError as exc:  # pragma: no cover - defensive
            raise LedgerRefusedError("conflict_not_found", conflict_id=conflict_id) from exc
        row = self.conn.execute(
            "SELECT id, payload_json FROM events WHERE id=? AND kind='conflict_escalated'",
            (event_id,),
        ).fetchone()
        if row is None:
            raise LedgerRefusedError("conflict_not_found", conflict_id=conflict_id)
        payload = json.loads(row["payload_json"] or "{}")
        already = self.conn.execute(
            "SELECT id FROM events WHERE kind='conflict_resolved' AND payload_json LIKE ?",
            (f'%"conflict_id": "{conflict_id}"%',),
        ).fetchone()
        now = utc_now()
        if already is not None:
            return {"conflict_id": conflict_id, "resolved": True, "changed": False}

        written: str | None = None
        if action in ("replace", "keep_both"):
            content = str(payload.get("content") or "")
            if content.strip() == "":
                raise LedgerRefusedError("conflict_payload_empty", conflict_id=conflict_id)
            result = self.add(
                str(payload.get("track") or "key"),
                content,
                project=payload.get("project"),
                branch=payload.get("branch"),
                day=payload.get("day"),
                slot=(payload.get("slot") if action == "replace" else None),
                origin="cli",
                actor=actor,
                on_conflict="append",
            )
            written = str(result.get("id") or "") or None
        self._event(
            "conflict_resolved",
            written,
            None,
            actor,
            now,
            {"conflict_id": conflict_id, "action": action, "note": note,
             "existing_id": payload.get("existing_id"), "written": written},
        )
        return {
            "conflict_id": conflict_id,
            "resolved": True,
            "changed": True,
            "action": action,
            "written": written,
            "existing_id": payload.get("existing_id"),
        }

    def deprecate_for_import(
        self, unit_id: str, superseded_by: str, actor: str, payload: dict[str, Any] | None = None
    ) -> bool:
        """Mark an imported unit deprecated (used for ``[supersedes:]``/``[deprecated]``).

        Returns:
            ``True`` when the row changed, ``False`` when it was already retired.
        """
        row = self.get_unit(unit_id)
        if row is None:
            return False
        if row.state == "deprecated" and row.superseded_by is not None:
            return False
        now = utc_now()
        self.conn.execute(
            "UPDATE units SET state='deprecated', superseded_by=?, updated_at=? WHERE id=?",
            (superseded_by, now, unit_id),
        )
        self._event("import_deprecate", unit_id, None, actor, now,
                    {"superseded_by": superseded_by, **(payload or {})})
        return True

    def mark_import_state(
        self, unit_id: str, *, state: str, superseded_by: str | None, actor: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Set an imported unit's lifecycle state without inventing a revision."""
        if state not in STATES:
            raise ValueError("unknown_state")
        now = utc_now()
        self.conn.execute(
            "UPDATE units SET state=?, superseded_by=?, updated_at=? WHERE id=?",
            (state, superseded_by, now, unit_id),
        )
        self._event("import_state", unit_id, None, actor, now,
                    {"state": state, "superseded_by": superseded_by, **(payload or {})})

    def _insert_revision(
        self,
        unit_id: str,
        revision: int,
        content: str,
        digest: str,
        claim_status: str | None,
        now: str,
    ) -> str:
        """Append one revision row and return its id."""
        revision_id = _new_id("rev")
        self.conn.execute(
            "INSERT INTO revisions (revision_id, unit_id, revision, content, digest, "
            "claim_status, created_at) VALUES (?,?,?,?,?,?,?)",
            (revision_id, unit_id, revision, content, digest, claim_status, now),
        )
        return revision_id

    def _event(
        self,
        kind: str,
        unit_id: str | None,
        revision_id: str | None,
        actor: str,
        at: str,
        payload: dict[str, Any] | None,
    ) -> int:
        """Append one event and return its rowid (stable, used as ``conflict-<id>``)."""
        cursor = self.conn.execute(
            "INSERT INTO events (kind, unit_id, revision_id, actor, at, payload_json) "
            "VALUES (?,?,?,?,?,?)",
            (kind, unit_id, revision_id, actor, at,
             json.dumps(payload or {}, ensure_ascii=False, sort_keys=True, default=str)),
        )
        return int(cursor.lastrowid or 0)

    def _index_unit(self, unit_id: str, content: str) -> None:
        """Insert (or refresh) the search rows for one unit."""
        text = searchable_text(content)
        rowid = fts_rowid(unit_id)
        self.conn.execute("DELETE FROM units_fts WHERE rowid=?", (rowid,))
        self.conn.execute(
            "INSERT INTO units_fts (rowid, unit_id, text) VALUES (?,?,?)", (rowid, unit_id, text)
        )
        self.conn.execute("DELETE FROM cjk_bigrams WHERE unit_id=?", (unit_id,))
        terms = _cjk_bigrams(text)
        if terms:
            self.conn.executemany(
                "INSERT OR IGNORE INTO cjk_bigrams (term, unit_id) VALUES (?,?)",
                [(term, unit_id) for term in sorted(terms)],
            )

    def _unindex_unit(self, unit_id: str) -> dict[str, int]:
        """Remove a unit from both lexical indexes; return the rows removed."""
        fts_before = self._count(
            "SELECT COUNT(*) FROM units_fts WHERE rowid=?", (fts_rowid(unit_id),)
        )
        bigrams_before = self._count(
            "SELECT COUNT(*) FROM cjk_bigrams WHERE unit_id=?", (unit_id,)
        )
        self.conn.execute("DELETE FROM units_fts WHERE rowid=?", (fts_rowid(unit_id),))
        self.conn.execute("DELETE FROM cjk_bigrams WHERE unit_id=?", (unit_id,))
        return {"fts_rows": fts_before, "bigram_rows": bigrams_before}

    def _write_tombstone(
        self,
        unit_id: str,
        operation: str,
        reason: str | None,
        now: str,
        receipt_id: str | None,
    ) -> None:
        """Insert or refresh the tombstone for one unit (no original text)."""
        self.conn.execute(
            "INSERT INTO tombstones (unit_id, operation, reason, created_at, receipt_id) "
            "VALUES (?,?,?,?,?) ON CONFLICT(unit_id) DO UPDATE SET "
            "operation=excluded.operation, reason=excluded.reason, "
            "created_at=excluded.created_at, receipt_id=excluded.receipt_id",
            (unit_id, operation, reason, now, receipt_id),
        )

    def _fts_has_rows(self) -> bool:
        """Whether the trigram index holds anything (existence, not count)."""
        return _has_any(self.conn, "SELECT 1 FROM units_fts LIMIT 1")

    def _fts_candidates(self, terms: Iterable[str]) -> set[str]:
        """Units matching every quoted term via the trigram index."""
        query = " AND ".join('"' + term.replace('"', '""') + '"' for term in terms)
        rows = self.conn.execute(
            "SELECT unit_id FROM units_fts WHERE units_fts MATCH ?", (query,)
        ).fetchall()
        return {str(row[0]) for row in rows}

    def _bigram_candidates(self, terms: Iterable[str]) -> set[str]:
        """Units matching every 2-character CJK term via the bigram index."""
        candidates: set[str] | None = None
        for term in terms:
            rows = {
                str(row[0])
                for row in self.conn.execute(
                    "SELECT unit_id FROM cjk_bigrams WHERE term=?", (term,)
                )
            }
            candidates = rows if candidates is None else candidates & rows
        return candidates or set()

    def _last_event_id(self) -> int:
        """Return the newest event id (0 when the ledger has no events)."""
        row = self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()
        return int(row[0])

    def _count(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run a scalar count query."""
        return int(self.conn.execute(sql, params).fetchone()[0])


def _has_any(conn: sqlite3.Connection, sql: str) -> bool:
    """Whether a query returns at least one row."""
    try:
        return conn.execute(sql).fetchone() is not None
    except sqlite3.Error:  # pragma: no cover - index missing
        return False


def _casefold(text: str) -> str:
    """Case-fold text for matching (the index is case-insensitive for ASCII)."""
    return text.casefold()


def _term_path(term: str) -> str:
    """Which index path can serve this term, or ``scan`` when none can.

    The bigram index only ever contains pairs of CJK characters, so a
    2-character term is routed there **only when both characters are CJK**.
    A term like ``（约`` used to be routed to bigram because it contains a CJK
    character; the bracket can never be in that index, so the candidate set was
    guaranteed empty and the search answered [] for text that exists
    (2026-12-05 counterexample).
    """
    if len(term) == 2 and all(CJK_CHAR.match(char) for char in term):
        return "bigram"
    return "trigram" if len(term) >= FTS_MIN_TERM else "scan"


def _cjk_bigrams(text: str) -> set[str]:
    """Every adjacent 2-character CJK pair in ``text``.

    Mirrors ``memory_tool/shadow.py``'s helper (same measured reason: trigram
    cannot serve a 2-character term). Duplicated locally so the shadow module's
    behaviour is not a dependency of this runtime.
    """
    found: set[str] = set()
    run: list[str] = []
    for character in text:
        if CJK_CHAR.match(character):
            run.append(character)
            continue
        if len(run) >= 2:
            found.update("".join(run[index:index + 2]) for index in range(len(run) - 1))
        run = []
    if len(run) >= 2:
        found.update("".join(run[index:index + 2]) for index in range(len(run) - 1))
    return found


def _snippet(text: str, term: str) -> str:
    """Return a window of ``text`` around the first occurrence of ``term``."""
    position = text.find(term)
    if position < 0:
        return _excerpt(text, SNIPPET_RADIUS * 2)
    start = max(0, position - SNIPPET_RADIUS)
    end = min(len(text), position + len(term) + SNIPPET_RADIUS)
    prefix = "…" if start else ""
    suffix = "…" if end < len(text) else ""
    return prefix + re.sub(r"\s+", " ", text[start:end]).strip() + suffix
