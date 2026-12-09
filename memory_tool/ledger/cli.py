"""``los-memory mem ...`` — the writable ledger CLI.

Registered on the existing CLI as its own command group, and dispatched *before*
the profile/config path so a ledger command never opens, creates or touches a
``codex`` / ``claude`` / ``shared`` profile database.

Exit codes are the repository's three-state convention for instruments (the same
one ``scripts/hygiene_*.py`` uses), and they are deliberately not the legacy
``0``–``5`` error-code enum that profile commands emit:

===========  ==================================================================
``0``        judged: the operation ran, or the request was well formed and empty
``1``        a real negative: unknown id, or an operation the target's state forbids
``2``        cannot judge: missing/uninitialised ledger, unreadable input, bad request
===========  ==================================================================

Every failure path returns ``2`` at worst — never ``0`` — because "the tool broke"
must not read as "nothing to do" (the repo's ``verify-gate`` lesson, applied here).
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import receipts, schema
from .import_evolve import import_evolve
from .registry import DEFAULT_REGISTRY, load_project_slugs, try_load_project_slugs
from .schema import STATES, TRACKS, LedgerRefusedError, LedgerUnavailableError
from .snapshot import DEFAULT_MAX_CHARS, DEFAULT_MAX_ENTRIES, SnapshotOptions, build_snapshot
from .path_alias import DEFAULT_ALIAS_MAP
from .store import Ledger, utc_now

__all__ = ["EXIT_OK", "EXIT_REFUSED", "EXIT_UNJUDGEABLE", "register", "run"]

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_UNJUDGEABLE = 2

DEFAULT_CORPUS = "~/.dsh/memories"


def register(subparsers: Any) -> None:
    """Register the ``mem`` command group and its subcommands."""
    parser = subparsers.add_parser(
        "mem",
        help="Writable memory ledger (service.sqlite3): add/list/expand/search/import",
    )
    actions = parser.add_subparsers(dest="mem_action", required=True)
    _register_actions(actions)


def _register_actions(actions: Any) -> None:
    """Register every ``mem`` subcommand on a subparser collection."""
    add = actions.add_parser("add", help="Add one memory entry")
    add.add_argument("--track", required=True, choices=list(TRACKS))
    add.add_argument("--project", help="Project slug (required for key/project tracks)")
    add.add_argument("--branch", help="Branch scope (key track only)")
    add.add_argument("--slot", help="Slot slug; a new active slot deactivates the old one")
    add.add_argument("--day", help="Day for the daily track (YYYY-MM-DD, default today)")
    add.add_argument("--claim-status", help="Optional claim status for the revision")
    add.add_argument(
        "--actor",
        default="cli",
        help="Who asserts this (owner / agent:main / agent:subagent / job:x / import). "
             "Drives conflict adjudication; see memory_tool/ledger/admission.py",
    )
    add.add_argument(
        "--asserted-at",
        help="Event time of the assertion (ISO or YYYY-MM-DD). Defaults to write time",
    )
    add.add_argument(
        "--on-conflict",
        default="auto",
        choices=["auto", "escalate", "reject", "append"],
        help="auto=judge mechanically (default); escalate=always ask; "
             "reject=refuse any slot collision; append=bypass (historical imports)",
    )
    _add_idempotency_argument(add)
    _add_content_arguments(add)
    _add_common_arguments(add)

    replace = actions.add_parser("replace", help="Append a revision to an active unit")
    replace.add_argument("--id", required=True, dest="unit_id")
    replace.add_argument("--claim-status")
    replace.add_argument(
        "--base-revision",
        help="Optimistic guard: the revision (number or revision id) this edit was based on",
    )
    _add_idempotency_argument(replace)
    _add_content_arguments(replace)
    _add_common_arguments(replace)

    supersede = actions.add_parser(
        "supersede", help="Write a replacement and deprecate the old unit"
    )
    supersede.add_argument("--id", required=True, dest="unit_id")
    supersede.add_argument("--slot", help="Slot for the new unit (defaults to the old unit's slot)")
    supersede.add_argument("--claim-status")
    supersede.add_argument("--base-revision")
    _add_idempotency_argument(supersede)
    _add_content_arguments(supersede)
    _add_common_arguments(supersede)

    archive = actions.add_parser(
        "archive", help="Archive a unit (hidden from recall, readable by id)"
    )
    archive.add_argument("--id", required=True, dest="unit_id")
    archive.add_argument("--reason")
    _add_idempotency_argument(archive)
    _add_common_arguments(archive)

    retract = actions.add_parser(
        "retract",
        help="Withdraw a fact: block canonical reads, unindex it, keep history readable",
    )
    retract.add_argument("--id", required=True, dest="unit_id")
    retract.add_argument("--reason", required=True)
    retract.add_argument("--actor", default="cli")
    _add_idempotency_argument(retract)
    _add_common_arguments(retract)

    merge = actions.add_parser(
        "merge",
        help="Merge ≥2 active units in one scope; records a reversible split manifest",
    )
    merge.add_argument("ids", nargs="+", help="Unit ids to merge (same track/project/branch/day)")
    merge.add_argument("--slot", help="Slot for the merged unit (must not be held by a non-member)")
    merge.add_argument("--evidence", help="Why these units are one fact (recorded on merge_formed)")
    merge.add_argument("--claim-status")
    merge.add_argument("--actor", default="cli")
    _add_content_arguments(merge)
    _add_common_arguments(merge)

    split = actions.add_parser("split", help="Undo a merge from its split manifest")
    split.add_argument("--id", required=True, dest="unit_id")
    split.add_argument("--reason")
    split.add_argument("--actor", default="cli")
    _add_common_arguments(split)

    erase = actions.add_parser(
        "erase",
        help="Physically erase one unit and return a receipt (irreversible; needs --yes)",
    )
    erase.add_argument("--id", required=True, dest="unit_id")
    erase.add_argument("--reason", required=True)
    erase.add_argument(
        "--yes", action="store_true",
        help="Explicit authorization: without it the command refuses before touching the ledger",
    )
    erase.add_argument("--actor", default="owner")
    _add_idempotency_argument(erase)
    _add_common_arguments(erase)

    receipt = actions.add_parser(
        "receipt", help="Read one write receipt (idempotency key, server seq, stage bits)"
    )
    receipt_target = receipt.add_mutually_exclusive_group(required=True)
    receipt_target.add_argument("--id", dest="receipt_id")
    receipt_target.add_argument("--event-id", dest="client_event_id")
    receipt_target.add_argument("--last", action="store_true")
    _add_common_arguments(receipt)

    erasures = actions.add_parser(
        "erasures", help="Export or replay the tombstone list (restore recovery)"
    )
    erasure_target = erasures.add_mutually_exclusive_group(required=True)
    erasure_target.add_argument("--export", metavar="FILE")
    erasure_target.add_argument("--replay", metavar="FILE")
    erasures.add_argument(
        "--yes", action="store_true",
        help="Explicit authorization for --replay (it deletes restored rows)",
    )
    erasures.add_argument("--actor", default="operator")
    _add_idempotency_argument(erasures)
    _add_common_arguments(erasures)

    listing = actions.add_parser("list", help="List units with their current revision")
    listing.add_argument("--track", choices=list(TRACKS))
    listing.add_argument("--project")
    listing.add_argument("--branch")
    listing.add_argument("--day")
    listing.add_argument("--state", default="active", choices=[*STATES, "retracted", "all"])
    listing.add_argument("--limit", type=int, default=50)
    listing.add_argument("--offset", type=int, default=0)
    _add_common_arguments(listing)

    expand = actions.add_parser("expand", help="Read one unit with its full history")
    expand.add_argument("--id", required=True, dest="unit_id")
    expand.add_argument(
        "--history", action="store_true",
        help="Allow reading a retracted unit through the history face",
    )
    _add_common_arguments(expand)

    search = actions.add_parser("search", help="Search unit text (trigram + CJK bigrams)")
    search.add_argument("query")
    search.add_argument("--track", choices=list(TRACKS))
    search.add_argument("--project")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--include-archived", action="store_true")
    search.add_argument("--rebuild-index", action="store_true")
    # Who asked. Defaults to $LOS_MEMORY_SOURCE or "cli"; the DSH tool sets the
    # env var, so a host plugin does not have to thread a flag through every call.
    search.add_argument("--source", default=None,
                        help="caller identity for the query tap (default: env or cli)")
    _add_common_arguments(search)

    importer = actions.add_parser(
        "import-evolve", help="Import the dsh-memory-evolve markdown corpus (idempotent)"
    )
    importer.add_argument("--root", default=DEFAULT_CORPUS)
    importer.add_argument(
        "--only", help="Comma-separated track filter (memory,user,key,project,daily)"
    )
    importer.add_argument("--project-map", help="JSON file mapping evolve directory hash to a slug")
    importer.add_argument(
        "--project-map-from-registry",
        nargs="?",
        const=DEFAULT_REGISTRY,
        default=argparse.SUPPRESS,
        help=(
            "Map evolve directory hashes to project keys by hashing the workspace "
            f"registry's project roots (default {DEFAULT_REGISTRY}); an explicit path "
            "that is missing or unrecognised is exit 2"
        ),
    )
    importer.add_argument("--samples", type=int, default=3)
    _add_common_arguments(importer)

    init = actions.add_parser("init", help="Create/verify the ledger database")
    _add_common_arguments(init)

    snapshot = actions.add_parser(
        "snapshot", help="One-shot render payload for the injection surface (P2)"
    )
    snapshot.add_argument("--cwd", default=os.getcwd())
    snapshot.add_argument("--branch", help="Branch scope (default: git HEAD of --cwd)")
    snapshot.add_argument("--project", help="Project directory hash (default: sha1(cwd)[:12])")
    snapshot.add_argument("--date", help="Daily date to count (default: today)")
    snapshot.add_argument(
        "--alias-map",
        default=DEFAULT_ALIAS_MAP,
        help="cwd alias table used before hashing the project (default: ~/.dsh/storages/path-alias-map.json)",
    )
    snapshot.add_argument(
        "--no-alias-map",
        action="store_true",
        help="Disable cwd canonicalization (debug: reproduce a pre-alias payload)",
    )
    snapshot.add_argument("--max-entries", type=int, default=DEFAULT_MAX_ENTRIES)
    snapshot.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    snapshot.add_argument("--full-threshold-entries", type=int, default=200)
    snapshot.add_argument("--full-threshold-chars", type=int, default=60000)
    snapshot.add_argument("--summary-chars", type=int, default=160)
    snapshot.add_argument(
        "--project-map-from-registry",
        nargs="?",
        const=DEFAULT_REGISTRY,
        default=argparse.SUPPRESS,
        help="Registry used for project_slug (best effort: unavailability is reported, not fatal)",
    )
    snapshot.add_argument("--json", action="store_true", help="Emit JSON (the default)")
    _add_common_arguments(snapshot)

    bundle = actions.add_parser(
        "bundle",
        help="Bounded working-context bundle with per-item provenance and an invalidation key",
    )
    bundle.add_argument("--cwd", default=os.getcwd())
    bundle.add_argument("--branch", help="Branch scope (default: git HEAD of --cwd)")
    bundle.add_argument("--project", help="Project directory hash (default: sha1(cwd)[:12])")
    bundle.add_argument("--task", help="Task label; part of the invalidation key, not a filter")
    bundle.add_argument("--principal", default="owner", help="Principal recorded in the key")
    bundle.add_argument("--max-tokens", type=int, default=2000)
    bundle.add_argument("--check", metavar="FILE",
                        help="Validate a saved bundle ('-' = stdin) instead of building one")
    bundle.add_argument(
        "--alias-map", default=DEFAULT_ALIAS_MAP,
        help="cwd alias table used before hashing the project",
    )
    bundle.add_argument("--no-alias-map", action="store_true")
    bundle.add_argument(
        "--project-map-from-registry", nargs="?", const=DEFAULT_REGISTRY,
        default=argparse.SUPPRESS,
        help="Registry whose digest participates in the invalidation key",
    )
    _add_common_arguments(bundle)

    handoff = actions.add_parser(
        "handoff",
        help="Build or check a continuation handoff whose claims resolve to revisions",
    )
    handoff.add_argument("--from-file", metavar="FILE",
                         help="Handoff input JSON ('-' = stdin)")
    handoff.add_argument("--check", metavar="FILE",
                         help="Validate a saved handoff ('-' = stdin) instead of building one")
    _add_common_arguments(handoff)

    exporter = actions.add_parser(
        "export-evolve",
        help="Reverse export: write ledger units back into an evolve markdown corpus "
             "(the rollback surface for the cutover). Append-only and idempotent",
    )
    exporter.add_argument("--root", default="~/.dsh/memories",
                          help="Existing corpus to merge into (default ~/.dsh/memories)")
    exporter.add_argument("--out-dir", help="Write into this staging directory instead of --root")
    exporter.add_argument("--in-place", action="store_true",
                          help="Really write (to --out-dir or --root). Without it this is a dry run")
    exporter.add_argument("--track", choices=list(TRACKS))
    exporter.add_argument("--project")
    _add_common_arguments(exporter)

    status = actions.add_parser("status", help="Ledger counts and index state")
    status.add_argument(
        "--project",
        help="Scope the per-track projections to one project hash (as in units.project)",
    )
    status.add_argument(
        "--project-map-from-registry",
        nargs="?",
        const=DEFAULT_REGISTRY,
        default=argparse.SUPPRESS,
        help="Registry used for the project_slug_assigned/unassigned counters",
    )
    _add_common_arguments(status)

    conflicts = actions.add_parser(
        "conflicts", help="List escalated conflicts awaiting adjudication"
    )
    _add_common_arguments(conflicts)

    cleanup = actions.add_parser(
        "cleanup",
        help="Plan/apply/revert a reversible cleanup plan (archive exact duplicates)",
    )
    cleanup_actions = cleanup.add_subparsers(dest="cleanup_action", required=True)
    cleanup_plan = cleanup_actions.add_parser("plan", help="Build a read-only plan")
    cleanup_plan.add_argument("--project", help="Narrow project-scoped tracks to this hash")
    cleanup_plan.add_argument("--max-candidates", type=int, default=20)
    cleanup_plan.add_argument("--near-dup-threshold", type=float, default=0.8)
    cleanup_plan.add_argument("--no-review", action="store_true",
                              help="Skip near-duplicate review items")
    _add_common_arguments(cleanup_plan)
    cleanup_apply = cleanup_actions.add_parser("apply", help="Apply one saved plan")
    cleanup_apply.add_argument("--plan", required=True, help="Plan JSON ('-' = stdin)")
    cleanup_apply.add_argument("--yes", action="store_true",
                               help="Explicit authorization for the write")
    cleanup_apply.add_argument("--actor", default="owner")
    cleanup_apply.add_argument("--ledger", default="~/.dsh/memory-inject/cleanup-ledger.jsonl")
    _add_common_arguments(cleanup_apply)
    cleanup_revert = cleanup_actions.add_parser("revert", help="Revert the last apply of a plan")
    cleanup_revert.add_argument("--plan-id", required=True)
    cleanup_revert.add_argument("--yes", action="store_true")
    cleanup_revert.add_argument("--actor", default="owner")
    cleanup_revert.add_argument("--ledger", default="~/.dsh/memory-inject/cleanup-ledger.jsonl")
    _add_common_arguments(cleanup_revert)

    resolve = actions.add_parser(
        "resolve", help="Adjudicate one escalated conflict (replace / drop / keep_both)"
    )
    resolve.add_argument("conflict_id", help="conflict-<id> as listed by `mem conflicts`")
    resolve.add_argument("--action", required=True, choices=["replace", "drop", "keep_both"])
    resolve.add_argument("--note", help="Why (recorded on the conflict_resolved event)")
    resolve.add_argument("--actor", default="owner", help="Who adjudicated (default owner)")
    _add_common_arguments(resolve)


def _add_content_arguments(parser: argparse.ArgumentParser) -> None:
    """Add mutually exclusive content sources to a write subcommand."""
    parser.add_argument("--content-file", help="Read content from a file ('-' for stdin)")
    parser.add_argument("--content", help="Inline content")


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    """Add flags shared by every ``mem`` subcommand."""
    parser.add_argument(
        "--db", default=argparse.SUPPRESS, help="Ledger path (overrides MEMORY_SERVICE_DB)"
    )
    parser.add_argument("--format", dest="mem_format", default="json", choices=["json", "text"])
    parser.add_argument("--dry-run", action="store_true", help="Compute the result, write nothing")


def _add_idempotency_argument(parser: argparse.ArgumentParser) -> None:
    """Add the optional client event id used for replay/conflict detection."""
    parser.add_argument(
        "--event-id",
        dest="client_event_id",
        help="Client idempotency key: a replay returns the same receipt; a different "
             "payload under the same key is refused (HTTP 409 at a transport boundary)",
    )


def run(args: argparse.Namespace) -> int:
    """Dispatch one ``mem`` subcommand and return its process exit code."""
    action = getattr(args, "mem_action", None)
    try:
        if action == "add":
            return _cmd_add(args)
        if action == "replace":
            return _cmd_replace(args)
        if action == "supersede":
            return _cmd_supersede(args)
        if action == "archive":
            return _cmd_archive(args)
        if action == "retract":
            return _cmd_retract(args)
        if action == "merge":
            return _cmd_merge(args)
        if action == "split":
            return _cmd_split(args)
        if action == "erase":
            return _cmd_erase(args)
        if action == "receipt":
            return _cmd_receipt(args)
        if action == "erasures":
            return _cmd_erasures(args)
        if action == "list":
            return _cmd_list(args)
        if action == "expand":
            return _cmd_expand(args)
        if action == "search":
            return _cmd_search(args)
        if action == "import-evolve":
            return _cmd_import(args)
        if action == "export-evolve":
            return _cmd_export(args)
        if action == "init":
            return _cmd_init(args)
        if action == "status":
            return _cmd_status(args)
        if action == "snapshot":
            return _cmd_snapshot(args)
        if action == "bundle":
            return _cmd_bundle(args)
        if action == "handoff":
            return _cmd_handoff(args)
        if action == "cleanup":
            return _cmd_cleanup(args)
        if action == "conflicts":
            return _cmd_conflicts(args)
        if action == "resolve":
            return _cmd_resolve(args)
        raise ValueError("unknown_mem_action")
    except LedgerRefusedError as exc:
        return _fail(args, exc, EXIT_REFUSED)
    except LedgerUnavailableError as exc:
        return _fail(args, exc, EXIT_UNJUDGEABLE)
    except ValueError as exc:
        return _fail(args, exc, EXIT_UNJUDGEABLE)
    except sqlite3.OperationalError as exc:
        if schema.is_busy_error(exc):
            return _fail(
                args,
                schema.LedgerBusyError(
                    "ledger_busy",
                    hint="another writer holds the ledger; retry with the same client_event_id",
                ),
                EXIT_UNJUDGEABLE,
            )
        return _fail(args, exc, EXIT_UNJUDGEABLE)
    except (sqlite3.Error, OSError) as exc:
        return _fail(args, exc, EXIT_UNJUDGEABLE)
    except Exception as exc:  # noqa: BLE001 - fail closed, never report success on a crash
        return _fail(args, exc, EXIT_UNJUDGEABLE, code="unexpected_error")


# --------------------------------------------------------------------- handlers


def _cmd_add(args: argparse.Namespace) -> int:
    content = _read_content(args)
    dry_run = bool(getattr(args, "dry_run", False))
    with _session(args, write=True, dry_run=dry_run) as (ledger, context):
        result = ledger.add(
            args.track,
            content,
            project=args.project,
            branch=args.branch,
            slot=args.slot,
            day=args.day,
            claim_status=args.claim_status,
            actor=getattr(args, "actor", "cli"),
            asserted_at=getattr(args, "asserted_at", None),
            on_conflict=getattr(args, "on_conflict", "auto"),
            client_event_id=getattr(args, "client_event_id", None),
        )
    # 「写入自由，冲突才判」：被拦/被压过/待裁决都不是"成功"，但**审计事件已落账**
    # （所以这里在 savepoint 之外退出，exit 1 表示"这条没写成"，不是"命令坏了"）。
    if result.get("admitted") is False:
        return _not_admitted(args, result, context)
    return _ok(args, "mem add", result, context, _describe_add(result))


def _cmd_replace(args: argparse.Namespace) -> int:
    content = _read_content(args)
    dry_run = bool(getattr(args, "dry_run", False))
    with _session(args, write=True, dry_run=dry_run) as (ledger, context):
        result = ledger.replace(
            args.unit_id,
            content,
            claim_status=args.claim_status,
            base_revision=getattr(args, "base_revision", None),
            client_event_id=getattr(args, "client_event_id", None),
        )
    return _ok(args, "mem replace", result, context, _describe_change("replaced", result))


def _cmd_supersede(args: argparse.Namespace) -> int:
    content = _read_content(args)
    dry_run = bool(getattr(args, "dry_run", False))
    with _session(args, write=True, dry_run=dry_run) as (ledger, context):
        result = ledger.supersede(
            args.unit_id,
            content,
            slot=args.slot,
            claim_status=args.claim_status,
            base_revision=getattr(args, "base_revision", None),
            client_event_id=getattr(args, "client_event_id", None),
        )
    line = f"superseded {result['superseded']} -> {result['id']} (revision {result['revision']})"
    return _ok(args, "mem supersede", result, context, line)


def _cmd_archive(args: argparse.Namespace) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    with _session(args, write=True, dry_run=dry_run) as (ledger, context):
        result = ledger.archive(
            args.unit_id,
            reason=args.reason,
            client_event_id=getattr(args, "client_event_id", None),
        )
    line = f"archived {result['id']}" if result["changed"] else f"{result['id']} already archived"
    return _ok(args, "mem archive", result, context, line)


def _cmd_retract(args: argparse.Namespace) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    with _session(args, write=True, dry_run=dry_run) as (ledger, context):
        result = ledger.retract(
            args.unit_id,
            reason=args.reason,
            actor=getattr(args, "actor", "cli"),
            client_event_id=getattr(args, "client_event_id", None),
        )
    line = (
        f"retracted {result['id']} (history readable; "
        f"fts={result.get('index_removed', {}).get('fts_rows', 0)} "
        f"bigrams={result.get('index_removed', {}).get('bigram_rows', 0)} removed)"
        if result["changed"]
        else f"{result['id']} already retracted"
    )
    return _ok(args, "mem retract", result, context, line)


def _cmd_merge(args: argparse.Namespace) -> int:
    if not str(getattr(args, "evidence", "") or "").strip():
        # The design requires a recorded reason for a merge (B5 §5: owner + human
        # confirmation). An empty evidence field would make the event silent.
        return _fail(args, ValueError("merge_evidence_required"), EXIT_UNJUDGEABLE)
    content = _read_content(args)
    dry_run = bool(getattr(args, "dry_run", False))
    with _session(args, write=True, dry_run=dry_run) as (ledger, context):
        result = ledger.merge(
            args.ids, content, evidence=args.evidence, slot=args.slot,
            claim_status=args.claim_status, actor=args.actor,
        )
    line = f"merged {len(result['merged_from'])} unit(s) -> {result['id']} (revision 1)"
    return _ok(args, "mem merge", result, context, line)


def _cmd_split(args: argparse.Namespace) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    with _session(args, write=True, dry_run=dry_run) as (ledger, context):
        result = ledger.split(args.unit_id, reason=args.reason, actor=args.actor)
    line = f"split {result['merged']} -> restored {', '.join(result['restored'])}"
    return _ok(args, "mem split", result, context, line)


def _cmd_erase(args: argparse.Namespace) -> int:
    if not getattr(args, "yes", False):
        # Bad request, not a state refusal: nothing was opened, so exit 2 is the
        # honest class ("cannot judge" a request that was never authorized).
        return _fail(args, ValueError("erase_requires_confirmation"), EXIT_UNJUDGEABLE)
    dry_run = bool(getattr(args, "dry_run", False))
    with _session(args, write=True, dry_run=dry_run) as (ledger, context):
        result = ledger.erase(
            args.unit_id,
            reason=args.reason,
            actor=args.actor,
            client_event_id=getattr(args, "client_event_id", None),
        )
    line = (f"erased {result['id']} (receipt {result['receipt_id']}); "
            f"remaining revisions={result['remaining']['revisions']} "
            f"fts={result['remaining']['fts_rows']} bigrams={result['remaining']['bigram_rows']}")
    return _ok(args, "mem erase", result, context, line)


def _cmd_receipt(args: argparse.Namespace) -> int:
    with _session(args, write=False) as (ledger, context):
        receipt = None
        if getattr(args, "last", False):
            rows = receipts.latest_receipts(ledger.conn, 1)
            receipt = rows[0] if rows else None
        elif getattr(args, "receipt_id", None):
            receipt = receipts.get_receipt(ledger.conn, args.receipt_id)
        else:
            receipt = receipts.find_receipt(ledger.conn, args.client_event_id)
        if receipt is None:
            raise LedgerRefusedError(
                "receipt_not_found",
                receipt_id=getattr(args, "receipt_id", None),
                client_event_id=getattr(args, "client_event_id", None),
            )
        jobs = receipts.jobs_for(ledger.conn, receipt["receipt_id"])
    stages = receipt["stages"]
    line = (
        f"{receipt['receipt_id']} {receipt['state']} {receipt['operation']} "
        f"server_seq={receipt['server_seq']} "
        f"stages=canonical:{int(stages['canonical_committed'])} "
        f"lexical:{int(stages['lexical_ready'])} "
        f"semantic:{int(stages['semantic_ready'])} "
        f"graph:{int(stages['graph_ready'])} jobs={len(jobs)}"
    )
    return _ok(
        args,
        "mem receipt",
        {"receipt": receipt, "jobs": jobs, "db": context["db"]},
        context,
        line,
    )


def _cmd_erasures(args: argparse.Namespace) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    if getattr(args, "replay", None):
        if not getattr(args, "yes", False):
            return _fail(args, ValueError("erasure_replay_requires_confirmation"), EXIT_UNJUDGEABLE)
        path = Path(args.replay).expanduser()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LedgerUnavailableError(
                "erasure_list_unreadable", path=str(path), detail=str(exc)
            ) from exc
        items = payload.get("tombstones") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            raise ValueError("erasure_list_malformed")
        with _session(args, write=True, dry_run=dry_run) as (ledger, context):
            result = ledger.replay_tombstones(
                items,
                actor=getattr(args, "actor", "operator"),
                client_event_id=getattr(args, "client_event_id", None),
            )
        line = (
            f"replayed {result['replayed']} tombstone(s): removed "
            f"{result['units_removed']} unit(s), already absent {result['already_absent']}"
        )
        return _ok(args, "mem erasures", result, context, line)

    path = Path(args.export).expanduser()
    with _session(args, write=False) as (ledger, context):
        data = {
            "db": context["db"],
            "exported_at": utc_now(),
            "tombstones": ledger.tombstones(),
        }
    if not dry_run:
        try:
            path.write_text(
                json.dumps(data, indent=2, ensure_ascii=False, default=str),
                encoding="utf-8",
            )
        except OSError as exc:
            raise LedgerUnavailableError(
                "erasure_export_failed", path=str(path), detail=str(exc)
            ) from exc
    line = (
        f"{'would export' if dry_run else 'exported'} {len(data['tombstones'])} "
        f"tombstone(s) to {path}"
    )
    return _ok(args, "mem erasures", data, context, line)


def _cmd_conflicts(args: argparse.Namespace) -> int:
    with _session(args, write=False) as (ledger, context):
        result = ledger.list_conflicts()
    open_count = len(result["open"])
    line = f"{open_count} open conflict(s)"
    if open_count:
        line += " — adjudicate with `mem resolve <conflict-id> --action replace|drop|keep_both`"
    return _ok(args, "mem conflicts", result, context, line)


def _cmd_resolve(args: argparse.Namespace) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    with _session(args, write=True, dry_run=dry_run) as (ledger, context):
        result = ledger.resolve_conflict(
            args.conflict_id,
            args.action,
            actor=getattr(args, "actor", "owner"),
            note=getattr(args, "note", None),
        )
    if not result.get("changed"):
        line = f"{args.conflict_id} already resolved"
    elif args.action == "drop":
        line = f"{args.conflict_id} dropped (kept existing {result.get('existing_id')})"
    else:
        line = f"{args.conflict_id} resolved by {args.action} -> {result.get('written')}"
    return _ok(args, "mem resolve", result, context, line)


def _cmd_list(args: argparse.Namespace) -> int:
    with _session(args, write=False) as (ledger, context):
        rows = ledger.list_units(
            track=args.track,
            project=ledger.project_aliases(args.project) or None,
            state=args.state,
            branch=args.branch,
            day=args.day,
            limit=args.limit,
            offset=args.offset,
        )
        data = {"results": [row.brief() for row in rows], "count": len(rows)}
    lines = [
        f"{row['id']}  {row['track']}/{row['project'] or '-'}  {row['state']}  {row['excerpt']}"
        for row in data["results"]
    ]
    return _ok(args, "mem list", data, context, "\n".join(lines) or "(no units)")


def _cmd_expand(args: argparse.Namespace) -> int:
    with _session(args, write=False) as (ledger, context):
        data = ledger.expand(args.unit_id, allow_retracted=bool(getattr(args, "history", False)))
    unit = data["unit"]
    lines = [
        f"{unit['id']}  {unit['track']}/{unit['project'] or '-'}  state={data['lifecycle']}"
        f"  revision={data['current_revision']}",
        data["content"],
        f"revisions={len(data['revisions'])} events={len(data['events'])}",
    ]
    return _ok(args, "mem expand", data, context, "\n".join(lines))


def _cmd_search(args: argparse.Namespace) -> int:
    with _session(args, write=False) as (ledger, context):
        rebuild: dict[str, Any] | None = None
        if args.rebuild_index:
            rebuild = ledger.rebuild_index()
        data = ledger.search(
            args.query,
            track=args.track,
            project=ledger.project_aliases(args.project) or None,
            limit=args.limit,
            include_archived=args.include_archived,
        )
        if rebuild is not None:
            data["meta"]["rebuilt"] = rebuild
        # B6's evidence: one event per real question. Best-effort by design —
        # `tap.record` swallows its own I/O failures rather than failing a search.
        from . import tap as query_tap

        query_tap.record(
            args.query,
            source=getattr(args, "source", None),
            db_path=context.get("db"),
            track=args.track,
            project=args.project,
            hits=len(data["results"]),
            mode=(data.get("meta") or {}).get("mode"),
        )
    lines = [
        f"{hit['score']:>5}  {hit['track']}/{hit['project'] or '-'}  {hit['id']}  {hit['snippet']}"
        for hit in data["results"]
    ]
    if not lines:
        lines = [f"no matches ({data['meta']['mode']}; paths={data['meta']['paths']})"]
    return _ok(args, "mem search", data, context, "\n".join(lines))


def _cmd_export(args: argparse.Namespace) -> int:
    from .export_evolve import export_units

    target_root = getattr(args, "out_dir", None) or args.root
    # Fail-safe default: without --in-place nothing is written, even if --out was given.
    dry_run = not bool(getattr(args, "in_place", False))
    with _session(args, write=False) as (ledger, context):
        rows = []
        for state in ("active", "archived", "deprecated"):
            for row in ledger.list_units(
                track=getattr(args, "track", None),
                project=getattr(args, "project", None),
                state=state,
                limit=None,
            ):
                rows.append({
                    "id": row.id,
                    "track": row.track,
                    "project": row.project,
                    "branch": row.branch,
                    "slot": row.slot,
                    "day": row.day,
                    "state": row.state,
                    "created_at": row.created_at,
                    "content": row.content,
                })
    report = export_units(rows, root=target_root, dry_run=dry_run)
    report["units_considered"] = len(rows)
    report["db"] = context["db"]
    data = {"mode": "dry-run" if dry_run else "write", **report}
    lines = [f"{data['mode']}: root={data['root']} units={data['units_considered']} "
             f"appended={data['appended']} skipped_existing={data['skipped_existing']} "
             f"unplaceable={len(data['skipped_unplaceable'])}"]
    for bucket in data["files"]:
        lines.append(f"  {bucket['path']}: +{bucket['appended']} (已存在 {bucket['skipped']})")
    if dry_run:
        lines.append("（dry-run：加 --in-place 才真的写；回滚前先 --out 到 staging 目录核对）")
    else:
        # Emitted on stderr as well as in the text body: the JSON envelope is what
        # callers read, and the hazard is real only when the target is the corpus a
        # live importer watches. A staging --out-dir is the intended rollback path.
        live_corpus = os.path.realpath(os.path.expanduser(target_root)) == \
            os.path.realpath(os.path.expanduser("~/.dsh/memories"))
        if live_corpus:
            warning = ("in-place 写进运行中的语料：导入器下一轮会把这些条目按新正文再导一遍 ⇒ 账本重复"
                       "（2026-11-29 实测 4→8）。回滚请用 `--out-dir <空目录> --in-place` 生成完整语料，"
                       "停掉导入器后再换入。")
            sys.stderr.write(f"⚠ {warning}\n")
            lines.append(f"⚠ {warning}")
    return _ok(args, "mem export-evolve", data, context, "\n".join(lines))


def _cmd_import(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser()
    if not root.is_dir():
        raise LedgerUnavailableError("corpus_root_missing", root=str(root))
    only = tuple(part.strip() for part in (args.only or "").split(",") if part.strip()) or None
    explicit_map = _load_project_map(args.project_map)
    project_map, map_info = _resolve_project_slugs(args, explicit_map=explicit_map)
    dry_run = bool(getattr(args, "dry_run", False))
    with _session(args, write=True, dry_run=dry_run) as (ledger, context):
        report = import_evolve(
            ledger, root, only=only, project_map=project_map, samples=max(0, args.samples)
        )
    report["dry_run"] = dry_run
    report["db"] = context["db"]
    report["simulated_fresh"] = context["simulated_fresh"]
    report["project_map"] = {**map_info, **report.pop("project_coverage")}
    lines = [f"root: {report['root']}"]
    for track, bucket in report["tracks"].items():
        lines.append(
            f"{track:<8} files={bucket['files']:<4} entries={bucket['entries']:<6} "
            f"created={bucket['created']:<6} updated={bucket['updated']:<4} "
            f"unchanged={bucket['unchanged']:<6} deprecated={bucket['deprecated_imported']:<4} "
            f"slot_superseded={bucket['slot_superseded']:<4} "
            f"supersede_edges={bucket['supersede_edges']}"
        )
    totals = report["totals"]
    lines.append(
        f"total    files={totals['files']} entries={totals['entries']} created={totals['created']} "
        f"updated={totals['updated']} unchanged={totals['unchanged']}"
    )
    lines.append(
        f"skipped: TODOS files={report['skipped']['todos_files']} "
        f"({report['skipped']['todos_bytes']} bytes) — {report['skipped']['reason']}"
    )
    mapping = report["project_map"]
    lines.append(
        f"project_map: available={mapping['available']} source={mapping['source']} "
        f"corpus_projects={mapping['corpus_projects']} mapped={mapping['mapped']} "
        f"unmapped={mapping['unmapped']}"
    )
    for track, bucket in report["tracks"].items():
        for sample in bucket["samples"]:
            lines.append(f"sample[{track}] {sample['source_file']}#{sample['source_id'] or '-'} "
                         f"{sample['excerpt'][:100]}")
    return _ok(args, "mem import-evolve", report, context, "\n".join(lines))


def _cmd_snapshot(args: argparse.Namespace) -> int:
    """Emit the one-shot render payload (a read: it never creates the ledger)."""
    if getattr(args, "json", False):
        args.mem_format = "json"
    for name in ("max_entries", "max_chars", "full_threshold_entries", "full_threshold_chars"):
        value = getattr(args, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"invalid_{name}")
    if not isinstance(args.summary_chars, int) or args.summary_chars < 1:
        raise ValueError("invalid_summary_chars")

    slugs = _cached_project_slugs(args)
    map_info = getattr(
        args, "_project_map_info_cache", {"source": None, "available": bool(slugs)}
    )
    options = SnapshotOptions(
        cwd=os.path.abspath(os.path.expanduser(args.cwd)),
        branch=args.branch,
        project=args.project,
        max_entries=args.max_entries,
        max_chars=args.max_chars,
        full_threshold_entries=args.full_threshold_entries,
        full_threshold_chars=args.full_threshold_chars,
        summary_chars=args.summary_chars,
        date=args.date,
        project_slugs=slugs,
        project_map_info=map_info,
        alias_map=None if getattr(args, "no_alias_map", False) else getattr(args, "alias_map", None),
    )
    with _session(args, write=False) as (ledger, _context):
        payload = build_snapshot(ledger, options)

    if args.mem_format == "text":
        lines = [
            f"cwd={payload['cwd']} branch={payload['branch']} "
            f"project={payload['project']} slug={payload['project_slug']}",
        ]
        for track, bucket in payload["tracks"].items():
            lines.append(
                f"{track:<7} {bucket['mode']:<7} count={bucket['count']:<5} "
                f"shown={len(bucket['entries']):<4} truncated={bucket['truncated']}"
            )
        lines.append(f"daily {payload['daily']['date']} count={payload['daily']['count']}")
        lines.append(f"project_log count={payload['project_log']['count']}")
        slots = payload["slots"]
        lines.append(
            f"slots active={slots['active']} deprecated={slots['deprecated']} "
            f"same_slot_multi_active={slots['same_slot_multi_active']}"
        )
        lines.append(f"degraded={payload['degraded']}")
        print("\n".join(lines))
        return EXIT_OK
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return EXIT_OK


def _cmd_handoff(args: argparse.Namespace) -> int:
    from .handoff import build_handoff, check_handoff

    from_file = getattr(args, "from_file", None)
    check = getattr(args, "check", None)
    if from_file and check:
        raise ValueError("handoff_input_conflict")
    source = check or from_file
    if not source:
        raise ValueError("handoff_input_required")
    try:
        if source == "-":
            raw = sys.stdin.read()
        else:
            with open(os.path.expanduser(str(source)), encoding="utf-8") as fh:
                raw = fh.read()
    except OSError as exc:
        raise LedgerUnavailableError(
            "handoff_unreadable", path=str(source), hint=str(exc)) from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError("handoff_not_json") from None
    if (isinstance(payload, dict) and payload.get("command") == "mem handoff"
            and isinstance(payload.get("data"), dict)):
        payload = payload["data"]
    with _session(args, write=False) as (ledger, context):
        if check:
            result = check_handoff(ledger, payload)
        else:
            result = build_handoff(ledger, payload)
    if check:
        counts = result["counts"]
        text = (f"handoff {'valid' if result['valid'] else 'stale'}: "
                f"ok={counts.get('ok', 0)} changed={counts.get('changed', 0)} "
                f"retired={counts.get('retired', 0)} missing={counts.get('missing', 0)} "
                f"reasons={','.join(result['reasons']) or '-'}")
        code = EXIT_OK if result["valid"] else EXIT_REFUSED
        return _ok(args, "mem handoff", result, context, text, exit_code=code)
    return _ok(args, "mem handoff", result, context, result["rendered"])


def _cmd_cleanup(args: argparse.Namespace) -> int:
    from .cleanup import append_ledger_record, apply_plan, build_plan, revert_plan

    sub = getattr(args, "cleanup_action", None)
    if sub == "plan":
        with _session(args, write=False) as (ledger, context):
            plan = build_plan(
                ledger, project=args.project, max_candidates=args.max_candidates,
                near_dup_threshold=args.near_dup_threshold,
                include_review=not args.no_review,
            )
        counts = plan["counts"]
        text = (f"plan {plan['plan_id']} actions={counts['actions']} "
                f"review={counts['review']} by_code={counts['by_code']}")
        return _ok(args, "mem cleanup plan", plan, context, text)
    if not getattr(args, "yes", False):
        return _fail(args, ValueError("cleanup_requires_confirmation"), EXIT_UNJUDGEABLE)
    dry = bool(getattr(args, "dry_run", False))
    if sub == "apply":
        source = str(args.plan)
        try:
            if source == "-":
                raw = sys.stdin.read()
            else:
                with open(os.path.expanduser(source), encoding="utf-8") as fh:
                    raw = fh.read()
        except OSError as exc:
            raise LedgerUnavailableError(
                "cleanup_plan_unreadable", path=source, hint=str(exc)) from exc
        try:
            plan = json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError("cleanup_plan_not_json") from None
        if (isinstance(plan, dict) and plan.get("command") == "mem cleanup plan"
                and isinstance(plan.get("data"), dict)):
            plan = plan["data"]
        with _session(args, write=True, dry_run=dry) as (ledger, context):
            result = apply_plan(ledger, plan, actor=args.actor,
                                ledger_path=args.ledger, write_ledger=False)
        # The ledger row is written only after the transaction committed: a row for
        # a rolled-back apply would be a false audit record.
        if not dry:
            append_ledger_record(args.ledger, result["record"])
        text = f"applied {result['counts']['applied']} action(s) from {result['plan_id']}"
        return _ok(args, "mem cleanup apply", result, context, text)
    if sub == "revert":
        with _session(args, write=True, dry_run=dry) as (ledger, context):
            result = revert_plan(ledger, args.plan_id, actor=args.actor,
                                 ledger_path=args.ledger, write_ledger=False)
        if not dry:
            append_ledger_record(args.ledger, result["record"])
        text = f"reverted {result['counts']['restored']} unit(s) from {result['plan_id']}"
        return _ok(args, "mem cleanup revert", result, context, text)
    raise ValueError("unknown_cleanup_action")


def _cmd_bundle(args: argparse.Namespace) -> int:
    from .bundle import BundleOptions, build_bundle, check_bundle

    if getattr(args, "check", None):
        path = str(args.check)
        try:
            if path == "-":
                raw = sys.stdin.read()
            else:
                with open(os.path.expanduser(path), encoding="utf-8") as fh:
                    raw = fh.read()
        except OSError as exc:
            raise LedgerUnavailableError(
                "bundle_unreadable", path=path, hint=str(exc)) from exc
        try:
            previous = json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError("bundle_not_json") from None
        # `mem bundle > f.json` writes the standard envelope; accept both the
        # envelope and the bare payload so the command can check its own output.
        if (isinstance(previous, dict) and previous.get("command") == "mem bundle"
                and isinstance(previous.get("data"), dict)):
            previous = previous["data"]
        with _session(args, write=False) as (ledger, context):
            result = check_bundle(ledger, previous)
        code = EXIT_OK if result["valid"] else EXIT_REFUSED
        counts = result["counts"]
        text = (f"bundle {'valid' if result['valid'] else 'stale'}: "
                f"ok={counts.get('ok', 0)} changed={counts.get('changed', 0)} "
                f"retired={counts.get('retired', 0)} missing={counts.get('missing', 0)} "
                f"reasons={','.join(result['reasons']) or '-'}")
        return _ok(args, "mem bundle", result, context, text, exit_code=code)

    kwargs: dict[str, Any] = {}
    registry = getattr(args, "project_map_from_registry", None)
    if registry:
        kwargs["project_map_path"] = registry
    options = BundleOptions(
        cwd=args.cwd,
        branch=args.branch,
        project=args.project,
        task=args.task,
        principal=args.principal,
        max_tokens=args.max_tokens,
        alias_map=None if getattr(args, "no_alias_map", False) else args.alias_map,
        **kwargs,
    )
    with _session(args, write=False) as (ledger, context):
        payload = build_bundle(ledger, options)
    budget = payload["budget"]
    text = (f"bundle: project={payload['project']} branch={payload['branch']} "
            f"tokens={budget['used_tokens']}/{budget['effective_tokens']} "
            f"entries={len(payload['entries'])} omitted={payload['omitted']['count']} "
            f"key={payload['invalidation']['generation_key'][:19]}…")
    return _ok(args, "mem bundle", payload, context, text)


def _resolve_project_slugs(
    args: argparse.Namespace, explicit_map: dict[str, str] | None
) -> tuple[dict[str, str], dict[str, Any]]:
    """Build the hash→slug map: registry lookup, an explicit map won over it.

    An **explicitly given** ``--project-map-from-registry`` is required to work
    (exit 2 when it does not). The default registry is best effort: its absence is
    reported in ``project_map``/``degraded`` instead of failing the command, because
    a read (and a CI run) must not depend on this machine's workspace layout.
    """
    explicit_registry = hasattr(args, "project_map_from_registry")
    registry_path = getattr(args, "project_map_from_registry", None)
    if explicit_registry:
        registry_slugs = load_project_slugs(registry_path)
        info: dict[str, Any] = {"source": registry_path, "available": True}
    else:
        registry_slugs, info = try_load_project_slugs()
    merged = dict(registry_slugs)
    if explicit_map:
        merged.update(explicit_map)
        info = {**info, "explicit_entries": len(explicit_map)}
    return merged, {**info, "entries": len(merged)}


def _cmd_init(args: argparse.Namespace) -> int:
    path = schema.resolve_service_db(getattr(args, "db", None))
    if getattr(args, "dry_run", False):
        exists = Path(path).exists()
        data = {"db": path, "would_create": not exists, "schema_version": None}
        line = f"would {'create' if not exists else 'verify'}: {path}"
        return _ok(args, "mem init", data, {"db": path, "simulated_fresh": True}, line)
    conn = schema.connect(path, create=True)
    try:
        conn.commit()
        data = {"db": path, "schema_version": schema.schema_version(conn)}
    finally:
        conn.close()
    return _ok(args, "mem init", data, {"db": path, "simulated_fresh": False},
               f"ledger ready: {path} (schema v{data['schema_version']})")


def _cmd_status(args: argparse.Namespace) -> int:
    with _session(args, write=False) as (ledger, context):
        slugs = ledger.project_slugs
        map_info = getattr(
            args, "_project_map_info_cache", {"source": None, "available": bool(slugs)}
        )
        data = ledger.status(project=getattr(args, "project", None))
        data["db"] = context["db"]
        data["schema_version"] = schema.schema_version(ledger.conn)
        projects = [
            str(row[0])
            for row in ledger.conn.execute(
                "SELECT DISTINCT project FROM units "
                "WHERE project IS NOT NULL AND track IN ('key','project')"
            )
        ]
        # A stored value is a hash (imported without a map) or already a registry key
        # (imported with one), so both shapes must count as assigned.
        known = set(slugs) | set(slugs.values())
        assigned = sum(1 for project in projects if project in known)
        data["project_slug_assigned"] = assigned
        data["project_slug_unassigned"] = len(projects) - assigned
        data["project_slug_map"] = {**map_info, "mapped_projects": len(slugs)}
    lines = [
        f"db: {data['db']} (schema v{data['schema_version']})",
        f"units={data['units']} revisions={data['revisions']} events={data['events']} "
        f"fts_rows={data['fts_rows']} bigram_rows={data['bigram_rows']} bytes={data['bytes']}",
        f"by_track={data['by_track']}",
        f"by_state={data['by_state']}",
        f"retracted={data['retracted']} receipts={data['receipts']} outbox={data['outbox']}",
        f"project_slug: assigned={data['project_slug_assigned']} "
        f"unassigned={data['project_slug_unassigned']} "
        f"(registry available={data['project_slug_map']['available']}, "
        f"mapped_projects={data['project_slug_map']['mapped_projects']})",
    ]
    return _ok(args, "mem status", data, context, "\n".join(lines))


# ---------------------------------------------------------------------- helpers


@contextmanager
def _session(
    args: argparse.Namespace, *, write: bool, dry_run: bool = False
) -> Iterator[tuple[Ledger, dict[str, Any]]]:
    """Open the ledger for one command, honouring dry-run without writing.

    A dry run uses the real ledger (inside a rolled-back savepoint) when it is
    already initialised, so ``--dry-run`` answers "what would happen to *this*
    ledger". When the ledger is absent or an empty file it simulates on a scratch
    in-memory database instead — that is what keeps ``--dry-run`` from creating the
    file it is supposed to inspect.
    """
    path = schema.resolve_service_db(getattr(args, "db", None))
    scratch = dry_run and _treat_as_absent(path)
    if scratch:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        schema.init_schema(conn)
        context = {"db": ":memory: (scratch)", "simulated_fresh": True}
    else:
        conn = schema.connect(path, create=write)
        context = {"db": path, "simulated_fresh": False}
    ledger = Ledger(conn, project_slugs=_cached_project_slugs(args))
    try:
        with ledger.transaction(dry_run=dry_run):
            yield ledger, context
    finally:
        conn.close()


def _cached_project_slugs(args: argparse.Namespace) -> dict[str, str]:
    """Resolve the hash→slug map once per command (best effort unless made explicit)."""
    cached = getattr(args, "_project_slugs_cache", None)
    if cached is not None:
        return cached
    try:
        slugs, info = _resolve_project_slugs(args, explicit_map=None)
    except LedgerUnavailableError:
        slugs, info = {}, {
            "source": None,
            "available": False,
            "reason": "project_registry_unavailable",
        }
    args._project_slugs_cache = slugs
    args._project_map_info_cache = info
    return slugs


def _treat_as_absent(path: str) -> bool:
    """Whether a dry run must simulate on a scratch database instead of opening it."""
    candidate = Path(path)
    try:
        return not candidate.exists() or candidate.stat().st_size == 0
    except OSError:  # pragma: no cover - unreadable path
        return True


def _read_content(args: argparse.Namespace) -> str:
    """Read the entry text from exactly one of ``--content-file`` / ``--content``."""
    inline = getattr(args, "content", None)
    path = getattr(args, "content_file", None)
    if inline is not None and path is not None:
        raise ValueError("content_source_ambiguous")
    if inline is not None:
        return inline
    if path is None:
        raise ValueError("content_required")
    if path == "-":
        return sys.stdin.read()
    try:
        return Path(path).expanduser().read_text(encoding="utf-8")
    except OSError as exc:
        raise LedgerUnavailableError("content_file_unreadable", path=path, detail=str(exc)) from exc


def _load_project_map(path: str | None) -> dict[str, str] | None:
    """Load an optional ``{evolve_directory: slug}`` mapping."""
    if not path:
        return None
    try:
        payload = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LedgerUnavailableError("project_map_unreadable", path=path, detail=str(exc)) from exc
    if not isinstance(payload, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in payload.items()
    ):
        raise ValueError("project_map_must_be_string_map")
    return payload


def _not_admitted(
    args: argparse.Namespace, result: dict[str, Any], context: dict[str, Any]
) -> int:
    """Emit a refused-but-audited payload and return exit code ``1``."""
    reason = result.get("reason") or result.get("action") or "not_admitted"
    detail = result.get("hint") or ""
    if getattr(args, "mem_format", "json") == "text":
        print(f"refused[{reason}]: {detail}")
        return EXIT_REFUSED
    payload = {
        "ok": False,
        "command": "mem add",
        "dry_run": bool(getattr(args, "dry_run", False)),
        "db": context.get("db"),
        "error": {"code": reason, **{k: v for k, v in result.items() if k != "hint"},
                  "hint": detail or None},
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return EXIT_REFUSED


def _describe_add(result: dict[str, Any]) -> str:
    """Human line for ``mem add``."""
    if result.get("replayed"):
        return f"replayed {result['id']} (same receipt {result.get('receipt_id')})"
    if result.get("deduped"):
        return f"unchanged: identical content already active as {result['id']}"
    line = (
        f"created {result['id']} (track={result['track']} project={result['project'] or '-'} "
        f"slot={result.get('slot') or '-'} revision={result['revision']})"
    )
    deprecated = result.get("deprecated") or []
    if deprecated:
        line += f"; deprecated same-slot: {', '.join(deprecated)}"
    return line


def _describe_change(verb: str, result: dict[str, Any]) -> str:
    """Human line for a revision-appending command."""
    if result.get("replayed"):
        return f"replayed {result['id']} (same receipt {result.get('receipt_id')})"
    if not result.get("changed"):
        return f"unchanged: {result['id']} already at this content (revision {result['revision']})"
    return f"{verb} {result['id']} (revision {result['revision']})"


def _ok(
    args: argparse.Namespace,
    command: str,
    data: dict[str, Any],
    context: dict[str, Any],
    text: str,
    *,
    exit_code: int = EXIT_OK,
) -> int:
    """Emit a success payload and return ``exit_code`` (0 unless a verdict says otherwise)."""
    if getattr(args, "mem_format", "json") == "text":
        print(text)
        return exit_code
    payload = {
        "ok": True,
        "command": command,
        "dry_run": bool(getattr(args, "dry_run", False)),
        "db": context.get("db"),
        "simulated_fresh": context.get("simulated_fresh", False),
        "data": data,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return exit_code


def _fail(
    args: argparse.Namespace,
    exc: BaseException,
    exit_code: int,
    *,
    code: str | None = None,
) -> int:
    """Emit a failure payload and return the three-state exit code."""
    error_code = code or getattr(exc, "code", None) or _code_from_value_error(exc)
    details = dict(getattr(exc, "details", {}) or {})
    payload = {
        "ok": False,
        "command": f"mem {getattr(args, 'mem_action', '')}",
        "dry_run": bool(getattr(args, "dry_run", False)),
        "error": {
            "code": error_code,
            "detail": getattr(exc, "detail_code", None),
            "message": str(exc),
        },
        "details": details,
    }
    if getattr(args, "mem_format", "json") == "text":
        print(f"error[{error_code}]: {exc}", file=sys.stderr)
        return exit_code
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return exit_code


def _code_from_value_error(exc: BaseException) -> str:
    """Turn a validation ``ValueError`` message into an error code."""
    if isinstance(exc, ValueError):
        message = str(exc)
        if message:
            return message.split(":", 1)[0]
    return "invalid_request"


def main(argv: list[str] | None = None) -> int:
    """Run ``mem`` standalone (``python3 -m memory_tool.ledger.cli add ...``)."""
    parser = argparse.ArgumentParser(prog="los-memory mem")
    actions = parser.add_subparsers(dest="mem_action", required=True)
    _register_actions(actions)
    return run(parser.parse_args(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":  # pragma: no cover - module entry point
    sys.exit(main())
