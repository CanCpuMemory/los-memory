"""Working-context bundle (B4): a bounded, provenance-carrying read surface.

What this is **not**: a summary generator. It selects canonical ledger units that
are already in scope, budgets them with a stated estimator, and hands every item a
source revision plus an ``expand`` handle. B4's handoff/summary layer is built on
top of this, not inside it.

The contract it implements (``docs/design/memory-retrieval-pipeline.md``):

* **Bounded** — a default 2,000-token budget, a hard 6,000 cap. The budgeted object
  is the ``rendered`` summary block (the lines an injector would emit), charged per
  emitted line; the JSON's metadata (ids, omitted lists) is bounded separately.
  Charging the stored body instead is the mistake that once dropped 130 entries.
* **Traceable** — every item carries ``unit_id``, ``revision_id``, ``revision`` and
  ``digest`` from the *same* joined row; ``expand`` names the one command that
  reads the body. An item without a source revision is dropped and named, never
  emitted with a null source.
* **Invalidatable** — ``generation_key`` covers the recipe, budget, scope,
  principal, task, the exact source revisions, the project-map digest, an event
  cursor (append-only ``events``), the open-conflict id set, today's daily count
  and a canonical change cursor. ``check_bundle`` re-derives it and classifies
  every source as ``ok`` / ``changed`` / ``retired`` / ``missing``.
* **Consistent** — the whole build (and the whole check) runs inside one SQLite
  read snapshot, so a concurrent ``replace`` cannot make one entry's summary come
  from revision 1 while its ``revision_id`` points at revision 2.
* **Scoped** — project/branch filtering reuses ``list_units`` (the same SQL the
  rest of the ledger uses); a bundle for project A never contains project B's KEY
  facts.
* **Honest about limits** — there is no privacy/principal column yet, so
  ``principal`` is part of the key but cannot filter rows; that is reported as a
  named degradation rather than implied.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Iterator

from .evolve_md import parse_entry
from .path_alias import DEFAULT_ALIAS_MAP, canonical_cwd
from .registry import DEFAULT_REGISTRY, project_hash
from .snapshot import resolve_git_branch

BUNDLE_SCHEMA = 1
RECIPE_VERSION = "bundle-v1"

DEFAULT_MAX_TOKENS = 2_000
HARD_MAX_TOKENS = 6_000
DEFAULT_SUMMARY_CHARS = 160

#: Candidate caps before budgeting, so a huge track cannot make ordering expensive.
RECENT_PROJECT_LIMIT = 40
RECENT_GLOBAL_LIMIT = 200

#: Metadata lists are capped too: without this, "omitted" can grow without bound
#: and the JSON stops being a bounded artifact even when the rendered block is.
OMITTED_ID_LIMIT = 200
CONFLICT_ID_LIMIT = 50

#: Token estimator: one token per CJK character, one per four other characters.
#: Conservative for English, roughly right for zh; it is **not** a model tokenizer,
#: so every payload reports the estimator string instead of implying exactness.
ESTIMATOR = "cjk=1 token/char, other=ceil(chars/4); not a model tokenizer"

_CJK_RANGES = (
    (0x3040, 0x30FF),   # Hiragana + Katakana
    (0x3400, 0x4DBF),   # CJK Extension A
    (0x4E00, 0x9FFF),   # CJK Unified Ideographs
    (0xAC00, 0xD7AF),   # Hangul syllables
    (0xF900, 0xFAFF),   # CJK compatibility ideographs
    (0xFF00, 0xFFEF),   # Full-width forms
)


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(low <= code <= high for low, high in _CJK_RANGES)


def estimate_tokens(text: str) -> int:
    """Estimate tokens for one emitted string (see :data:`ESTIMATOR`)."""
    body = str(text or "")
    if not body:
        return 0
    cjk = sum(1 for ch in body if _is_cjk(ch))
    other = len(body) - cjk
    return cjk + (other + 3) // 4


@dataclass
class BundleOptions:
    cwd: str = field(default_factory=os.getcwd)
    branch: str | None = None
    project: str | None = None
    task: str | None = None
    principal: str = "owner"
    max_tokens: int = DEFAULT_MAX_TOKENS
    summary_chars: int = DEFAULT_SUMMARY_CHARS
    project_map_path: str = DEFAULT_REGISTRY
    alias_map: str | None = DEFAULT_ALIAS_MAP


@contextlib.contextmanager
def _snapshot(conn) -> Iterator[None]:
    """One read snapshot for the whole build/check (nested calls are no-ops)."""
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN")
    try:
        yield
    except BaseException:
        if started:
            conn.execute("ROLLBACK")
        raise
    else:
        if started:
            conn.execute("COMMIT")


def _summary(content: str, limit: int) -> str:
    entry = parse_entry(content)
    text = (entry.summary or "").strip()
    if not text:
        body = (entry.body or "").strip()
        text = body.splitlines()[0].strip() if body else ""
    return text[:limit]


def _project_map_digest(path: str) -> str:
    try:
        with open(os.path.expanduser(path), "rb") as fh:
            return "sha256:" + hashlib.sha256(fh.read()).hexdigest()[:16]
    except OSError:
        return "absent"


def _scope_cursor(conn) -> dict[str, Any]:
    row = conn.execute(
        "SELECT MAX(updated_at) AS ts, COUNT(*) AS n FROM units WHERE state='active'"
    ).fetchone()
    return {"newest_updated_at": row["ts"], "active_units": int(row["n"])}


def _event_cursor(conn) -> dict[str, Any]:
    row = conn.execute("SELECT MAX(id) AS mid, MAX(at) AS mat FROM events").fetchone()
    return {"max_event_id": int(row["mid"] or 0), "max_event_at": row["mat"]}


def _generation_key(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _render(unit_id: str, summary: str, track: str, revision: int) -> str:
    return f"- [{unit_id}] ({track} r{revision}) {summary}"


def build_bundle(ledger, options: BundleOptions) -> dict[str, Any]:
    """Assemble one bounded bundle from the ledger's active units."""
    with _snapshot(ledger.conn):
        return _build_bundle(ledger, options)


def _build_bundle(ledger, options: BundleOptions) -> dict[str, Any]:
    conn = ledger.conn
    max_tokens = int(options.max_tokens)
    if max_tokens < 1:
        raise ValueError("max_tokens_required")
    clamped = max_tokens > HARD_MAX_TOKENS
    budget = min(max_tokens, HARD_MAX_TOKENS)

    raw_project = options.project
    if raw_project is not None and not str(raw_project).strip():
        # A blank project must not silently degrade to "no filter": that would mix
        # every project's KEY track into one bundle.
        raise ValueError("project_required")
    cwd_raw = os.path.abspath(os.path.expanduser(options.cwd))
    cwd, aliased_from, alias_reason = canonical_cwd(cwd_raw, options.alias_map)
    project = ledger.resolve_project(raw_project) if raw_project else project_hash(cwd)
    branch = options.branch if options.branch is not None else resolve_git_branch(cwd)
    degraded: list[str] = []
    if alias_reason:
        degraded.append(alias_reason)
    if branch is None:
        degraded.append("branch_unresolved")
    # No privacy column exists yet: say so instead of pretending principal scoped it.
    degraded.append("principal_not_enforced")

    def active(track: str, *, scoped: bool, limit: int | None = None):
        return ledger.list_units(
            track=track,
            project=project if scoped else None,
            branch=branch if (scoped and track == "key") else None,
            state="active",
            limit=limit,
            newest_first=True,
        )

    groups = [
        ("preferences", active("user", scoped=False)),
        ("project_facts", active("key", scoped=True)),
        ("global_facts", active("memory", scoped=False, limit=RECENT_GLOBAL_LIMIT)),
        ("recent_project", active("project", scoped=True, limit=RECENT_PROJECT_LIMIT)),
    ]
    today = _dt.datetime.now().astimezone().date().isoformat()
    daily_count = len(ledger.list_units(
        track="daily", state="active", day=today, limit=None))

    entries: list[dict[str, Any]] = []
    sections: dict[str, dict[str, int]] = {}
    omitted_ids: list[str] = []
    remaining = budget
    for name, rows in groups:
        emitted = skipped = 0
        for row in rows:
            summary = _summary(row.content, options.summary_chars)
            line = _render(row.id, summary, row.track, row.revision)
            cost = estimate_tokens(line) + 5  # separator/metadata overhead
            if not row.revision_id:
                # B4 requires a source revision; never emit an untraceable claim.
                skipped += 1
                omitted_ids.append(row.id)
                degraded.append(f"source_unresolved:{row.id}")
                continue
            if cost > remaining:
                skipped += 1
                omitted_ids.append(row.id)
                continue
            entries.append({
                "unit_id": row.id,
                "section": name,
                "track": row.track,
                "revision": row.revision,
                "revision_id": row.revision_id,
                "digest": row.digest,
                "summary": summary,
                "cost_tokens": cost,
                "expand": f"mem expand --id {row.id}",
            })
            remaining -= cost
            emitted += 1
        sections[name] = {"count": len(rows), "emitted": emitted, "omitted": skipped}

    used = sum(int(entry["cost_tokens"]) for entry in entries)
    remaining = budget - used
    rendered = "\n".join(
        _render(entry["unit_id"], entry["summary"], entry["track"], entry["revision"])
        for entry in entries
    )
    conflicts = ledger.list_conflicts()["open"]
    conflict_ids = sorted(str(item.get("conflict_id")) for item in conflicts)
    cursor = _scope_cursor(conn)
    events = _event_cursor(conn)
    map_digest = _project_map_digest(options.project_map_path)
    key_payload = {
        "recipe": RECIPE_VERSION,
        "budget_tokens": budget,
        "cwd": cwd,
        "project": project,
        "branch": branch,
        "principal": options.principal,
        "task": options.task,
        "sources": sorted(
            [entry["unit_id"], entry["revision"], entry["digest"]]
            for entry in entries
        ),
        "project_map_digest": map_digest,
        "scope_cursor": cursor,
        "event_cursor": events,
        "conflicts": conflict_ids,
        "daily": {"date": today, "count": daily_count},
    }
    generation_key = _generation_key(key_payload)
    omitted_public = omitted_ids[:OMITTED_ID_LIMIT]
    return {
        "ok": True,
        "schema": BUNDLE_SCHEMA,
        "recipe": RECIPE_VERSION,
        "cwd": cwd,
        "cwd_raw": cwd_raw,
        "cwd_aliased_from": aliased_from,
        "project": project,
        "branch": branch,
        "branch_filtered": options.branch is not None or branch is not None,
        "task": options.task,
        "principal": options.principal,
        "budget": {
            "max_tokens": max_tokens,
            "effective_tokens": budget,
            "hard_cap": HARD_MAX_TOKENS,
            "clamped": clamped,
            "used_tokens": used,
            "remaining_tokens": remaining,
            "rendered_tokens": estimate_tokens(rendered),
            "estimator": ESTIMATOR,
        },
        "rendered": rendered,
        "sections": sections,
        "entries": entries,
        "omitted": {
            "count": len(omitted_ids),
            "unit_ids": omitted_public,
            "truncated_ids": max(0, len(omitted_ids) - len(omitted_public)),
            "hint": "read a body with `mem expand --id <unit_id>`",
        },
        "daily": {"date": today, "count": daily_count},
        "conflicts": {
            "open": len(conflicts),
            "ids": conflict_ids[:CONFLICT_ID_LIMIT],
            "truncated_ids": max(0, len(conflict_ids) - CONFLICT_ID_LIMIT),
        },
        "degraded": sorted(set(degraded)),
        "invalidation": {
            "generation_key": generation_key,
            "recipe": RECIPE_VERSION,
            "budget_tokens": budget,
            "scope_cursor": cursor,
            "event_cursor": events,
            "project_map_digest": map_digest,
            "project_map_path": options.project_map_path,
            "sources": [
                {"unit_id": entry["unit_id"], "revision": entry["revision"],
                 "digest": entry["digest"]}
                for entry in entries
            ],
            "invalidates_on": [
                "source_revision", "withdrawal_or_archive", "project_map_change",
                "canonical_change_cursor", "new_event", "open_conflict_change",
                "daily_rollover", "recipe_or_budget_change",
            ],
        },
    }


def check_bundle(ledger, previous: dict[str, Any]) -> dict[str, Any]:
    """Re-derive the generation key and classify every source of a saved bundle."""
    with _snapshot(ledger.conn):
        return _check_bundle(ledger, previous)


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _check_bundle(ledger, previous: dict[str, Any]) -> dict[str, Any]:
    _require(isinstance(previous, dict), "bundle_not_an_object")
    _require(previous.get("recipe") == RECIPE_VERSION, "bundle_recipe_unknown")
    invalidation = previous.get("invalidation")
    _require(isinstance(invalidation, dict), "bundle_invalidation_missing")
    sources = invalidation.get("sources")
    entries = previous.get("entries")
    _require(isinstance(sources, list), "bundle_sources_missing")
    _require(isinstance(entries, list), "bundle_entries_missing")
    _require(len(entries) == len(sources), "bundle_entries_sources_mismatch")
    conn = ledger.conn
    for entry in entries:
        revision_id = entry.get("revision_id") if isinstance(entry, dict) else None
        _require(isinstance(revision_id, str) and bool(revision_id), "bundle_source_corrupt")
        row = conn.execute(
            "SELECT unit_id, revision, digest FROM revisions WHERE revision_id=?",
            (revision_id,),
        ).fetchone()
        if row is None:
            # A physically erased unit takes its revisions with it; that is the
            # legitimate ``missing`` case. A missing revision for a unit that still
            # exists is corruption, not a lifecycle state.
            unit = conn.execute(
                "SELECT 1 FROM units WHERE id=?", (str(entry.get("unit_id")),)
            ).fetchone()
            _require(unit is None, "bundle_source_corrupt")
            continue
        _require(str(row["unit_id"]) == str(entry.get("unit_id"))
                 and int(row["revision"]) == int(entry.get("revision") or -1)
                 and str(row["digest"]) == str(entry.get("digest")),
                 "bundle_source_corrupt")

    checked: list[dict[str, Any]] = []
    degraded: list[str] = []
    for source in sources:
        unit_id = str(source.get("unit_id") or "")
        expected_revision = int(source.get("revision") or -1)
        expected_digest = source.get("digest")
        row = ledger.get_unit(unit_id) if unit_id else None
        if row is None:
            checked.append({"unit_id": unit_id, "state": "missing"})
            continue
        if row.state != "active":
            checked.append({"unit_id": unit_id, "state": "retired",
                            "unit_state": row.state})
            continue
        if row.revision != expected_revision or row.digest != expected_digest:
            checked.append({"unit_id": unit_id, "state": "changed",
                            "revision": row.revision, "expected_revision": expected_revision})
            continue
        checked.append({"unit_id": unit_id, "state": "ok"})
    counts: dict[str, int] = {}
    for item in checked:
        counts[item["state"]] = counts.get(item["state"], 0) + 1

    current_key = None
    reasons: list[str] = []
    if not previous.get("cwd") or not previous.get("project"):
        degraded.append("bundle_scope_missing_from_file")
    else:
        options = BundleOptions(
            cwd=str(previous.get("cwd")),
            branch=previous.get("branch"),
            project=previous.get("project"),
            task=previous.get("task"),
            principal=str(previous.get("principal") or "owner"),
            max_tokens=int((previous.get("budget") or {}).get("max_tokens") or DEFAULT_MAX_TOKENS),
            # ``cwd`` is already canonical, and the project-map path is recorded,
            # so the rebuild must not reintroduce this machine's alias table.
            alias_map=None,
            project_map_path=str(
                invalidation.get("project_map_path") or DEFAULT_REGISTRY),
        )
        fresh = _build_bundle(ledger, options)
        current_key = (fresh.get("invalidation") or {}).get("generation_key")
        if current_key != invalidation.get("generation_key"):
            reasons.append("generation_key")
        if (fresh.get("invalidation") or {}).get("project_map_digest") != invalidation.get("project_map_digest"):
            reasons.append("project_map_change")
        fresh_ids = {
            item["unit_id"]
            for item in (fresh.get("invalidation") or {}).get("sources") or []
        }
        old_ids = {str(source.get("unit_id")) for source in sources}
        if fresh_ids != old_ids:
            reasons.append("source_set")
        if (fresh.get("invalidation") or {}).get("scope_cursor") != invalidation.get("scope_cursor"):
            reasons.append("canonical_change_cursor")
    if counts.get("changed"):
        reasons.append("source_revision")
    if counts.get("retired"):
        reasons.append("withdrawal_or_archive")
    if counts.get("missing"):
        reasons.append("source_missing")
    valid = bool(current_key) and not reasons and counts.get("ok", 0) == len(checked)
    return {
        "ok": True,
        "schema": BUNDLE_SCHEMA,
        "valid": valid,
        "stale": not valid,
        "generation_key": invalidation.get("generation_key"),
        "current_generation_key": current_key,
        "sources": checked,
        "counts": counts,
        "reasons": sorted(set(reasons)),
        "degraded": degraded,
    }
