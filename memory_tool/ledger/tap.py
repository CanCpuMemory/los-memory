"""Query tap: what agents actually ask the ledger, as countable events.

Why this exists (2026-12-01). B6 (moving the read path) is gated on ">= 30 real
queries per form", and six weeks of comparison produced **two** samples: nothing
recorded what was actually asked, so the gate could only be estimated from
offline corpora. This module turns each `mem search` into one JSONL row — time,
source, query, form, hit count — so the gate is measured instead of guessed.

Rules, each with a measured failure behind it:

* **Local and bounded.** One JSONL file beside the ledger it belongs to, mode
  `0600`, capped (oldest half dropped on overflow). Nothing leaves the machine.
* **Deduplicated.** The same ``(source, query)`` inside ``DEDUPE_WINDOW_SECONDS``
  is one event: a retry is not a second question. A repeat after the window is.
* **Never fails the caller.** A tap that raises would turn a search into an
  error, so every I/O failure is swallowed. The report then shows fewer events,
  which is visible; a broken search would not be.
* **Opt-out.** ``LOS_MEMORY_QUERY_TAP=off`` disables it; a value that looks like a
  path redirects it (tests use this to stay out of the operator's ledger).
* **Form is not invented here.** The classifier is ``memory_tool.shadow.classify_query``
  — the same deterministic, regex-only router the compare phase uses, so a query
  is one class everywhere.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import time
from pathlib import Path
from typing import Any

TAP_FILENAME = "query-tap.jsonl"
DEDUPE_WINDOW_SECONDS = 300
CAP_BYTES = 8 * 1024 * 1024
TAIL_LINES = 64
TAP_ENV = "LOS_MEMORY_QUERY_TAP"
SOURCE_ENV = "LOS_MEMORY_SOURCE"
DEFAULT_SOURCE = "cli"
DISABLED_VALUES = {"off", "0", "false", "no"}

FORMS = ("literal_anchor", "short_cjk", "conceptual")
# Sources that must not count toward the B6 gate: a direct CLI search is
# where a probe lives, so counting it would let a few shell commands satisfy
# a gate about real usage. They stay visible in the per-source split.
PROBE_SOURCES = frozenset({"cli"})

# A query can contain the very credential someone was looking for. The tap is
# local and 0600, but "local" is not "safe to keep in a file that outlives the
# session", so credential-shaped substrings are replaced before the row is
# written. The form is still classified from the original text (a literal anchor
# is the useful part of the event); only the replayable text is degraded.
SECRET_PATTERN = re.compile(
    r"(?:sk-|ghp_|gho_|xox[baprs]-)[A-Za-z0-9_-]{8,}"
    r"|AKIA[0-9A-Z]{12,}"
    r"|(?i:bearer)\s+[A-Za-z0-9._-]{8,}"
)


def resolve_path(db_path=None, path=None) -> Path | None:
    """Where the tap lives, or ``None`` when it is switched off.

    Explicit argument > environment > the ledger's own directory > the default
    state directory. Deriving from the ledger keeps a fixture or a second profile
    from writing into the operator's production tap.
    """
    if path is not None:
        return Path(path).expanduser()
    configured = os.environ.get(TAP_ENV)
    if configured:
        if configured.strip().lower() in DISABLED_VALUES:
            return None
        return Path(configured).expanduser()
    if db_path:
        return Path(db_path).expanduser().parent / TAP_FILENAME
    return Path.home() / ".local/share/los-memory" / TAP_FILENAME


def resolve_source(source=None) -> str:
    if source:
        return str(source)[:32]
    return (os.environ.get(SOURCE_ENV) or DEFAULT_SOURCE)[:32]


def classify(query: str) -> str | None:
    """The compare phase's router, or ``None`` when the module cannot load."""
    try:
        from ..shadow import classify_query
    except Exception:  # noqa: BLE001 - the tap must not fail a search
        return None
    try:
        return classify_query(query)
    except Exception:  # noqa: BLE001
        return None


def _tail_rows(path: Path, limit: int = TAIL_LINES, *,
               strict: bool = False) -> list[dict[str, Any]]:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()[-limit:]
    except OSError:
        if strict:
            raise
        return []
    rows = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _cap(path: Path) -> None:
    try:
        if path.stat().st_size <= CAP_BYTES:
            return
        rows = _tail_rows(path, limit=1_000_000)
        keep = rows[len(rows) // 2:]
        body = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in keep)
        path.write_text(body, encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError:
        return


def record(
    query: str,
    *,
    source: str | None = None,
    db_path=None,
    path=None,
    form: str | None = None,
    track: str | None = None,
    project: str | None = None,
    hits: int | None = None,
    mode: str | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Append one event, or return ``None`` when it was deduplicated/disabled.

    The row is written with a single ``O_APPEND`` write so concurrent searches
    interleave whole lines rather than half of one.
    """
    text = (query or "").strip()
    if not text:
        return None
    stored = SECRET_PATTERN.sub("<redacted>", text)
    redacted = stored != text
    target = resolve_path(db_path=db_path, path=path)
    if target is None:
        return None
    stamp = time.time() if now is None else now
    source_name = resolve_source(source)
    for row in reversed(_tail_rows(target)):
        try:
            same = (row.get("source") == source_name and row.get("query") == stored)
            fresh = stamp - float(row.get("ts") or 0) <= DEDUPE_WINDOW_SECONDS
        except (TypeError, ValueError):
            continue
        if same and fresh:
            return None
    event = {
        "ts": round(stamp, 3),
        "source": source_name,
        "form": form if form is not None else classify(text),
        "query": stored,
        "redacted": redacted,
        "track": track,
        "project": project,
        "hits": hits,
        "mode": mode,
        "at": datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).isoformat(
            timespec="seconds"),
    }
    try:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        created = not target.exists()
        with open(os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600),
                  "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        if created:
            os.chmod(target, 0o600)
    except OSError:
        return None
    _cap(target)
    return event


def _ts(row: dict[str, Any]) -> float | None:
    try:
        return float(row.get("ts"))
    except (TypeError, ValueError):
        return None


def read(path=None, db_path=None, *, strict: bool = False) -> list[dict[str, Any]]:
    """Every parseable event, oldest first. A missing file is an empty list.

    A row whose timestamp cannot be read is dropped: it cannot be ordered or
    deduplicated, so keeping it would add a number to the gate that no one can
    reason about.
    """
    target = resolve_path(db_path=db_path, path=path)
    if target is None or not target.exists():
        return []
    rows = [row for row in _tail_rows(target, limit=1_000_000, strict=strict)
            if _ts(row) is not None]
    return sorted(rows, key=_ts)


def summarize(rows: list[dict[str, Any]], *, threshold: int = 30) -> dict[str, Any]:
    """Count events per form and per source, and state the gap to the gate.

    The gate's number is **client** queries, i.e. everything except ``cli``:
    a direct CLI search is exactly where a probe lives, and a gate that a few
    shell commands can satisfy is not measuring usage. ``cli`` stays in the
    per-source split (and in ``total``) so the exclusion is visible, and DSH's own
    share is reported separately — the read path being replaced is DSH's, so a
    green total made of other clients would not prove it.
    """
    by_form: dict[str, dict[str, Any]] = {
        form: {"total": 0, "client_total": 0, "dsh": 0, "by_source": {},
               "gap": threshold, "satisfied": False, "dsh_satisfied": False,
               # "Did the query return anything" is only meaningful for the rows
               # that carry `hits`; a row without it is a gap in the evidence, not
               # a zero. Both are counted so the ratio cannot hide the missing set.
               "hits_known": 0, "zero_hits": 0, "missing_hits": 0,
               "last_seen": None}
        for form in FORMS
    }
    unknown = 0
    sources: dict[str, int] = {}
    for row in rows:
        form = row.get("form")
        source = str(row.get("source") or "unknown")
        sources[source] = sources.get(source, 0) + 1
        if form not in by_form:
            unknown += 1
            continue
        entry = by_form[form]
        entry["total"] += 1
        entry["by_source"][source] = entry["by_source"].get(source, 0) + 1
        if source not in PROBE_SOURCES:
            entry["client_total"] += 1
        if source == "dsh":
            entry["dsh"] += 1
        entry["gap"] = max(0, threshold - entry["client_total"])
        entry["satisfied"] = entry["client_total"] >= threshold
        entry["dsh_satisfied"] = entry["dsh"] >= threshold
        hits = row.get("hits")
        if isinstance(hits, int) and not isinstance(hits, bool):
            entry["hits_known"] += 1
            if hits == 0:
                entry["zero_hits"] += 1
        else:
            entry["missing_hits"] += 1
        stamp = _ts(row)
        if stamp is not None and (entry["last_seen"] is None or stamp > entry["last_seen"]):
            entry["last_seen"] = stamp
    for entry in by_form.values():
        known = entry["hits_known"]
        entry["zero_rate"] = round(entry["zero_hits"] / known, 3) if known else None
        entry["last_seen_iso"] = (
            datetime.datetime.fromtimestamp(entry["last_seen"], datetime.timezone.utc)
            .isoformat(timespec="seconds") if entry["last_seen"] is not None else None)
    return {
        "events": len(rows),
        "threshold": threshold,
        "sources": sources,
        "by_form": by_form,
        "unknown_form": unknown,
        "satisfied": all(entry["satisfied"] for entry in by_form.values()),
        "dsh_satisfied": all(entry["dsh_satisfied"] for entry in by_form.values()),
        "gap_total": sum(entry["gap"] for entry in by_form.values()),
        # These two columns would make the gate a quality gate rather than a
        # sample gate. Neither bridge exists yet, so they are reported as
        # unavailable instead of being computed from two unrelated ledgers.
        "pairing": {"available": False,
                    "reason": "tap→compare bridge not built; do not divide two ledgers' totals"},
        "human_review": {"available": False,
                         "reason": "no reviewer ledger is linked to the tap yet"},
    }
