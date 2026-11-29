"""Handoff (B4): a validated continuation record whose claims resolve to revisions.

A handoff is **authored**, not generated: the goal, completed evidence, remaining
steps, failures/constraints and source threads come from the finished task. What
this module adds is the part a prose note cannot provide:

* every completed claim's evidence is resolved against the ledger to a
  ``revision_id``/``revision``/``digest`` — a claim with no live evidence is moved
  to the low-confidence section instead of being silently trusted;
* a ``generation_key`` over the goal, evidence revisions, code revision and source
  threads, so a receiver can tell whether the handoff still describes reality;
* ``check_handoff`` re-resolves everything and reports ``ok/changed/retired/missing``
  per evidence and ``ok/missing/unverified`` for the referenced code revision
  (``git rev-parse``; a missing repo is "unverified", not "wrong").

No canonical memory is written; a handoff is a derived, checkable artifact.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from typing import Any

from .bundle import _snapshot

HANDOFF_SCHEMA = 1
RECIPE_VERSION = "handoff-v1"

#: A handoff is read by a human/agent, not injected under a token budget, so the
#: only size guard is on the evidence list per claim (a claim citing 500 units is
#: a data dump, not a handoff).
MAX_EVIDENCE_PER_CLAIM = 50


def _text(value: Any, reason: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(reason)
    return text


def _strings(value: Any, reason: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(reason)
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(reason)
        out.append(item.strip())
    return out


def normalize(raw: Any) -> dict[str, Any]:
    """Validate the authored input and return a normalized structure."""
    if not isinstance(raw, dict):
        raise ValueError("handoff_not_an_object")
    goal = _text(raw.get("goal"), "handoff_goal_required")
    completed_raw = raw.get("completed") or []
    if not isinstance(completed_raw, list):
        raise ValueError("handoff_completed_invalid")
    completed: list[dict[str, Any]] = []
    for item in completed_raw:
        if not isinstance(item, dict):
            raise ValueError("handoff_completed_invalid")
        claim = _text(item.get("claim"), "handoff_claim_required")
        evidence = item.get("evidence") or []
        if isinstance(evidence, str):
            evidence = [evidence]
        if not isinstance(evidence, list):
            raise ValueError("handoff_evidence_invalid")
        ids: list[str] = []
        for entry in evidence:
            # Accept both the authored form (ids) and a build envelope being fed
            # back through `--from-file` (evidence objects with unit_id).
            unit_id = str(entry.get("unit_id") if isinstance(entry, dict) else entry).strip()
            if unit_id:
                ids.append(unit_id)
        if len(ids) > MAX_EVIDENCE_PER_CLAIM:
            raise ValueError("handoff_evidence_too_large")
        completed.append({"claim": claim, "evidence": ids})
    code = raw.get("code_revision")
    if code is not None:
        if not isinstance(code, dict):
            raise ValueError("handoff_code_revision_invalid")
        repo = str(code.get("repo") or "").strip() or None
        revision = str(code.get("revision") or code.get("requested_revision")
                       or "").strip() or None
        if not revision:
            raise ValueError("handoff_code_revision_invalid")
        if repo:
            # A relative repo would resolve against the receiver's cwd, not the
            # author's; pin it now and store the absolute path.
            repo = os.path.abspath(os.path.expanduser(repo))
        code = {"repo": repo, "revision": revision}
    return {
        "goal": goal,
        "project": str(raw.get("project") or "").strip() or None,
        "branch": str(raw.get("branch") or "").strip() or None,
        "completed": completed,
        "remaining": _strings(raw.get("remaining"), "handoff_remaining_invalid"),
        "failures": _strings(raw.get("failures"), "handoff_failures_invalid"),
        "constraints": _strings(raw.get("constraints"), "handoff_constraints_invalid"),
        "threads": _strings(raw.get("threads"), "handoff_threads_invalid"),
        "code_revision": code,
    }


def _resolve_evidence(ledger, ids: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for unit_id in ids:
        if unit_id in seen:
            continue
        seen.add(unit_id)
        row = ledger.get_unit(unit_id)
        if row is None:
            out.append({"unit_id": unit_id, "state": "missing"})
            continue
        if row.state != "active":
            out.append({"unit_id": unit_id, "state": "retired", "unit_state": row.state})
            continue
        out.append({
            "unit_id": unit_id,
            "state": "ok",
            "revision": row.revision,
            "revision_id": row.revision_id,
            "digest": row.digest,
        })
    return out


def verify_code_revision(repo: str | None, revision: str | None) -> dict[str, Any]:
    """Resolve ``revision`` in ``repo`` with git; never guess."""
    if not revision:
        return {"status": "absent"}
    if not repo:
        return {"status": "unverified", "reason": "repo_not_given"}
    repo = os.path.abspath(os.path.expanduser(repo))
    if not os.path.isdir(repo):
        return {"status": "unverified", "reason": "repo_missing", "repo": repo}
    def _git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", repo, *args], capture_output=True,
                              text=True, timeout=5)
    try:
        # A directory that is not a git work tree is "cannot verify", not "the
        # commit is missing" — the two have different consequences.
        inside = _git("rev-parse", "--git-dir")
        if inside.returncode != 0:
            return {"status": "unverified", "reason": "not_a_git_repo",
                    "repo": repo, "revision": revision}
        proc = _git("rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}")
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "unverified", "reason": f"git_failed:{type(exc).__name__}",
                "repo": repo, "revision": revision}
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return {"status": "missing", "repo": repo, "revision": revision}
    return {"status": "ok", "repo": repo, "revision": revision,
            "commit": (proc.stdout or "").strip()}


def _code_key(code: Any) -> dict[str, Any] | None:
    """Stable projection of the code reference: what was asked, what it resolved to."""
    if not isinstance(code, dict):
        return None
    requested = code.get("requested_revision") or code.get("revision")
    commit = code.get("commit")
    if not requested and not commit:
        return None
    return {"requested_revision": requested, "commit": commit}


def _key_payload(handoff: dict[str, Any]) -> dict[str, Any]:
    claims = []
    for claim in handoff.get("completed") or []:
        claims.append({
            "claim": claim.get("claim"),
            "evidence": [
                {"unit_id": item.get("unit_id"), "state": item.get("state"),
                 "revision": item.get("revision"), "digest": item.get("digest")}
                for item in claim.get("evidence") or []
            ],
        })
    return {
        "recipe": RECIPE_VERSION,
        "goal": handoff.get("goal"),
        "project": handoff.get("project"),
        "branch": handoff.get("branch"),
        # Claim text and its per-claim evidence binding are part of the contract:
        # flattening the evidence would let a hand-edited claim pass the key.
        "claims": claims,
        "remaining": handoff.get("remaining") or [],
        "failures": handoff.get("failures") or [],
        "constraints": handoff.get("constraints") or [],
        "code_revision": _code_key(handoff.get("code_revision")),
        "threads": sorted(handoff.get("threads") or []),
    }


def generation_key(handoff: dict[str, Any]) -> str:
    canonical = json.dumps(_key_payload(handoff), ensure_ascii=False,
                           sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _render(handoff: dict[str, Any]) -> str:
    lines = [f"# Handoff: {handoff['goal']}"]
    meta = []
    if handoff.get("project"):
        meta.append(f"project={handoff['project']}")
    if handoff.get("branch"):
        meta.append(f"branch={handoff['branch']}")
    code = handoff.get("code_revision") or {}
    if code.get("revision"):
        # The document references a revision; whether *this* host can resolve it is
        # a check-time fact, not part of the handoff text.
        meta.append(f"code={code.get('repo') or '-'}@{code['revision']}")
    if meta:
        lines.append(" · ".join(meta))
    verified = [c for c in handoff["completed"] if c["status"] == "verified"]
    unverified = [c for c in handoff["completed"] if c["status"] != "verified"]
    lines.append("")
    lines.append(f"## 已完成（有来源，{len(verified)}）")
    if not verified:
        lines.append("- （无）")
    for claim in verified:
        handles = "; ".join(
            f"[{e['unit_id']}] r{e['revision']} `mem expand --id {e['unit_id']}`"
            for e in claim["evidence"] if e["state"] == "ok"
        )
        lines.append(f"- {claim['claim']} — {handles}")
    lines.append("")
    lines.append(f"## 待验证（不可作为高可信，{len(unverified)}）")
    if not unverified:
        lines.append("- （无）")
    for claim in unverified:
        reason = claim.get("reason") or "missing_evidence"
        states = ", ".join(f"{e['unit_id']}:{e['state']}" for e in claim["evidence"]) or "无证据"
        lines.append(f"- {claim['claim']} — {reason}（{states}）")
    for title, key in (("未完成", "remaining"), ("失败与约束", "failures"),
                       ("约束", "constraints"), ("来源 threads", "threads")):
        values = handoff.get(key) or []
        if not values:
            continue
        lines.append("")
        lines.append(f"## {title}")
        lines.extend(f"- {value}" for value in values)
    lines.append("")
    lines.append(f"<!-- generation_key: {handoff['invalidation']['generation_key']} -->")
    return "\n".join(lines)


def build_handoff(ledger, raw: Any) -> dict[str, Any]:
    """Resolve the authored handoff against the ledger and render it."""
    with _snapshot(ledger.conn):
        return _build_handoff(ledger, raw)


def _build_handoff(ledger, raw: Any) -> dict[str, Any]:
    data = normalize(raw)
    degraded: list[str] = []
    completed: list[dict[str, Any]] = []
    for claim in data["completed"]:
        evidence = _resolve_evidence(ledger, claim["evidence"])
        if not evidence:
            status, reason = "unverified", "no_evidence"
        elif any(item["state"] != "ok" for item in evidence):
            status, reason = "unverified", "missing_evidence"
        else:
            status, reason = "verified", None
        completed.append({
            "claim": claim["claim"],
            "status": status,
            "reason": reason,
            "evidence": evidence,
        })
    code = None
    if data["code_revision"]:
        code = verify_code_revision(data["code_revision"].get("repo"),
                                    data["code_revision"].get("revision"))
        code["requested_revision"] = data["code_revision"]["revision"]
        if code["status"] != "ok":
            degraded.append(f"code_revision_{code['status']}")
    for claim in completed:
        if claim["status"] != "verified":
            degraded.append(f"claim_{claim['status']}")
    handoff = {
        "ok": True,
        "schema": HANDOFF_SCHEMA,
        "recipe": RECIPE_VERSION,
        "goal": data["goal"],
        "project": data["project"],
        "branch": data["branch"],
        "completed": completed,
        "remaining": data["remaining"],
        "failures": data["failures"],
        "constraints": data["constraints"],
        "threads": data["threads"],
        "code_revision": code,
        "degraded": sorted(set(degraded)),
    }
    handoff["invalidation"] = {
        "generation_key": generation_key(handoff),
        "recipe": RECIPE_VERSION,
        "evidence": [
            {"unit_id": item["unit_id"], "state": item["state"],
             "revision": item.get("revision"), "digest": item.get("digest")}
            for claim in completed for item in claim["evidence"]
        ],
        "invalidates_on": ["evidence_revision", "evidence_withdrawal",
                           "code_revision_change", "goal_or_thread_change"],
    }
    handoff["rendered"] = _render(handoff)
    return handoff


def _classify(ledger, recorded: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Re-resolve one recorded evidence item; never trust its stored state.

    Returns ``(classification, current_entry)``. The classification is for the
    report (``ok/changed/retired/missing/corrupt``); the current entry uses what
    the ledger says *now* (an active unit is ``ok`` with its new revision), so the
    key derived from it equals a fresh build of the same authored input.
    """
    conn = ledger.conn
    unit_id = str(recorded.get("unit_id") or "")
    recorded_state = recorded.get("state")
    row = ledger.get_unit(unit_id) if unit_id else None
    if recorded_state == "ok":
        revision_id = recorded.get("revision_id")
        revision = conn.execute(
            "SELECT unit_id, revision, digest FROM revisions WHERE revision_id=?",
            (str(revision_id or ""),),
        ).fetchone() if revision_id else None
        if revision is None:
            state = "missing" if row is None else "corrupt"
            return state, {"unit_id": unit_id, "state": state}
        if str(revision["unit_id"]) != unit_id:
            # A real revision_id, but belonging to another unit — the check must
            # not accept it just because revision/digest happen to match.
            return "corrupt", {"unit_id": unit_id, "state": "corrupt"}
        if (int(revision["revision"]) != int(recorded.get("revision") or -1)
                or str(revision["digest"]) != str(recorded.get("digest"))):
            return "corrupt", {"unit_id": unit_id, "state": "corrupt"}
        if row is None:
            return "missing", {"unit_id": unit_id, "state": "missing"}
        if row.state != "active":
            return "retired", {"unit_id": unit_id, "state": "retired"}
        classification = "ok" if (row.revision == recorded.get("revision")
                                  and row.digest == recorded.get("digest")) else "changed"
        return classification, {
            "unit_id": unit_id, "state": "ok", "revision": row.revision,
            "revision_id": row.revision_id, "digest": row.digest,
        }
    if row is None:
        return "missing", {"unit_id": unit_id, "state": "missing"}
    if row.state != "active":
        return "retired", {"unit_id": unit_id, "state": "retired"}
    classification = "ok" if (row.revision == recorded.get("revision")
                              and row.digest == recorded.get("digest")) else "changed"
    return classification, {
        "unit_id": unit_id, "state": "ok", "revision": row.revision,
        "revision_id": row.revision_id, "digest": row.digest,
    }


def check_handoff(ledger, previous: dict[str, Any]) -> dict[str, Any]:
    """Re-resolve evidence and the code revision; compare the generation key."""
    with _snapshot(ledger.conn):
        return _check_handoff(ledger, previous)


def _check_handoff(ledger, previous: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(previous, dict) or previous.get("recipe") != RECIPE_VERSION:
        raise ValueError("handoff_recipe_unknown")
    if not isinstance(previous.get("completed"), list):
        raise ValueError("handoff_completed_invalid")
    reasons: list[str] = []
    degraded: list[str] = list(previous.get("degraded") or [])
    checked: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    current_claims: list[dict[str, Any]] = []
    for claim in previous.get("completed") or []:
        evidence: list[dict[str, Any]] = []
        for recorded in claim.get("evidence") or []:
            state, entry = _classify(ledger, recorded)
            checked.append({"unit_id": entry["unit_id"],
                            "recorded_state": recorded.get("state"),
                            "state": state})
            counts[state] = counts.get(state, 0) + 1
            evidence.append(entry)
            if recorded.get("state") == "ok" and state != "ok":
                reasons.append(f"evidence_{state}")
        if not evidence:
            status, reason = "unverified", "no_evidence"
        elif any(item["state"] != "ok" for item in evidence):
            status, reason = "unverified", "missing_evidence"
        else:
            status, reason = "verified", None
        current_claims.append({
            "claim": claim.get("claim"),
            "status": status,
            "reason": reason,
            "evidence": evidence,
        })
        if status != claim.get("status") or reason != claim.get("reason"):
            # Status is derived, not authored: a hand edit that flips it is drift.
            reasons.append("claim_status_changed")
    if counts.get("corrupt"):
        reasons.append("evidence_corrupt")
    recorded_code = previous.get("code_revision") or {}
    current_code = dict(recorded_code)
    requested = recorded_code.get("requested_revision") or recorded_code.get("revision")
    if requested:
        verified = verify_code_revision(recorded_code.get("repo"), requested)
        current_code["status"] = verified["status"]
        current_code["requested_revision"] = requested
        if verified["status"] == "ok":
            current_code["commit"] = verified["commit"]
            current_code["revision"] = verified.get("revision")
        elif verified["status"] == "unverified":
            degraded.append(f"code_revision_{verified.get('reason') or 'unverified'}")
        elif verified["status"] == "missing" and recorded_code.get("status") == "ok":
            reasons.append("code_revision_missing")
        if (recorded_code.get("status") == "ok" and verified["status"] == "ok"
                and recorded_code.get("commit") != verified["commit"]):
            reasons.append("code_revision_changed")
    current = {**previous, "completed": current_claims, "code_revision": current_code}
    current_key = generation_key(current)
    recorded_key = (previous.get("invalidation") or {}).get("generation_key")
    if current_key != recorded_key:
        reasons.append("generation_key")
    current["invalidation"] = {
        **(previous.get("invalidation") or {}),
        "generation_key": current_key,
    }
    if (previous.get("rendered")
            and "generation_key" not in reasons
            and "claim_status_changed" not in reasons
            and _render(current) != previous["rendered"]):
        reasons.append("rendered_mismatch")
    valid = not reasons and bool(current_key)
    return {
        "ok": True,
        "schema": HANDOFF_SCHEMA,
        "valid": valid,
        "stale": not valid,
        "generation_key": recorded_key,
        "current_generation_key": current_key,
        "evidence": checked,
        "counts": counts,
        "reasons": sorted(set(reasons)),
        "degraded": sorted(set(degraded)),
    }
