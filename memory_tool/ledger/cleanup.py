"""B5 cleanup planner on the ledger: plan → apply → revert with a plan id.

The storage layer already has ``archive``/``restore``/``merge``/``split``/``erase``.
This module is the *review surface* the design asks for (hygiene doc §8.3): a plan is
previewed and executed as the same artifact, every apply writes an append-only ledger
row with ``plan_id``/expected/actual, and a revert restores what it archived.

Scope of v1, deliberately narrow:

* **executable actions** are only reversible ``archive`` of mechanically identical
  units (same track + scope + canonical digest) and of slot multi-active groups;
* **near duplicates** become ``review`` items, never actions (D5 is review_only);
* nothing is merged or erased by a plan — those stay explicit operator commands.

The plan id is content-addressed over the inputs and the action list, so a plan built
against one ledger state cannot be replayed against another without being refused.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any

from .store import LedgerRow, utc_now

PLAN_SCHEMA = 1
RECIPE_VERSION = "cleanup-v1"
DEFAULT_NEAR_DUP_THRESHOLD = 0.8
DEFAULT_MAX_CANDIDATES = 20
DEFAULT_LEDGER = "~/.dsh/memory-inject/cleanup-ledger.jsonl"

#: Near-duplicate scan is O(n²) per track/scope; bound the window so a manual plan
#: on a 500-entry track stays a few seconds, and say so in the payload.
NEAR_DUP_WINDOW = 60
MIN_BODY_CHARS = 12


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def plan_id_for(inputs: dict[str, Any], actions: list[dict[str, Any]]) -> str:
    """Content-addressed plan id: same inputs + same actions ⇒ same id."""
    digest = hashlib.sha256()
    digest.update(RECIPE_VERSION.encode("utf-8"))
    digest.update(b"\n")
    digest.update(_canonical({"inputs": inputs, "actions": actions}).encode("utf-8"))
    return "sha256:" + digest.hexdigest()


def _five_grams(text: str) -> set[str]:
    body = " ".join(str(text or "").casefold().split())
    if len(body) < 5:
        return set()
    return {body[index:index + 5] for index in range(len(body) - 4)}


def jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _scope_cursor(conn) -> dict[str, Any]:
    row = conn.execute(
        "SELECT MAX(updated_at) AS ts, COUNT(*) AS n FROM units WHERE state='active'"
    ).fetchone()
    return {"newest_updated_at": row["ts"], "active_units": int(row["n"])}


def _in_scope(row: LedgerRow, project: str | None) -> bool:
    if project is None:
        return True
    # Global tracks are shared; project-scoped tracks are narrowed to the project.
    return row.track in ("memory", "user") or row.project == project


def _action(unit: LedgerRow, *, code: str, keep: str | None, reason: str) -> dict[str, Any]:
    return {
        "code": code,
        "kind": "archive",
        "unit_id": unit.id,
        "keep": keep,
        "track": unit.track,
        "scope_key": unit.scope_key,
        "expected": {
            "revision": unit.revision,
            "digest": unit.digest,
            "state": unit.state,
        },
        "reason": reason,
    }


def build_plan(ledger, *, project: str | None = None,
               max_candidates: int = DEFAULT_MAX_CANDIDATES,
               near_dup_threshold: float = DEFAULT_NEAR_DUP_THRESHOLD,
               include_review: bool = True) -> dict[str, Any]:
    """Build a read-only cleanup plan for one scope."""
    if max_candidates < 1:
        raise ValueError("max_candidates_required")
    if not 0.0 < near_dup_threshold <= 1.0:
        raise ValueError("near_dup_threshold_invalid")
    rows = ledger.list_units(state="active", limit=None)
    selected = [row for row in rows if _in_scope(row, project)]

    actions: list[dict[str, Any]] = []
    # D4/D1: identical canonical content in the same track + scope.
    groups: dict[tuple[str, str, str], list[LedgerRow]] = {}
    for row in selected:
        groups.setdefault((row.track, row.scope_key, row.digest), []).append(row)
    for _key, members in sorted(groups.items()):
        if len(members) < 2:
            continue
        ordered = sorted(members, key=lambda item: (item.created_at, item.id), reverse=True)
        keep = ordered[0]
        for victim in ordered[1:]:
            actions.append(_action(
                victim, code="exact_duplicate", keep=keep.id,
                reason="identical canonical content in the same track/scope",
            ))
    # D3: one active unit per slot (a violation here is a real defect).
    slots: dict[tuple[str, str], list[LedgerRow]] = {}
    for row in selected:
        if row.slot:
            slots.setdefault((row.scope_key, row.slot), []).append(row)
    for _key, members in sorted(slots.items()):
        if len(members) < 2:
            continue
        ordered = sorted(members, key=lambda item: (item.created_at, item.id), reverse=True)
        keep = ordered[0]
        for victim in ordered[1:]:
            actions.append(_action(
                victim, code="slot_multi_active", keep=keep.id,
                reason="more than one active unit in the same scope/slot",
            ))

    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for action in actions:
        if action["unit_id"] in seen:
            continue
        seen.add(action["unit_id"])
        unique.append(action)
    actions = sorted(unique, key=lambda item: (item["code"], item["unit_id"]))[:max_candidates]

    review: list[dict[str, Any]] = []
    if include_review:
        buckets: dict[tuple[str, str], list[LedgerRow]] = {}
        for row in selected:
            if len(row.content) >= MIN_BODY_CHARS:
                buckets.setdefault((row.track, row.scope_key), []).append(row)
        for _key, members in sorted(buckets.items()):
            window = members[-NEAR_DUP_WINDOW:]
            shingles = [(row, _five_grams(row.content)) for row in window]
            stop = False
            for index, (left, left_set) in enumerate(shingles):
                for right, right_set in shingles[index + 1:]:
                    if left.digest == right.digest:
                        continue
                    score = jaccard(left_set, right_set)
                    if score >= near_dup_threshold:
                        review.append({
                            "code": "near_duplicate",
                            "unit_ids": [left.id, right.id],
                            "jaccard": round(score, 4),
                            "track": left.track,
                            "scope_key": left.scope_key,
                            "handling": "review_only: merge/split is an operator decision",
                        })
                        if len(review) >= max_candidates:
                            stop = True
                            break
                if stop:
                    break
            if len(review) >= max_candidates:
                break

    inputs = {
        "project": project,
        "max_candidates": max_candidates,
        "near_dup_threshold": round(float(near_dup_threshold), 3),
        "include_review": bool(include_review),
    }
    counts: dict[str, int] = {}
    for action in actions:
        counts[action["code"]] = counts.get(action["code"], 0) + 1
    return {
        "ok": True,
        "schema": PLAN_SCHEMA,
        "recipe": RECIPE_VERSION,
        "plan_id": plan_id_for(inputs, actions),
        "generated_at": utc_now(),
        "inputs": inputs,
        "preconditions": {
            "units": {
                action["unit_id"]: {
                    "revision": action["expected"]["revision"],
                    "digest": action["expected"]["digest"],
                    "scope_key": action["scope_key"],
                }
                for action in actions
            },
            "scope_cursor": _scope_cursor(ledger.conn),
        },
        "actions": actions,
        "review": review,
        "counts": {
            "actions": len(actions),
            "review": len(review),
            "by_code": counts,
            "near_dup_window": NEAR_DUP_WINDOW,
        },
    }


def _validate_action(ledger, action: dict[str, Any]) -> LedgerRow:
    if not isinstance(action, dict) or action.get("kind") != "archive":
        raise ValueError("cleanup_action_invalid")
    unit_id = str(action.get("unit_id") or "")
    row = ledger.get_unit(unit_id)
    if row is None:
        raise ValueError("plan_stale")
    expected = action.get("expected") or {}
    if (row.state != expected.get("state")
            or row.revision != expected.get("revision")
            or row.digest != expected.get("digest")):
        raise ValueError("plan_stale")
    return row


def apply_plan(ledger, plan: dict[str, Any], *, actor: str = "owner",
               ledger_path: str = DEFAULT_LEDGER,
               write_ledger: bool = True) -> dict[str, Any]:
    """Execute one saved plan after re-deriving it from the current ledger."""
    if not isinstance(plan, dict) or plan.get("recipe") != RECIPE_VERSION:
        raise ValueError("cleanup_plan_unknown")
    actions = plan.get("actions")
    if not isinstance(actions, list):
        raise ValueError("cleanup_plan_invalid")
    inputs = plan.get("inputs") or {}
    fresh = build_plan(
        ledger,
        project=inputs.get("project"),
        max_candidates=int(inputs.get("max_candidates") or DEFAULT_MAX_CANDIDATES),
        near_dup_threshold=float(inputs.get("near_dup_threshold") or DEFAULT_NEAR_DUP_THRESHOLD),
        include_review=bool(inputs.get("include_review", True)),
    )
    if fresh["plan_id"] != plan.get("plan_id"):
        raise ValueError("plan_stale")
    # Validate every target before the first write: a partial cleanup is worse than
    # a refused one.
    rows = [_validate_action(ledger, action) for action in actions]
    applied: list[dict[str, Any]] = []
    for action, row in zip(actions, rows):
        result = ledger.archive(row.id, actor=actor, reason=f"cleanup {plan['plan_id']}")
        applied.append({
            "unit_id": row.id,
            "code": action["code"],
            "expected": action["expected"],
            "actual": {"state": result["state"], "from_state": result.get("from_state")},
        })
    record = {
        "ts": utc_now(),
        "action": "apply",
        "plan_id": plan["plan_id"],
        "actor": actor,
        "inputs": inputs,
        "applied": applied,
    }
    if write_ledger:
        append_ledger_record(ledger_path, record)
    return {
        "ok": True,
        "plan_id": plan["plan_id"],
        "applied": applied,
        "counts": {"applied": len(applied)},
        "ledger": os.path.expanduser(ledger_path),
        "record": record,
    }


def revert_plan(ledger, plan_id: str, *, actor: str = "owner",
                ledger_path: str = DEFAULT_LEDGER,
                write_ledger: bool = True) -> dict[str, Any]:
    """Undo the latest apply of ``plan_id`` by restoring the units it archived."""
    records = _read_ledger(ledger_path)
    applies = [row for row in records
               if row.get("action") == "apply" and row.get("plan_id") == plan_id]
    if not applies:
        raise ValueError("cleanup_apply_not_found")
    record = applies[-1]
    restored: list[dict[str, Any]] = []
    for item in record.get("applied") or []:
        unit_id = str(item.get("unit_id") or "")
        row = ledger.get_unit(unit_id)
        if row is None or row.state != "archived":
            raise ValueError("revert_conflict")
        expected = item.get("expected") or {}
        if row.revision != expected.get("revision") or row.digest != expected.get("digest"):
            raise ValueError("revert_conflict")
        result = ledger.restore(unit_id, actor=actor, reason=f"cleanup revert {plan_id}")
        restored.append({"unit_id": unit_id, "state": result["state"]})
    record = {
        "ts": utc_now(), "action": "revert", "plan_id": plan_id, "actor": actor,
        "restored": restored,
    }
    if write_ledger:
        append_ledger_record(ledger_path, record)
    return {
        "ok": True,
        "plan_id": plan_id,
        "restored": restored,
        "counts": {"restored": len(restored)},
        "ledger": os.path.expanduser(ledger_path),
        "record": record,
    }


def append_ledger_record(path: str, row: dict[str, Any]) -> None:
    target = os.path.expanduser(path)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _read_ledger(path: str) -> list[dict[str, Any]]:
    target = os.path.expanduser(path)
    try:
        with open(target, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]
    except FileNotFoundError:
        return []
