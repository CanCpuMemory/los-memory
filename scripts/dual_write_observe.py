#!/usr/bin/env python3
"""Dual-write observability for the evolve -> los-memory migration.

The operative contract lives in ``docs/design/evolve-replacement-plan.md`` §7.4:
while evolve is still the writer, ``~/.dsh/memories`` is the source of truth and
``service.sqlite3`` is its mirror. This script answers nine questions about that
mirror and nothing else:

1. ``corpus_reachable``    — can the corpus and the ledger be read at all?
2. ``parity_tracks``       — does the ledger hold every entry the importer sees?
3. ``import_lag``          — are pending writes inside the 300 s contract?
4. ``reverse_divergence``  — did anyone write the ledger without the corpus?
5. ``expand_path``         — can a full body actually be fetched by the id the
                             injection surface hands the model?
6. ``alias_cwd``           — does an old (aliased) cwd still resolve to the same
                             project KEY entries as the live path?
7. ``volume``              — is the injection surface still inside its budget and
                             not truncating?
8. ``importer_alive``      — is the 300 s importer itself still running? (a quiet
                             corpus explains a stale ledger, not a dead job)
9. ``render_health``       — did every inject render in the window succeed? (a
                             failed render drops the model's whole memory segment
                             for that turn, which reads downstream exactly like
                             "nothing was remembered")

Design rules this file follows:

* **Three-state exit**: ``0`` all green / ``1`` real drift / ``2`` cannot judge.
  ``2`` is never folded into ``1`` or ``0`` — that distinction is what keeps a
  broken instrument from reading as a clean system.
* **Read-only**. The ledger is opened ``mode=ro``; the importer is invoked with
  ``--dry-run`` (which rolls its own savepoint back). The shell wrapper is the
  only writer (one ledger row per run).
* **The importer is the single source of truth for source counts.** Parity is
  compared against ``mem import-evolve --dry-run``'s own ``tracks[*].entries``
  instead of a second, hand-rolled markdown parser — two parsers would drift and
  the diff would then be uninterpretable.
* **A quiet corpus is not a failure.** ``import_lag`` only fails when the
  importer reports pending work *and* the last import is older than the
  contract; "nothing was written for six hours" is a pass with a named detail.

Two phases, because the same check means different things on either side of the
cutover (2026-11-18, recorded in ``~/.dsh/memory-inject/cutover.json``):

* ``dual-write`` — the markdown corpus is the writer and the ledger is its
  mirror. ``parity_tracks`` demands an exact match (pending explains every
  diff) and ``reverse_divergence`` treats a ledger-only unit as drift.
* ``cutover`` — the ledger is the writer and the corpus is a frozen rollback
  snapshot. Parity becomes **containment** (``corpus_contained``: every corpus
  entry must still be in the ledger; a ledger surplus is expected and counted),
  and the divergence check becomes **``rollback_exportable``**: a full
  ledger -> corpus export must place every unit and reproduce a canary body.
  The old exact-match rule cannot pass after the flip for a structural reason,
  so leaving it in place would train its readers to ignore it.

Phase selection: ``--phase auto`` (default) uses the cutover marker if present,
otherwise dual-write. ``--phase dual-write|cutover`` overrides explicitly.

Usage::

    python3 scripts/dual_write_observe.py            # human table
    python3 scripts/dual_write_observe.py --json     # machine payload
    python3 scripts/dual_write_observe.py --self-test  # negative controls
"""

from __future__ import annotations

import argparse
import datetime as _dt
import glob
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_ROOT = "~/.dsh/memories"
DEFAULT_DB = "~/.local/share/los-memory/service.sqlite3"
DEFAULT_RENDERS_DIR = "~/.dsh/memory-inject"
DEFAULT_ALLOWLIST = "~/.dsh/memory-inject/dw-allowlist.json"
DEFAULT_ALIAS_MAP = "~/.dsh/storages/path-alias-map.json"
DEFAULT_PROFILE_PATCH = "~/.dsh/profiles/web/cordis.patch.yml"
DEFAULT_INJECT_TEXT = "~/syncfolder/project/dsplugins/dsh-memory-inject/lib/text.js"
DEFAULT_IMPORT_LOG = "~/.dsh/logs/los-memory-import.out.log"
DEFAULT_CUTOVER = "~/.dsh/memory-inject/cutover.json"

#: Contract values (plan §7.2). Kept as arguments so a fixture run can tighten them.
MAX_LAG_SECONDS = 300
HARD_LAG_SECONDS = 900
VOLUME_MAX_AGE_HOURS = 12
#: The importer's own heartbeat tolerance: 3 h = 36 x the 300 s interval, which
#: still absorbs a sleep gap (interval jobs do not catch up after sleep).
IMPORTER_MAX_AGE_HOURS = 3
#: How far back ``render_health`` looks for failed inject renders.
RENDER_WINDOW_HOURS = 24

TRACKS = ("memory", "user", "key", "project", "daily")

STATE_PASS = "pass"
STATE_FAIL = "fail"
STATE_NA = "na"

PHASE_DUAL = "dual-write"
PHASE_CUTOVER = "cutover"

#: Checks whose "cannot judge" must not fold into rc=0. Traffic-dependent checks
#: (``volume`` / ``render_health``) are deliberately absent: no session really is
#: neither a pass nor a failure.
REQUIRED_CHECKS = {
    "corpus_reachable", "parity_tracks", "corpus_contained",
    "rollback_exportable", "expand_path", "alias_cwd", "importer_alive",
}


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _iso(dt: _dt.datetime) -> str:
    return dt.astimezone(_dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def _check(name: str, state: str, detail: str, **extra: Any) -> dict[str, Any]:
    row = {"name": name, "state": state, "detail": detail}
    row.update(extra)
    return row


# --------------------------------------------------------------------------- #
# Pure verdict helpers (self-testable without touching the real corpus)
# --------------------------------------------------------------------------- #


def verdict_parity(source: dict[str, int], ledger: dict[str, int], pending: dict[str, int]) -> tuple[str, str]:
    """Compare the importer's per-track entry counts with the ledger.

    A diff is only acceptable when it is *exactly* the pending work the importer
    reports: the ledger lagging by the entries that have not been imported yet is
    the normal state between two runs, not drift. Anything else means either a
    dropped entry or a unit nobody can trace back to a file.
    """
    problems: list[str] = []
    explained = 0
    for track in TRACKS:
        src = int(source.get(track, 0))
        led = int(ledger.get(track, 0))
        pend = int(pending.get(track, 0))
        diff = src - led
        if diff == pend:
            explained += 1
            continue
        problems.append(f"{track}: source={src} ledger={led} pending={pend} (diff {diff:+d} != pending)")
    if problems:
        return STATE_FAIL, "per-track mismatch: " + "; ".join(problems)
    return STATE_PASS, f"all {len(TRACKS)} tracks match the importer (pending explains every diff)"


def verdict_lag(age_seconds: float, pending: int, max_lag: float = MAX_LAG_SECONDS) -> tuple[str, str]:
    """Pending work older than the contract is drift; a quiet source is not."""
    age = max(0.0, float(age_seconds))
    if pending <= 0:
        return STATE_PASS, f"nothing pending; last import {age / 60:.1f} min ago"
    if age <= max_lag:
        return STATE_PASS, f"{pending} pending within contract ({age:.0f}s <= {max_lag:.0f}s)"
    return STATE_FAIL, f"{pending} pending and last import {age / 60:.1f} min ago (> {max_lag:.0f}s contract)"


def verdict_pending_wait(mtimes: list[float], now_ts: float) -> float | None:
    """How long the *pending* entries have actually been waiting, in seconds.

    ``import_lag`` used to measure ``now - MAX(units.updated_at)``: that is "when did
    the importer last write something", which says nothing about how long the current
    backlog has waited. With a quiet corpus (no writes for 25 minutes) and one new
    entry, it reported a 25-minute lag for work that was 30 seconds old — a false red
    on a gate that has to stay green for 7 days (2026-11-18 实测).

    The honest measure is the age of the *files* that still hold un-imported entries.
    ``None`` means "cannot tell" and the caller keeps the old estimate.
    """
    if not mtimes:
        return None
    newest = max(float(m) for m in mtimes)
    return max(0.0, float(now_ts) - newest)


def verdict_divergence(rows: list[dict[str, Any]], allowed: set[str]) -> tuple[str, str]:
    """Ledger-only units (origin=cli) are silent divergence: the corpus lacks them."""
    leaked = [row for row in rows if row.get("id") not in allowed]
    if not leaked:
        return STATE_PASS, f"no ledger-only units outside the allowlist ({len(allowed)} allowed)"
    detail = ", ".join(f"{row.get('id')}({row.get('slot') or '-'})" for row in leaked[:6])
    return STATE_FAIL, f"{len(leaked)} ledger-only active unit(s): {detail}"


def verdict_containment(source: dict[str, int], ledger: dict[str, int],
                        pending_created: dict[str, int],
                        pending_updated: dict[str, int] | None = None,
                        refused_admission: int = 0) -> tuple[str, str]:
    """Cutover phase: the corpus is a frozen snapshot, so it must be a *subset*.

    After the flip the markdown corpus has no writer. The dangerous direction is
    therefore one-way: an entry that exists in the corpus but not in the ledger
    would be lost if the corpus were ever used again (rollback), while a ledger
    surplus is exactly what the new write path produces. Surplus is counted and
    reported, never failed -- the pre-cutover exact-match rule would stay red
    forever and teach its readers to ignore it.

    "Nothing pending" is not enough, because a swapped unit can keep the totals
    equal. The importer already answers the per-entry question in its own dry run:
    ``created`` = corpus entries with no ledger unit, ``updated`` = entries whose
    text changed, ``refused_admission`` = entries admission will never accept. In
    a frozen corpus all three must be 0; any non-zero value is a real hole, not a
    lag, so no 300 s grace applies here.
    """
    missing: list[str] = []
    surplus: dict[str, int] = {}
    if sum(int(v or 0) for v in source.values()) == 0:
        # An empty scan would make every ledger unit look like a "surplus" and the
        # check would pass while the corpus it claims to verify is unreadable.
        return STATE_NA, "importer found 0 corpus entries — containment cannot be judged"
    for track in TRACKS:
        src = int(source.get(track, 0))
        led = int(ledger.get(track, 0))
        pend = int(pending_created.get(track, 0))
        # ``pending`` entries are in the corpus but not imported yet: not a loss.
        gap = src - led - pend
        if gap > 0:
            missing.append(f"{track}: corpus={src} ledger={led} pending={pend} (missing {gap})")
        if led - src > 0:
            surplus[track] = led - src
    if missing:
        return STATE_FAIL, "corpus entry missing from the ledger: " + "; ".join(missing)
    created = sum(int(v or 0) for v in pending_created.values())
    if created:
        where = ", ".join(f"{t} {n}" for t, n in pending_created.items() if int(n or 0))
        return STATE_FAIL, (f"{created} corpus entr(ies) have no ledger unit ({where}) — "
                            f"the corpus has no writer, so this is a hole, not a lag")
    updated = sum(int(v or 0) for v in (pending_updated or {}).values())
    if updated:
        where = ", ".join(f"{t} {n}" for t, n in (pending_updated or {}).items() if int(n or 0))
        return STATE_FAIL, (f"{updated} corpus entr(ies) differ from the ledger text ({where}) — "
                            f"the corpus was edited after the freeze, or the ledger lost a revision")
    if int(refused_admission or 0) > 0:
        return STATE_FAIL, (f"{int(refused_admission)} corpus entr(ies) were refused by admission "
                            f"and can never reach the ledger")
    if surplus:
        detail = ", ".join(f"{track} +{n}" for track, n in surplus.items())
        return STATE_PASS, f"corpus contained in the ledger (ledger surplus: {detail})"
    return STATE_PASS, "corpus and ledger match (no surplus)"


def verdict_rollback_export(*, rc: int, ok: bool, mode: str, considered: int,
                            ledger_total: int, appended: int, skipped_existing: int,
                            unplaceable: list[str], canary_ok: bool | None,
                            db_match: bool = True, error: str = "") -> tuple[str, str]:
    """Cutover phase: prove the ledger can still be turned back into a corpus.

    This checks the **mechanism**, not a continuously-mutated corpus: a rollback
    may be executed at any time by exporting the ledger into a fresh directory
    (``--out-dir``) and swapping it in with the importer stopped. What must hold
    is that every unit is placeable, that nothing silently disappears between
    the unit count and the export report, and that a known body is really in the
    output (a report that lies about what it wrote is the failure mode here).

    Every number used here comes from the exporter's own report, so the checks
    are deliberately cross-referenced rather than trusted: the report must claim
    ``mode=write``, its ``considered`` must equal the ledger unit count read by
    this process from the **same** ``--db``, and ``appended + skipped`` must
    equal ``considered`` exactly (a surplus is as wrong as a shortfall).
    """
    if rc != 0:
        return STATE_FAIL, f"export rc={rc}: {error[:200]}"
    if not ok:
        return STATE_FAIL, "export returned ok=false"
    if str(mode) != "write":
        return STATE_FAIL, f"export reported mode={mode!r}, expected 'write'"
    if not db_match:
        return STATE_FAIL, "export read a different database than this check"
    if considered <= 0:
        return STATE_FAIL, "export considered 0 units (nothing to roll back?)"
    if considered != int(ledger_total):
        return STATE_FAIL, (f"export considered {considered} unit(s) but the ledger has "
                            f"{ledger_total}")
    if unplaceable:
        return STATE_FAIL, f"{len(unplaceable)} unit(s) cannot be placed in a corpus: {', '.join(unplaceable[:5])}"
    placed = int(appended) + int(skipped_existing)
    if placed != considered:
        return STATE_FAIL, (f"export placed {placed}/{considered} unit(s) — the report "
                            f"and the units disagree")
    if canary_ok is False:
        return STATE_FAIL, "canary body is missing from the exported corpus"
    if canary_ok is None:
        return STATE_NA, f"export placed {placed}/{considered} unit(s); no canary body was readable"
    return STATE_PASS, f"export placed {placed}/{considered} unit(s); canary body present"


def verdict_volume(row: dict[str, Any] | None, max_chars: int, now: _dt.datetime) -> tuple[str, str]:
    """The injection surface must stay inside its budget and never truncate."""
    if not row:
        return STATE_NA, "no inject render on record"
    raw_truncated = row.get("truncated")
    if isinstance(raw_truncated, dict):
        # The renderer reports per-track drops (``{"key": 0, ...}``), not a scalar.
        truncated = sum(int(value or 0) for value in raw_truncated.values())
    else:
        truncated = int(raw_truncated or 0)
    total = int((row.get("chars") or {}).get("total") or 0)
    try:
        ts = _dt.datetime.fromisoformat(str(row.get("ts", "")).replace("Z", "+00:00"))
    except ValueError:
        return STATE_NA, "render row has no parsable ts"
    age_h = (now - ts).total_seconds() / 3600.0
    if truncated > 0:
        return STATE_FAIL, f"{truncated} entries dropped by the budget (total {total})"
    if total > max_chars:
        return STATE_FAIL, f"total {total} > maxChars {max_chars}"
    if age_h > VOLUME_MAX_AGE_HOURS:
        return STATE_NA, f"last render {age_h:.1f} h ago (no web session since); total {total}"
    return STATE_PASS, f"total {total} / {max_chars} ({total / max_chars:.0%}), truncated=0, {age_h:.1f} h ago"


def verdict_expand_hint(text: str) -> tuple[str, str]:
    """The hint must point at a path that can actually resolve a ``unit_<12hex>`` id."""
    if "mem expand" in text:
        return STATE_PASS, "injection hint points at `mem expand --id`"
    return STATE_FAIL, "injection hint does not mention `mem expand`; the registered `memory` tool cannot resolve unit ids"


def verdict_importer_alive(age_seconds: float | None,
                           max_age_h: float = IMPORTER_MAX_AGE_HOURS) -> tuple[str, str]:
    """Liveness of the importer job itself — a quiet corpus must not hide a dead job.

    ``import_lag`` deliberately passes when nothing is pending, so it cannot see a
    stopped importer. This check answers the other half: the job that fills the
    mirror wrote its heartbeat recently.
    """
    if age_seconds is None:
        return STATE_NA, "import job log not readable; liveness cannot be judged"
    age_h = max(0.0, float(age_seconds)) / 3600.0
    if age_h <= max_age_h:
        return STATE_PASS, f"import job wrote {age_h:.1f} h ago (<= {max_age_h:.1f} h)"
    return STATE_FAIL, (
        f"import job silent for {age_h:.1f} h (> {max_age_h:.1f} h): the 300 s importer is not running "
        f"(a quiet corpus explains a stale ledger, not a dead job)"
    )


def _render_ts(row: dict[str, Any]) -> _dt.datetime | None:
    """Parse a render row's ``ts``; naive timestamps are treated as UTC."""
    raw = row.get("ts")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = _dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_dt.timezone.utc)


def verdict_render_health(rows: list[dict[str, Any]],
                          hours: float = RENDER_WINDOW_HOURS) -> tuple[str, str]:
    """Inject renders: a failure fails only while it is *unresolved* or *recurring*.

    ``volume`` only reads the newest row, so a failed render (snapshot timeout) is
    invisible there. A failed render means the model's whole memory segment was
    dropped for that turn — downstream that is indistinguishable from "nothing
    was remembered".

    **Why "any failure in 24 h" was wrong** (measured 2026-12-11): this job polls
    every 15 minutes with a 24 h window, so ONE failed render out of 275 turned
    into 48 + 31 consecutive fail verdicts and 22 hourly Feishu pages while the
    failure itself had already been recovered by the next render. A single event
    must not be re-reported for a day by a poller. The rule is now:

    * ``>= 2`` failed renders in the window → fail (a recurrence, not a blip);
    * exactly 1 → fail only if it is the newest render, or if nothing rendered
      successfully after it (same-second ties count as unresolved — no evidence
      of recovery); otherwise pass, naming the timestamp that recovered it;
    * ``ts`` missing/unparseable on a failure → fail (cannot prove recovery).
    """
    if not rows:
        return STATE_NA, f"no inject render in the last {hours:.0f} h (no session asked for a prompt)"
    bad = [row for row in rows if row.get("ok") is not True]
    if not bad:
        return STATE_PASS, f"all {len(rows)} inject renders ok in the last {hours:.0f} h"
    detail = ", ".join(f"{str(row.get('ts'))[:19]}:{row.get('error') or 'unknown'}" for row in bad[:4])
    if len(bad) >= 2:
        return STATE_FAIL, (
            f"{len(bad)} of {len(rows)} inject render(s) failed in the last {hours:.0f} h "
            f"(连续 2 次以上按复发处理，不是单发事故: {detail})"
        )
    newest_good = max((ts for ts in (_render_ts(r) for r in rows if r.get("ok") is True) if ts), default=None)
    newest_bad = max((ts for ts in (_render_ts(r) for r in bad) if ts), default=None)
    recovered = newest_bad is not None and newest_good is not None and newest_bad < newest_good
    if not recovered:
        return STATE_FAIL, (
            f"1 of {len(rows)} inject render(s) failed and nothing has rendered successfully since "
            f"(仍未恢复; {detail})"
        )
    return STATE_PASS, (
        f"1 of {len(rows)} inject render(s) failed at {str(newest_bad)[:19]} but {str(newest_good)[:19]} "
        f"rendered ok right after it (单次失败已恢复，不算复发: {detail})"
    )


# --------------------------------------------------------------------------- #
# IO adapters
# --------------------------------------------------------------------------- #


def _read_jsonl_tail(path: str, limit: int = 400) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return rows[-limit:]


def newest_inject_render(renders_dir: str) -> dict[str, Any] | None:
    files = sorted(glob.glob(os.path.join(_expand(renders_dir), "renders-*.jsonl")))
    for path in reversed(files):
        rows = [row for row in _read_jsonl_tail(path) if row.get("mode") == "inject"]
        if rows:
            return rows[-1]
    return None


def inject_renders_since(renders_dir: str, hours: float, now: _dt.datetime) -> list[dict[str, Any]]:
    """Every ``mode=inject`` render row recorded within ``hours`` of ``now``."""
    cutoff = now - _dt.timedelta(hours=float(hours))
    window: list[dict[str, Any]] = []
    for path in sorted(glob.glob(os.path.join(_expand(renders_dir), "renders-*.jsonl"))):
        for row in _read_jsonl_tail(path, limit=1_000_000):
            if row.get("mode") != "inject":
                continue
            try:
                ts = _dt.datetime.fromisoformat(str(row.get("ts", "")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if ts >= cutoff:
                window.append(row)
    return window


def file_age_seconds(path: str) -> float | None:
    """Seconds since ``path`` was last written; ``None`` when it cannot be read."""
    try:
        return max(0.0, time.time() - os.stat(_expand(path)).st_mtime)
    except OSError:
        return None


def track_mtimes(root: str, track: str) -> list[float]:
    """Source file mtimes for one track ("when was this track's corpus last written")."""
    def stat_many(pattern: str) -> list[float]:
        out: list[float] = []
        for path in glob.glob(os.path.join(_expand(root), pattern)):
            try:
                out.append(os.stat(path).st_mtime)
            except OSError:
                continue
        return out

    return {
        "memory": lambda: stat_many("MEMORY.md"),
        "user": lambda: stat_many("USER.md"),
        "key": lambda: stat_many("projects/*/KEY.md"),
        "project": lambda: stat_many("projects/*/MEMORY.md"),
        "daily": lambda: stat_many("daily/*.md"),
    }.get(track, lambda: [])()


def open_ledger(db_path: str) -> sqlite3.Connection:
    """Open the ledger read-only; fall back to ``immutable=1`` for a WAL without -shm."""
    path = _expand(db_path)
    for uri in (f"file:{path}?mode=ro", f"file:{path}?immutable=1"):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT 1 FROM units LIMIT 1").fetchone()
            return conn
        except sqlite3.Error:
            continue
    raise sqlite3.Error(f"cannot open ledger read-only: {path}")


def importer_dry_run(repo: str, root: str, db_path: str | None = None,
                     timeout: int = 180) -> dict[str, Any]:
    """Ask the importer itself what the corpus contains and what is still pending.

    ``--db`` is passed through when known: the importer's ``created`` count is a
    query about *a specific* ledger, so letting it default while the rest of the
    run reads ``--db`` would compare two different databases.
    """
    cmd = [sys.executable, "-m", "memory_tool", "mem", "import-evolve", "--dry-run", "--format", "json",
           "--root", _expand(root)]
    if db_path:
        cmd += ["--db", _expand(db_path)]
    proc = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"import-evolve --dry-run rc={proc.returncode}: {(proc.stderr or proc.stdout)[:300]}")
    payload = json.loads(proc.stdout)
    data = payload.get("data") or payload
    if "tracks" not in data:
        raise RuntimeError("import-evolve --dry-run returned no tracks")
    return data


def mem_json(repo: str, args: list[str], timeout: int = 120) -> tuple[int, Any]:
    cmd = [sys.executable, "-m", "memory_tool", "mem", *args, "--format", "json"]
    proc = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=timeout)
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        payload = {"raw": (proc.stdout or proc.stderr)[:400]}
    return proc.returncode, payload


def load_json(path: str) -> Any:
    try:
        with open(_expand(path), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def resolve_phase(marker_path: str, explicit: str | None = None) -> tuple[str | None, dict[str, Any] | None, str]:
    """Which contract applies: pre-cutover mirror, or post-cutover rollback snapshot.

    The marker is a fact on disk, not an argument: ``--phase`` exists for tests
    and for re-judging a fixture, but the default must reflect what actually
    happened, otherwise every operator has to remember a flag.

    ``None`` (with a reason) means the marker **exists but cannot be trusted**
    (partial write, bad JSON, wrong schema). Falling back to dual-write there
    would silently swap the contract, which is exactly the failure this function
    exists to prevent.
    """
    if explicit in (PHASE_DUAL, PHASE_CUTOVER):
        marker = load_json(marker_path)
        reason = f"explicit --phase {explicit}"
        if isinstance(marker, dict):
            reason += f"; marker epoch {marker.get('epoch')}"
        return explicit, (marker if isinstance(marker, dict) else None), reason
    path = _expand(marker_path)
    if not os.path.lexists(path):
        return PHASE_DUAL, None, "no cutover marker"
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return None, None, f"cutover marker unreadable or not JSON: {exc}"
    if not isinstance(raw, dict) or raw.get("schema") != 1:
        return None, None, "cutover marker invalid (needs an object with schema=1)"
    epoch = raw.get("epoch")
    if not isinstance(epoch, str) or not epoch.strip():
        return None, None, "cutover marker invalid (epoch must be a non-empty string)"
    try:
        parsed = _dt.datetime.fromisoformat(epoch.replace("Z", "+00:00"))
    except ValueError:
        return None, None, f"cutover marker invalid (epoch is not ISO-8601: {epoch!r})"
    if parsed.tzinfo is None:
        return None, None, "cutover marker invalid (epoch must carry a timezone)"
    return PHASE_CUTOVER, raw, f"cutover marker {path}"


def staging_export(repo: str, out_dir: str, db_path: str | None = None,
                   timeout: int = 300) -> dict[str, Any]:
    """Write a complete ledger -> corpus export into a fresh directory.

    ``--db`` is explicit for the same reason as ``importer_dry_run``: the units
    counted and the canary read by the caller come from one database, and the
    export must read that same one.
    """
    args = ["export-evolve", "--out-dir", out_dir, "--in-place"]
    if db_path:
        args += ["--db", _expand(db_path)]
    rc, payload = mem_json(repo, args, timeout=timeout)
    data = payload.get("data") if isinstance(payload, dict) else None
    ok = bool(payload.get("ok")) if isinstance(payload, dict) else False
    if not isinstance(data, dict):
        return {"rc": rc, "data": None, "ok": ok, "error": str(payload)[:300]}
    return {"rc": rc, "data": data, "ok": ok, "error": ""}


def canary_slice(text: str, limit: int = 60) -> str | None:
    """A short, literal slice of a body: long enough to be unique, short enough to grep."""
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if len(stripped) >= 16 and "\u00a7" not in stripped:
            return stripped[:limit]
    return None


def dir_contains_text(directory: str, needle: str) -> bool:
    if not needle:
        return False
    for base, _dirs, files in os.walk(directory):
        for name in files:
            try:
                with open(os.path.join(base, name), encoding="utf-8", errors="replace") as fh:
                    if needle in fh.read():
                        return True
            except OSError:
                continue
    return False


def max_chars_from_patch(path: str, default: int = 100_000) -> int:
    try:
        with open(_expand(path), encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return default
    marker = "# ── dsh-memory-inject"
    segment = text.split(marker, 1)[1] if marker in text else text
    for line in segment.splitlines()[:40]:
        stripped = line.strip()
        if stripped.startswith("maxChars:"):
            try:
                return int(stripped.split(":", 1)[1].strip())
            except ValueError:
                return default
    return default


def alias_pairs(path: str) -> list[dict[str, str]]:
    raw = load_json(path)
    if not isinstance(raw, dict):
        return []
    declared = raw.get("declared")
    if not isinstance(declared, list):
        return []
    pairs: list[dict[str, str]] = []
    for item in declared:
        if not isinstance(item, dict):
            continue
        src = item.get("from")
        dst = item.get("to")
        if isinstance(src, str) and isinstance(dst, str) and src != dst:
            pairs.append({"from": src, "to": dst})
    return pairs


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #


def collect(args: argparse.Namespace) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}
    now = _now()
    phase, cutover, phase_reason = resolve_phase(args.cutover_marker, args.phase)
    metrics["phase"] = phase
    metrics["phase_reason"] = phase_reason
    if isinstance(cutover, dict):
        metrics["cutover_epoch"] = cutover.get("epoch")

    root = _expand(args.root)
    db_path = _expand(args.db)

    # 1. corpus_reachable ---------------------------------------------------
    corpus_ok = os.path.isdir(root) and os.access(root, os.R_OK)
    db_error: str | None = None
    conn: sqlite3.Connection | None = None
    try:
        conn = open_ledger(db_path)
    except sqlite3.Error as exc:
        db_error = str(exc)
    if not corpus_ok or conn is None:
        reason = []
        if not corpus_ok:
            reason.append(f"corpus not readable: {root}")
        if db_error:
            reason.append(f"ledger not readable: {db_error}")
        checks.append(_check("corpus_reachable", STATE_NA, "; ".join(reason)))
        return {
            "verdict": "unjudgeable",
            "rc": 2,
            "reason": "; ".join(reason),
            "checks": checks,
            "failures": [],
            "unjudgeable": ["corpus_reachable"],
            "metrics": metrics,
            "phase": phase,
            "cutover": cutover,
        }
    checks.append(_check("corpus_reachable", STATE_PASS, f"corpus {root} and ledger read-only"))

    # A marker that exists but cannot be trusted must not silently select a
    # different contract: that is "cannot judge", not "dual-write".
    if phase is None:
        checks.append(_check("phase", STATE_NA, phase_reason))
        return {
            "verdict": "unjudgeable",
            "rc": 2,
            "reason": phase_reason,
            "checks": checks,
            "failures": [],
            "unjudgeable": ["phase"],
            "metrics": metrics,
            "phase": None,
            "cutover": None,
        }

    # Shared inputs: the importer's own view of the corpus.
    try:
        importer = importer_dry_run(REPO_ROOT, root, db_path)
    except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        importer = None
        importer_error = str(exc)[:300]
    else:
        importer_error = ""

    ledger_counts: dict[str, int] = {}
    for row in conn.execute(
        "SELECT track, COUNT(*) AS n FROM units WHERE origin LIKE 'import:evolve%' GROUP BY track"
    ):
        ledger_counts[row["track"]] = int(row["n"])
    metrics["ledger_import_units"] = ledger_counts
    metrics["ledger_total_units"] = int(conn.execute("SELECT COUNT(*) FROM units").fetchone()[0])

    # 2. parity_tracks (dual-write) / corpus_contained (cutover) -------------
    if importer is None:
        check_name = "corpus_contained" if phase == PHASE_CUTOVER else "parity_tracks"
        checks.append(_check(check_name, STATE_NA, f"importer unavailable: {importer_error}"))
        checks.append(_check("import_lag", STATE_NA, f"importer unavailable: {importer_error}"))
    else:
        source = {track: int((importer["tracks"].get(track) or {}).get("entries", 0)) for track in TRACKS}
        # ``created`` adds a unit; ``updated`` only appends a revision to one that is
        # already counted, so only ``created`` can explain a parity gap.
        pending_new = {track: int((importer["tracks"].get(track) or {}).get("created", 0)) for track in TRACKS}
        pending_rev = {track: int((importer["tracks"].get(track) or {}).get("updated", 0)) for track in TRACKS}
        metrics["source_entries"] = source
        metrics["pending_created"] = pending_new
        metrics["pending_updated"] = pending_rev
        # The waiting time of the current backlog is shared by containment (a stale
        # pending entry is a real loss) and lag (the 300 s contract). Compute it once.
        total_pending = sum(pending_new.values()) + sum(pending_rev.values())
        pending_age = None
        if total_pending > 0:
            pending_tracks = [t for t in TRACKS
                              if int(pending_new.get(t, 0)) + int(pending_rev.get(t, 0)) > 0]
            pending_age = verdict_pending_wait(
                [mtime for track in pending_tracks for mtime in track_mtimes(root, track)], now.timestamp())
            if pending_age is not None:
                metrics["pending_wait_s"] = round(pending_age, 1)
        if phase == PHASE_CUTOVER:
            refused = int(importer.get("refused_admission") or 0)
            if refused:
                metrics["refused_admission"] = refused
            state, detail = verdict_containment(source, ledger_counts, pending_new,
                                                pending_rev, refused)
            checks.append(_check("corpus_contained", state, detail, source=source,
                                 ledger=ledger_counts, pending_created=pending_new,
                                 pending_updated=pending_rev, refused_admission=refused))
        else:
            state, detail = verdict_parity(source, ledger_counts, pending_new)
            checks.append(_check("parity_tracks", state, detail, source=source, ledger=ledger_counts,
                                 pending_created=pending_new, pending_updated=pending_rev))

        # 3. import_lag ------------------------------------------------------
        newest_row = conn.execute(
            "SELECT MAX(updated_at) AS ts FROM units WHERE origin LIKE 'import:evolve%'"
        ).fetchone()
        newest_import = newest_row["ts"] if newest_row else None
        age = float("inf")
        if newest_import:
            try:
                ts = _dt.datetime.fromisoformat(str(newest_import).replace("Z", "+00:00"))
                age = (now - ts).total_seconds()
            except ValueError:
                age = float("inf")
        if pending_age is not None:
            age = pending_age
        state, detail = verdict_lag(age, total_pending, args.max_lag_seconds)
        metrics["last_import"] = newest_import
        metrics["last_import_age_s"] = None if age == float("inf") else round(age)
        checks.append(_check("import_lag", state, detail, pending=total_pending,
                             max_lag_seconds=args.max_lag_seconds))

    # 4. reverse_divergence (dual-write) / rollback_exportable (cutover) -----
    if phase == PHASE_CUTOVER:
        # A full export into a fresh directory is the actual rollback procedure's
        # first step; checking it here means a broken exporter is found before the
        # day someone needs it, not during the rollback.
        staging = tempfile.mkdtemp(prefix="los-memory-rollback-export-")
        canary = None
        try:
            for row in conn.execute(
                "SELECT u.id, r.content FROM units u "
                "JOIN revisions r ON r.unit_id = u.id "
                "WHERE u.state = 'active' AND r.revision = ("
                "  SELECT MAX(revision) FROM revisions WHERE unit_id = u.id) "
                "ORDER BY (u.origin = 'cli') DESC, u.created_at DESC LIMIT 10"
            ):
                canary = canary_slice(row["content"])
                if canary:
                    break
            try:
                exported = staging_export(REPO_ROOT, staging, db_path)
            except (subprocess.TimeoutExpired, OSError) as exc:
                exported = {"rc": 99, "data": None, "ok": False, "error": str(exc)}
            data = exported.get("data") or {}
            considered = int(data.get("units_considered") or 0)
            appended = int(data.get("appended") or 0)
            skipped_existing = int(data.get("skipped_existing") or 0)
            unplaceable = list(data.get("skipped_unplaceable") or [])
            reported_db = str(data.get("db") or "")
            db_match = bool(reported_db) and (
                os.path.realpath(_expand(reported_db)) == os.path.realpath(db_path))
            canary_ok = dir_contains_text(staging, canary) if canary else None
            state, detail = verdict_rollback_export(
                rc=int(exported.get("rc") or 0), ok=bool(exported.get("ok")),
                mode=str(data.get("mode") or ""), considered=considered,
                ledger_total=int(metrics.get("ledger_total_units") or 0),
                appended=appended, skipped_existing=skipped_existing,
                unplaceable=unplaceable, canary_ok=canary_ok,
                db_match=db_match, error=str(exported.get("error") or ""),
            )
            metrics["rollback_export"] = {
                "considered": considered, "appended": appended,
                "skipped_existing": skipped_existing,
                "unplaceable": len(unplaceable), "canary": canary_ok,
                "db_match": db_match,
            }
            checks.append(_check("rollback_exportable", state, detail,
                                 considered=considered, appended=appended,
                                 skipped_existing=skipped_existing,
                                 unplaceable=len(unplaceable), canary_ok=canary_ok,
                                 db_match=db_match))
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    else:
        allow_raw = load_json(args.allowlist)
        allowed: set[str] = set()
        if isinstance(allow_raw, dict):
            for item in allow_raw.get("ids") or []:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    allowed.add(item["id"])
                elif isinstance(item, str):
                    allowed.add(item)
        leaked_rows = [
            {"id": row["id"], "slot": row["slot"], "created_at": row["created_at"]}
            for row in conn.execute(
                "SELECT id, slot, created_at FROM units "
                "WHERE origin = 'cli' AND state = 'active' ORDER BY created_at"
            )
        ]
        state, detail = verdict_divergence(leaked_rows, allowed)
        checks.append(_check("reverse_divergence", state, detail,
                             leaked=[row["id"] for row in leaked_rows if row["id"] not in allowed][:10]))

    # 5. expand_path ---------------------------------------------------------
    hint_text = ""
    try:
        with open(_expand(args.inject_text), encoding="utf-8") as fh:
            hint_text = fh.read()
    except OSError:
        hint_text = ""
    hint_state, hint_detail = (verdict_expand_hint(hint_text) if hint_text
                               else (STATE_NA, f"hint source unreadable: {args.inject_text}"))
    target = conn.execute(
        "SELECT id FROM units WHERE track = 'memory' AND state = 'active' "
        "ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    if target is None:
        expand_state, expand_detail = STATE_NA, "no active memory unit to expand"
    else:
        unit_id = target["id"]
        try:
            rc, payload = mem_json(REPO_ROOT, ["expand", "--id", unit_id, "--db", db_path])
        except (subprocess.TimeoutExpired, OSError) as exc:
            rc, payload = 99, {"raw": str(exc)}
        data = payload.get("data") if isinstance(payload, dict) else None
        body = ""
        if isinstance(data, dict):
            for key in ("text", "body", "content", "unit", "entry"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    body = value
                    break
        if rc != 0:
            expand_state = STATE_FAIL
            expand_detail = f"`mem expand --id {unit_id}` rc={rc}"
        elif len(body) < 20:
            expand_state = STATE_FAIL
            expand_detail = f"`mem expand --id {unit_id}` returned no body ({len(body)} chars)"
        else:
            expand_state = STATE_PASS
            expand_detail = f"`mem expand --id {unit_id}` returned {len(body)} chars"
    # fail > na > pass: a failed half must not be masked by a passing half, and a
    # half that could not be judged must not read as "both passed".
    if STATE_FAIL in (expand_state, hint_state):
        combined_state = STATE_FAIL
    elif STATE_NA in (expand_state, hint_state):
        combined_state = STATE_NA
    else:
        combined_state = STATE_PASS
    checks.append(_check("expand_path", combined_state, f"cli: {expand_detail}; hint: {hint_detail}",
                         cli_state=expand_state, hint_state=hint_state))

    # 6. alias_cwd -----------------------------------------------------------
    pairs = alias_pairs(args.alias_map)
    if not pairs:
        checks.append(_check("alias_cwd", STATE_NA, f"no declared alias pairs in {args.alias_map}"))
    else:
        def key_count(cwd: str) -> int | None:
            try:
                rc, payload = mem_json(REPO_ROOT, ["snapshot", "--json", "--cwd", cwd,
                                                  "--max-entries", "600", "--db", db_path],
                             timeout=180)
            except (subprocess.TimeoutExpired, OSError):
                return None
            if rc != 0 or not isinstance(payload, dict):
                return None
            # ``mem snapshot`` returns its payload at the top level; ``import-evolve``
            # wraps it in ``data``. Handle both rather than assuming one envelope.
            data = payload.get("data") or payload
            tracks = data.get("tracks") or {}
            key = tracks.get("key") or {}
            entries = key.get("entries") if isinstance(key, dict) else None
            if isinstance(entries, list):
                return len(entries)
            if isinstance(key, dict) and isinstance(key.get("count"), int):
                return int(key["count"])
            return 0

        usable = None
        for pair in pairs:
            live = key_count(pair["to"])
            if live:
                usable = (pair, live)
                break
        if usable is None:
            checks.append(_check("alias_cwd", STATE_NA,
                                 "no declared alias pair whose live path carries project KEY entries"))
        else:
            pair, live = usable
            aliased = key_count(pair["from"])
            if aliased is None or live is None:
                checks.append(_check("alias_cwd", STATE_NA,
                                     f"snapshot failed for {pair['from']} -> {pair['to']}"))
            elif aliased == live:
                checks.append(_check("alias_cwd", STATE_PASS,
                                     f"{pair['from']} resolves to the live project ({live} key entries)"))
            else:
                checks.append(_check("alias_cwd", STATE_FAIL,
                                     f"{pair['from']} key={aliased} vs {pair['to']} key={live}",
                                     pair=pair, counts={"from": aliased, "to": live}))

    # 7. volume --------------------------------------------------------------
    render = newest_inject_render(args.renders_dir)
    max_chars = max_chars_from_patch(args.profile_patch)
    state, detail = verdict_volume(render, max_chars, now)
    checks.append(_check("volume", state, detail, max_chars=max_chars))

    # 8. importer_alive ------------------------------------------------------
    log_age = file_age_seconds(args.import_log)
    state, detail = verdict_importer_alive(log_age, args.importer_max_age_hours)
    checks.append(_check("importer_alive", state, detail, log=args.import_log,
                         age_seconds=None if log_age is None else round(log_age, 1)))

    # 9. render_health -------------------------------------------------------
    window = inject_renders_since(args.renders_dir, args.render_window_hours, now)
    state, detail = verdict_render_health(window, args.render_window_hours)
    checks.append(_check("render_health", state, detail, renders=len(window),
                         window_hours=args.render_window_hours))

    failures = [row["name"] for row in checks if row["state"] == STATE_FAIL]
    unjudgeable = [row["name"] for row in checks if row["state"] == STATE_NA]
    # ``volume`` / ``render_health`` are traffic-dependent: "no session asked for a
    # prompt" really is not a pass or a failure. The required checks are different —
    # if the rollback surface or the corpus containment cannot be judged, the run
    # must not report rc=0, because that would read as "the cutover is safe".
    required_na = [name for name in unjudgeable if name in REQUIRED_CHECKS]
    if failures:
        verdict, rc = "fail", 1
    elif required_na:
        verdict, rc = "unjudgeable", 2
    else:
        verdict, rc = "pass", 0
    return {
        "verdict": verdict,
        "rc": rc,
        "reason": "; ".join(failures) or ("; ".join(required_na) or None),
        "checks": checks,
        "failures": failures,
        "unjudgeable": unjudgeable,
        "metrics": metrics,
        "phase": phase,
        "cutover": cutover,
    }


# --------------------------------------------------------------------------- #
# Self-test (negative controls included)
# --------------------------------------------------------------------------- #


def self_test() -> int:
    cases: list[tuple[str, Any, Any]] = []
    now_ts = 1_763_000_000.0

    def t(label: str, got: Any, want: Any) -> None:
        cases.append((label, got, want))

    base = {"memory": 340, "user": 5, "key": 817, "project": 2888, "daily": 2927}
    t("parity: exact", verdict_parity(base, dict(base), {k: 0 for k in base}), STATE_PASS)
    t("parity: diff equals pending",
      verdict_parity(base, {**base, "key": 816}, {**{k: 0 for k in base}, "key": 1}), STATE_PASS)
    t("parity: dropped entry (negative control)",
      verdict_parity(base, {**base, "key": 800}, {k: 0 for k in base}), STATE_FAIL)
    t("parity: ledger ahead (negative control)",
      verdict_parity(base, {**base, "key": 900}, {k: 0 for k in base}), STATE_FAIL)

    t("lag: quiet source", verdict_lag(3600 * 6, 0), STATE_PASS)
    t("lag: pending inside contract", verdict_lag(120, 3), STATE_PASS)
    t("lag: pending outside contract (negative control)", verdict_lag(1200, 3), STATE_FAIL)
    t("lag: pending exactly at boundary", verdict_lag(300, 1), STATE_PASS)
    t("pending wait: files just written ⇒ small",
      verdict_pending_wait([now_ts - 30.0], now_ts) is not None
      and verdict_pending_wait([now_ts - 30.0], now_ts) <= 300, True)
    t("pending wait: backlog older than contract ⇒ late",
      verdict_pending_wait([now_ts - 1200.0], now_ts) > 300, True)
    t("pending wait: no mtimes ⇒ None (fall back, do not invent)",
      verdict_pending_wait([], now_ts), None)
    t("pending wait: future mtime clamps to 0",
      verdict_pending_wait([now_ts + 500.0], now_ts), 0.0)

    rows = [{"id": "unit_a", "slot": "s"}, {"id": "unit_b", "slot": None}]
    t("divergence: allowlisted", verdict_divergence([rows[0]], {"unit_a"}), STATE_PASS)
    t("divergence: leaked (negative control)", verdict_divergence(rows, {"unit_a"}), STATE_FAIL)
    t("divergence: no rows", verdict_divergence([], set()), STATE_PASS)

    now = _dt.datetime(2026, 11, 16, tzinfo=_dt.timezone.utc)
    fresh = {"ts": "2026-11-16T00:00:00Z", "chars": {"total": 82_207}, "truncated": 0}
    t("volume: fresh", verdict_volume(fresh, 100_000, now), STATE_PASS)
    t("volume: per-track truncated dict (renderer shape)",
      verdict_volume({**fresh, "truncated": {"memory": 0, "user": 0, "key": 2}}, 100_000, now), STATE_FAIL)
    t("volume: per-track dict all zero",
      verdict_volume({**fresh, "truncated": {"memory": 0, "user": 0, "key": 0}}, 100_000, now), STATE_PASS)
    t("volume: truncated (negative control)",
      verdict_volume({**fresh, "truncated": 3}, 100_000, now), STATE_FAIL)
    t("volume: over budget (negative control)",
      verdict_volume({**fresh, "chars": {"total": 120_000}}, 100_000, now), STATE_FAIL)
    t("volume: stale window", verdict_volume({**fresh, "ts": "2026-11-10T00:00:00Z"}, 100_000, now), STATE_NA)
    t("volume: missing", verdict_volume(None, 100_000, now), STATE_NA)

    t("expand hint: points at cli", verdict_expand_hint("用 `mem expand --id X` 取全文"), STATE_PASS)
    t("expand hint: tool-only (negative control)",
      verdict_expand_hint("用 memory action=expand+id 取全文"), STATE_FAIL)

    t("importer alive: fresh", verdict_importer_alive(600), STATE_PASS)
    t("importer alive: exactly at tolerance", verdict_importer_alive(IMPORTER_MAX_AGE_HOURS * 3600), STATE_PASS)
    t("importer alive: silent past tolerance (negative control)",
      verdict_importer_alive(IMPORTER_MAX_AGE_HOURS * 3600 + 60), STATE_FAIL)
    t("importer alive: log unreadable", verdict_importer_alive(None), STATE_NA)

    ok_render = {"ts": "2026-11-16T00:00:00Z", "mode": "inject", "ok": True}
    ok_after = {**ok_render, "ts": "2026-11-16T01:00:00Z"}
    t("render health: all ok", verdict_render_health([ok_render, ok_render]), STATE_PASS)
    t("render health: one timeout (negative control)",
      verdict_render_health([ok_render, {**ok_render, "ok": False, "error": "timeout"}]), STATE_FAIL)
    t("render health: empty window", verdict_render_health([]), STATE_NA)
    t("render health: single failure recovered later is NOT re-reported for 24 h",
      verdict_render_health([{**ok_render, "ok": False, "error": "timeout"}, ok_after]), STATE_PASS)
    t("render health: two failures are a recurrence even after recovery (negative control)",
      verdict_render_health([{**ok_render, "ok": False}, {**ok_render, "ts": "2026-11-16T00:30:00Z", "ok": False},
                             ok_after]), STATE_FAIL)
    t("render health: failure newer than the last success is unresolved (negative control)",
      verdict_render_health([ok_render, {**ok_render, "ts": "2026-11-16T02:00:00Z", "ok": False}]), STATE_FAIL)
    t("render health: failure without a timestamp cannot prove recovery (negative control)",
      verdict_render_health([ok_after, {"ok": False, "error": "timeout"}]), STATE_FAIL)

    # cutover-phase rules ----------------------------------------------------
    zeros = {k: 0 for k in base}
    t("containment: exact", verdict_containment(base, dict(base), zeros), STATE_PASS)
    t("containment: ledger surplus is expected after the flip (not drift)",
      verdict_containment(base, {**base, "key": 900}, zeros), STATE_PASS)
    t("containment: corpus entry missing from the ledger (negative control)",
      verdict_containment(base, {**base, "key": 800}, zeros), STATE_FAIL)
    t("containment: equal totals but one corpus entry is new (negative control)",
      verdict_containment(base, dict(base), {**zeros, "key": 1}), STATE_FAIL)
    t("containment: corpus text differs from the ledger (negative control)",
      verdict_containment(base, dict(base), zeros, {**zeros, "key": 1}), STATE_FAIL)
    t("containment: admission refused an entry (negative control)",
      verdict_containment(base, dict(base), zeros, zeros, 1), STATE_FAIL)
    t("containment: fresh pending import is still a hole in a frozen corpus (negative control)",
      verdict_containment(base, {**base, "key": 815}, {**zeros, "key": 2}), STATE_FAIL)
    t("containment: an empty corpus scan cannot judge (negative control)",
      verdict_containment({k: 0 for k in base}, base, zeros), STATE_NA)

    good_export = dict(rc=0, ok=True, mode="write", considered=100, ledger_total=100,
                       appended=97, skipped_existing=3, unplaceable=[], canary_ok=True,
                       error="")
    t("rollback: complete export", verdict_rollback_export(**good_export), STATE_PASS)
    t("rollback: exporter failed (negative control)",
      verdict_rollback_export(**{**good_export, "rc": 1}), STATE_FAIL)
    t("rollback: envelope not ok (negative control)",
      verdict_rollback_export(**{**good_export, "ok": False}), STATE_FAIL)
    t("rollback: dry-run report (negative control)",
      verdict_rollback_export(**{**good_export, "mode": "dry-run"}), STATE_FAIL)
    t("rollback: 0 units considered (negative control)",
      verdict_rollback_export(**{**good_export, "considered": 0, "ledger_total": 0,
                                 "appended": 0, "skipped_existing": 0}), STATE_FAIL)
    t("rollback: considered disagrees with the ledger (negative control)",
      verdict_rollback_export(**{**good_export, "considered": 101, "appended": 98}), STATE_FAIL)
    t("rollback: a unit the exporter cannot place (negative control)",
      verdict_rollback_export(**{**good_export, "unplaceable": ["unit_x"]}), STATE_FAIL)
    t("rollback: report and units disagree (negative control)",
      verdict_rollback_export(**{**good_export, "appended": 90, "skipped_existing": 1}), STATE_FAIL)
    t("rollback: report over-counts (negative control)",
      verdict_rollback_export(**{**good_export, "appended": 101}), STATE_FAIL)
    t("rollback: export read another database (negative control)",
      verdict_rollback_export(**{**good_export, "db_match": False}), STATE_FAIL)
    t("rollback: canary missing (negative control)",
      verdict_rollback_export(**{**good_export, "canary_ok": False}), STATE_FAIL)
    t("rollback: no canary readable ⇒ na, not pass",
      verdict_rollback_export(**{**good_export, "canary_ok": None}), STATE_NA)

    t("canary slice: skips separators and short lines",
      canary_slice("§\nok\n这是足够长的一行正文内容用来做金丝雀"), "这是足够长的一行正文内容用来做金丝雀")
    t("canary slice: nothing usable", canary_slice("§\n短"), None)

    phase_dir = tempfile.mkdtemp(prefix="dw-phase-test-")
    try:
        absent = os.path.join(phase_dir, "cutover.json")
        t("phase: no marker ⇒ dual-write", resolve_phase(absent)[0], PHASE_DUAL)
        with open(absent, "w", encoding="utf-8") as fh:
            json.dump({"schema": 1, "epoch": "2026-11-18T12:12:14Z"}, fh)
        t("phase: marker ⇒ cutover", resolve_phase(absent)[0], PHASE_CUTOVER)
        t("phase: explicit override wins", resolve_phase(absent, PHASE_DUAL)[0], PHASE_DUAL)
        t("phase: marker epoch is surfaced", resolve_phase(absent)[1].get("epoch"),
          "2026-11-18T12:12:14Z")
        with open(absent, "w", encoding="utf-8") as fh:
            json.dump({"schema": 1}, fh)  # no epoch
        t("phase: marker without epoch ⇒ cannot judge", resolve_phase(absent)[0], None)
        with open(absent, "w", encoding="utf-8") as fh:
            fh.write('{"schema": 1, "epoch": ')
        t("phase: half-written marker ⇒ cannot judge", resolve_phase(absent)[0], None)
        with open(absent, "w", encoding="utf-8") as fh:
            json.dump([1, 2], fh)
        t("phase: non-object marker ⇒ cannot judge", resolve_phase(absent)[0], None)
    finally:
        shutil.rmtree(phase_dir, ignore_errors=True)

    bad = 0
    for label, got, want in cases:
        # Two case shapes: a verdict tuple `(state, detail)` from the pure helpers, and
        # bare scalars/None for the newer predicates. One loop, so a new case cannot
        # silently skip the tally (an empty-denominator pass is the failure mode here).
        if isinstance(got, tuple):
            ok = got[0] == want
            seen, detail = got[0], f" — {got[1]}"
        else:
            ok = got == want
            seen, detail = got, ""
        bad += 0 if ok else 1
        print(("ok   " if ok else "FAIL ") + f"{label}: {seen!r} (want {want!r}){detail}")
    print(f"self-test: {len(cases) - bad}/{len(cases)} pass")
    return 0 if bad == 0 else 1


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def render_human(payload: dict[str, Any]) -> str:
    lines = [f"verdict={payload['verdict']} rc={payload['rc']}"]
    for row in payload["checks"]:
        lines.append(f"  [{row['state']:4}] {row['name']}: {row['detail']}")
    if payload.get("unjudgeable"):
        lines.append("na: " + ", ".join(payload["unjudgeable"]))
    if payload.get("failures"):
        lines.append("failures: " + ", ".join(payload["failures"]))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dual-write observability (plan §7.4)")
    parser.add_argument("--json", action="store_true", help="emit the machine payload only")
    parser.add_argument("--self-test", action="store_true", help="run the pure-function controls")
    parser.add_argument("--root", default=DEFAULT_ROOT)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--renders-dir", default=DEFAULT_RENDERS_DIR)
    parser.add_argument("--allowlist", default=DEFAULT_ALLOWLIST)
    parser.add_argument("--alias-map", default=DEFAULT_ALIAS_MAP)
    parser.add_argument("--profile-patch", default=DEFAULT_PROFILE_PATCH)
    parser.add_argument("--inject-text", default=DEFAULT_INJECT_TEXT)
    parser.add_argument("--import-log", default=DEFAULT_IMPORT_LOG)
    parser.add_argument("--cutover-marker", default=DEFAULT_CUTOVER)
    parser.add_argument("--phase", choices=(PHASE_DUAL, PHASE_CUTOVER), default=None,
                        help="override the phase (default: marker on disk decides)")
    parser.add_argument("--importer-max-age-hours", type=float, default=IMPORTER_MAX_AGE_HOURS)
    parser.add_argument("--render-window-hours", type=float, default=RENDER_WINDOW_HOURS)
    parser.add_argument("--max-lag-seconds", type=float, default=MAX_LAG_SECONDS)
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    payload = collect(args)
    payload["generatedAt"] = _iso(_now())
    payload["contract"] = {"max_lag_seconds": args.max_lag_seconds,
                           "hard_lag_seconds": HARD_LAG_SECONDS,
                           "phase": payload.get("phase")}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_human(payload))
    return int(payload["rc"])


if __name__ == "__main__":
    sys.exit(main())
