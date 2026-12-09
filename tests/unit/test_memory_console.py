"""Every `memory_console` threshold must be proven to fire.

Same contract as `tests/unit/test_shadow_alerts.py`, and for the same reason: a
threshold whose condition is renamed or edited away is otherwise invisible until
the day it was needed. One condition is broken at a time and the code is
asserted; a healthy baseline must produce **nothing**, so no threshold can pass
by firing on everything.

`tests/unit/test_shadow_alerts.py` documents the 2026-10-10 incident where a test
truncated the operator's real `alerts.jsonl`. The fixture here rebinds every
production path on the loaded module *and* on the `shadow_report` module it
imports, then a guard test asserts none of them can address the live state
directory.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Every code `evaluate_alerts` can emit. Kept explicit so adding a threshold
#: without a firing test fails the suite below.
DECLARED_CODES = {
    "shadow_alert_stale",
    "primary_unreachable",
    "primary_cli_missing",
    "cli_not_configured",
    "primary_unhealthy",
    "primary_embedding_degraded",
    "primary_reviews_pending",
    "primary_review_backlog",
    "memory_write_path_missing",
    "memory_write_path_stale",
    "memory_write_path_failed",
    "memory_phase_unknown",
    "memory_ledger_unreadable",
    "memory_ledger_empty",
    "memory_ledger_freshness_unknown",
    "memory_ledger_idle",
    "local_profile_growth",
}


def load_console_module():
    path = REPO_ROOT / "scripts" / "memory_console.py"
    spec = importlib.util.spec_from_file_location("memory_console_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def console(tmp_path_factory):
    """The module under test, with every production path redirected."""
    module = load_console_module()
    safe = tmp_path_factory.mktemp("memory-console-state")
    module.STATE_DIR = safe
    module.SNAPSHOT = safe / "memory-console-snapshot.json"
    module.LEDGER = safe / "memory-console-alerts.jsonl"
    module.MEM_SYNC_LOG = safe / "mem-sync.out.log"
    module.DSH_MEMORIES = safe / "memories"
    module.CUTOVER_MARKER = safe / "cutover.json"
    module.LEDGER_DB = safe / "service.sqlite3"
    # The imported report module owns the delivery URL and the shadow ledger.
    module.shadow.STATE_DIR = safe
    module.shadow.ALERTS = safe / "alerts.jsonl"
    module.shadow.LEDGER = safe / "backup-ledger.jsonl"
    module.shadow.ALERT_PUSH_URL = safe / "alert-push-url"
    return module


def test_fixture_redirects_every_production_path(console):
    """Guard: no test in this file may address the live state directory."""
    live = (Path.home() / ".local/share/los-memory-shadow",
            Path.home() / ".local/share/los-memory",
            Path.home() / ".dsh/memory-inject")
    paths = (console.STATE_DIR, console.SNAPSHOT, console.LEDGER, console.MEM_SYNC_LOG,
             console.DSH_MEMORIES, console.CUTOVER_MARKER, console.LEDGER_DB,
             console.shadow.ALERTS, console.shadow.LEDGER, console.shadow.ALERT_PUSH_URL)
    for path in paths:
        for root in live:
            assert root not in Path(path).parents, f"{path} still points into {root}"


def healthy_state(console, **overrides):
    """A state in which nothing should fire, so each test breaks exactly one thing."""
    state = {
        "generated_at": "2026-10-14T00:00:00+00:00",
        "primary": {
            "reachable": True,
            "status": "ok",
            "database": True,
            "embedding_degraded": False,
            "reviews": [],
            "health": {"pressure": "low", "total_backlog": 10,
                       "cleanup_backlog": 4, "relation_backlog": 6,
                       "daily_review_limit": 42, "growth_per_day": 1.0},
        },
        "write_path": {"exists": True, "age_hours": 1.0, "last": {"created": 0, "failed": 0}},
        "shadow": {"alert_ledger_age_hours": 0.5},
        "local_profiles": {"shared": {"exists": True, "rows": 10}},
        "profile_growth": {"shared": 0},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(state.get(key), dict):
            state[key] = {**state[key], **value}
        else:
            state[key] = value
    return state


def codes_for(console, state):
    return {alert["code"] for alert in console.evaluate_alerts(state)}


def test_healthy_state_produces_no_alerts(console):
    assert console.evaluate_alerts(healthy_state(console)) == []


def test_stale_shadow_watcher_fires(console):
    """The hourly shadow report cannot see its own silence; this script can."""
    stale = healthy_state(console, shadow={"alert_ledger_age_hours": 9.0})
    absent = healthy_state(console, shadow={"alert_ledger_age_hours": None})

    stale_alerts = console.evaluate_alerts(stale)
    absent_alerts = console.evaluate_alerts(absent)

    assert [a["code"] for a in stale_alerts] == ["shadow_alert_stale"]
    assert stale_alerts[0]["severity"] == "high"
    assert "9.0 h" in stale_alerts[0]["detail"]
    assert [a["code"] for a in absent_alerts] == ["shadow_alert_stale"]


def test_fresh_shadow_watcher_does_not_fire(console):
    assert console.evaluate_alerts(healthy_state(console)) == []


def test_unreachable_primary_fires(console):
    state = healthy_state(console, primary={"reachable": False, "error": "ConnectTimeout"})

    alerts = console.evaluate_alerts(state)

    assert [alert["code"] for alert in alerts] == ["primary_unreachable"]
    assert "ConnectTimeout" in alerts[0]["detail"]


def test_missing_cli_is_its_own_code_not_a_primary_outage(console):
    """A watcher that cannot find its own tool must not report the primary as down.

    Measured 2026-10-14 on the first launchd run of this script: launchd's PATH
    excludes /usr/local/bin, so `nmem` was not found and the alert said
    `primary_unreachable` about a healthy primary.
    """
    state = healthy_state(console, primary={
        "reachable": False, "error": "cli_missing: 'nmem' is not on PATH (/usr/bin:/bin)"})

    alerts = console.evaluate_alerts(state)

    assert [alert["code"] for alert in alerts] == ["primary_cli_missing"]
    assert "not on PATH" in alerts[0]["detail"]


def test_unconfigured_client_is_its_own_code_not_an_outage(console):
    """A missing client URL must not be reported as the primary being down.

    Measured 2026-12-06: `~/.nowledge-mem/config.json` was absent, `nmem` fell
    back to `http://127.0.0.1:14242`, and the alert said `primary_unreachable`
    for five days while the real primary answered 401 on another address.
    """
    state = healthy_state(console, primary={
        "reachable": False,
        "error": "cli_not_configured: nmem is using http://127.0.0.1:14242 because no "
                 "client URL is saved yet (/home/operator/.nowledge-mem/config.json); "
                 "configure it with `nmem config set --url <primary> --api-key <key>`"})

    alerts = console.evaluate_alerts(state)

    assert [alert["code"] for alert in alerts] == ["cli_not_configured"]
    assert "no client URL is saved" in alerts[0]["detail"]
    assert "primary_unreachable" not in alerts[0]["detail"]


def test_primary_state_classifies_a_default_client_url(console, monkeypatch):
    """`primary_state` asks the CLI which URL it used before blaming the primary."""
    calls = []

    def fake_run(args, timeout=30):
        calls.append(list(args))
        if args[:2] == ["status", "-j"]:
            return None, "connecting to http://127.0.0.1:14242: Connection refused"
        if args[:2] == ["config", "show"]:
            return {"configFile": "/home/operator/.nowledge-mem/config.json",
                    "effective": {"apiUrl": "http://127.0.0.1:14242",
                                  "apiUrlSource": "default", "apiKeyConfigured": False}}, None
        raise AssertionError(f"unexpected nmem call: {args}")

    monkeypatch.setattr(console, "run_nmem", fake_run)

    state = console.primary_state()

    assert state["reachable"] is False
    assert state["error"].startswith("cli_not_configured")
    assert ["status", "-j"] in calls and ["config", "show", "-j"] in calls


def test_primary_state_keeps_unreachable_when_client_is_configured(console, monkeypatch):
    """A configured client that cannot reach its primary is still a real outage."""
    def fake_run(args, timeout=30):
        if args[:2] == ["status", "-j"]:
            return None, "connection refused"
        if args[:2] == ["config", "show"]:
            return {"configFile": "/home/operator/.nowledge-mem/config.json",
                    "effective": {"apiUrl": "http://100.68.106.96:14242",
                                  "apiUrlSource": "config", "apiKeyConfigured": True}}, None
        raise AssertionError(f"unexpected nmem call: {args}")

    monkeypatch.setattr(console, "run_nmem", fake_run)

    state = console.primary_state()

    assert state["reachable"] is False
    assert state["error"] == "connection refused"


def test_run_nmem_classifies_a_missing_binary(console, monkeypatch):
    monkeypatch.setattr(console, "NMEM", "/nonexistent/nmem")

    payload, error = console.run_nmem(["status", "-j"])

    assert payload is None and error.startswith("cli_missing")


def test_unhealthy_primary_fires(console):
    state = healthy_state(console, primary={"status": "degraded", "database": False})

    assert "primary_unhealthy" in codes_for(console, state)


def test_degraded_embedding_fires(console):
    state = healthy_state(console, primary={"embedding_degraded": True})

    assert "primary_embedding_degraded" in codes_for(console, state)


def test_pending_review_fires_and_escalates_when_it_is_about_to_expire(console):
    now = datetime.datetime(2026, 10, 14, tzinfo=datetime.timezone.utc)
    far = healthy_state(console, primary={"reviews": [
        {"id": "evt-1", "type": "flag_contradiction", "expires_at": "2026-11-09T04:33:37Z"}]})
    near = healthy_state(console, primary={"reviews": [
        {"id": "evt-2", "type": "flag_contradiction", "expires_at": "2026-10-16T04:33:37Z"}]})

    medium = console.evaluate_alerts(far, now=now)
    high = console.evaluate_alerts(near, now=now)

    assert [alert["code"] for alert in medium] == ["primary_reviews_pending"]
    assert medium[0]["severity"] == "medium"
    assert high[0]["severity"] == "high", (
        "a review whose auto-discard is inside the warning window must escalate: "
        "the primary discards it silently with no second notice")
    assert "2026-10-16" in high[0]["detail"]


def test_review_backlog_over_budget_fires(console):
    state = healthy_state(console, primary={"health": {
        "total_backlog": 772, "cleanup_backlog": 162, "relation_backlog": 610,
        "pressure": "high", "daily_review_limit": 42, "growth_per_day": 54.03}})

    alerts = console.evaluate_alerts(state)

    assert [alert["code"] for alert in alerts] == ["primary_review_backlog"]
    assert "772" in alerts[0]["detail"] and "54.03" in alerts[0]["detail"]


def test_review_backlog_at_the_budget_does_not_fire(console):
    state = healthy_state(console, primary={
        "health": {"total_backlog": console.REVIEW_BACKLOG_BUDGET}})

    assert console.evaluate_alerts(state) == []


def test_missing_write_path_fires(console):
    state = healthy_state(console, write_path={"exists": False, "path": "/tmp/nope.log"})

    alerts = console.evaluate_alerts(state)

    assert [alert["code"] for alert in alerts] == ["memory_write_path_missing"]


def test_stale_write_path_fires(console):
    state = healthy_state(console, write_path={"exists": True, "age_hours": 7.0, "last": {}})

    assert "memory_write_path_stale" in codes_for(console, state)


def test_write_path_failure_fires(console):
    state = healthy_state(console, write_path={
        "exists": True, "age_hours": 1.0, "last": {"failed": 3}})

    alerts = console.evaluate_alerts(state)

    assert [alert["code"] for alert in alerts] == ["memory_write_path_failed"]
    assert "failed=3" in alerts[0]["detail"]


CUTOVER_EPOCH = "2026-11-18T12:18:38Z"


def cutover_write_path(**ledger):
    """A cutover-phase write path whose ledger is healthy unless overridden."""
    return {"mode": "cutover", "phase": "cutover", "epoch": CUTOVER_EPOCH,
            "marker": "/tmp/cutover.json", "retired_path": "/tmp/mem-sync.out.log",
            "ledger": {"path": "/tmp/service.sqlite3", "exists": True, "readable": True,
                       "units": 7_135, "age_hours": 49.0,
                       "last_write_at": "2026-11-30T13:51:59Z", **ledger}}


def iso_hours_ago(hours):
    moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def cutover_marker(tmp_path):
    """The real marker shape: `resolve_phase` rejects anything without schema=1."""
    marker = tmp_path / "cutover.json"
    marker.write_text(json.dumps({"schema": 1, "phase": "cutover", "epoch": CUTOVER_EPOCH}))
    return marker


def write_units_db(path, updated_ats, events=()):
    """Ledger fixture. `events` is (at, actor) so write attribution can be tested."""
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE units (id TEXT, updated_at TEXT)")
        connection.executemany("INSERT INTO units VALUES (?, ?)",
                               [(f"u{index}", moment) for index, moment in enumerate(updated_ats)])
        connection.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, at TEXT, actor TEXT)")
        connection.executemany("INSERT INTO events (at, actor) VALUES (?, ?)", list(events))
        connection.commit()
    finally:
        connection.close()


def test_cutover_does_not_demand_hourly_output(console, tmp_path, monkeypatch):
    """The regression: a 49 h old ledger is normal, not a high alert.

    Before 2026-12-01 the criterion read `mem-sync.out.log`, which the 2026-11-29
    uninstall stopped writing; every run then reported `memory_write_path_stale`
    from a path that no longer exists (measured 2026-12-01, 48 h of high alerts).
    The stale log is still on disk here on purpose: the fix must ignore it, not
    rely on its removal. The timestamps are relative so the test cannot expire.
    """
    db = tmp_path / "service.sqlite3"
    write_units_db(db, [iso_hours_ago(49)], events=[(iso_hours_ago(49), "cli")])
    marker = cutover_marker(tmp_path)
    log = tmp_path / "mem-sync.out.log"
    log.write_text("{}\n")
    stale = log.stat().st_mtime - 7 * 24 * 3600
    os.utime(log, (stale, stale))
    monkeypatch.setattr(console, "LEDGER_DB", db)
    monkeypatch.setattr(console, "CUTOVER_MARKER", marker)
    monkeypatch.setattr(console, "MEM_SYNC_LOG", log)

    state = healthy_state(console)
    state["write_path"] = console.write_path_state()

    assert state["write_path"]["mode"] == "cutover"
    assert console.evaluate_alerts(state) == []


def test_cutover_ledger_unreadable_fires(console):
    state = healthy_state(console, write_path=cutover_write_path(
        readable=False, error="OperationalError: no such table: units"))

    alerts = console.evaluate_alerts(state)

    assert [alert["code"] for alert in alerts] == ["memory_ledger_unreadable"]
    assert "no such table" in alerts[0]["detail"]


def test_cutover_empty_ledger_fires(console):
    state = healthy_state(console, write_path=cutover_write_path(units=0))

    alerts = console.evaluate_alerts(state)

    assert [alert["code"] for alert in alerts] == ["memory_ledger_empty"]


def test_cutover_ledger_idle_is_an_advisory_not_a_high_alert(console):
    state = healthy_state(console, write_path=cutover_write_path(
        age_hours=console.LEDGER_IDLE_ADVISORY_DAYS * 24 + 1))

    alerts = console.evaluate_alerts(state)

    assert [alert["code"] for alert in alerts] == ["memory_ledger_idle"]
    assert alerts[0]["severity"] == "medium"


def test_cutover_marker_moves_write_path_state_onto_the_ledger(console, tmp_path, monkeypatch):
    db = tmp_path / "service.sqlite3"
    five_hours_ago = iso_hours_ago(5)
    write_units_db(db, [iso_hours_ago(1), iso_hours_ago(300)],
                   events=[(five_hours_ago, "cli"), (iso_hours_ago(1), "import:evolve")])
    monkeypatch.setattr(console, "LEDGER_DB", db)
    monkeypatch.setattr(console, "CUTOVER_MARKER", cutover_marker(tmp_path))

    state = console.write_path_state()

    ledger = state["ledger"]
    assert state["mode"] == "cutover"
    assert state["epoch"] == CUTOVER_EPOCH
    assert ledger["readable"] is True
    assert ledger["units"] == 2
    assert ledger["last_write_at"] == five_hours_ago
    assert 4.5 < ledger["age_hours"] < 5.5
    # The unit column is newer (an import touched it) and must not be the criterion.
    assert ledger["last_unit_update_at"] == iso_hours_ago(1)


def test_cutover_idleness_ignores_import_and_archive_bumps(console, tmp_path, monkeypatch):
    """A fresh `units.updated_at` from the importer must not hide a dead writer."""
    db = tmp_path / "service.sqlite3"
    write_units_db(db, [iso_hours_ago(1)],
                   events=[(iso_hours_ago(1), "import:evolve"),
                           (iso_hours_ago(24 * (console.LEDGER_IDLE_ADVISORY_DAYS + 1)), "cli")])
    monkeypatch.setattr(console, "LEDGER_DB", db)
    monkeypatch.setattr(console, "CUTOVER_MARKER", cutover_marker(tmp_path))

    state = healthy_state(console)
    state["write_path"] = console.write_path_state()

    assert "memory_ledger_idle" in codes_for(console, state)


def test_cutover_naive_timestamp_does_not_raise(console, tmp_path, monkeypatch):
    """`aware - naive` is a TypeError; one bad row must not abort the whole run."""
    db = tmp_path / "service.sqlite3"
    naive = (datetime.datetime.now(datetime.timezone.utc)
             - datetime.timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S")
    write_units_db(db, [naive], events=[(naive, "cli")])
    monkeypatch.setattr(console, "LEDGER_DB", db)
    monkeypatch.setattr(console, "CUTOVER_MARKER", cutover_marker(tmp_path))

    ledger = console.write_path_state()["ledger"]

    assert 4.5 < ledger["age_hours"] < 5.5


def test_naive_timestamps_are_read_as_utc(console):
    """Not as local time: `astimezone` alone would shift a +08:00 host by 8 h."""
    moment = console._utc_moment("2026-01-01 00:00:00")

    assert moment == datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)


def test_cutover_unparsable_timestamp_is_reported_unknown_not_fresh(console, tmp_path, monkeypatch):
    db = tmp_path / "service.sqlite3"
    write_units_db(db, [iso_hours_ago(1)], events=[("not-a-time", "cli")])
    monkeypatch.setattr(console, "LEDGER_DB", db)
    monkeypatch.setattr(console, "CUTOVER_MARKER", cutover_marker(tmp_path))

    state = healthy_state(console)
    state["write_path"] = console.write_path_state()

    assert state["write_path"]["ledger"]["age_hours"] is None
    assert [alert["code"] for alert in console.evaluate_alerts(state)] == [
        "memory_ledger_freshness_unknown"]


def test_cutover_future_timestamp_is_reported_unknown(console):
    """A clock that disagrees with the database must not read as 'just wrote'."""
    state = healthy_state(console, write_path=cutover_write_path(age_hours=-3.0))

    assert [alert["code"] for alert in console.evaluate_alerts(state)] == [
        "memory_ledger_freshness_unknown"]


def test_missing_marker_falls_back_to_the_log_criterion(console, tmp_path, monkeypatch):
    """Rollback is deleting the marker: the old criterion must come back."""
    log = tmp_path / "mem-sync.out.log"
    log.write_text("")
    stale = log.stat().st_mtime - 7 * 3600
    os.utime(log, (stale, stale))
    monkeypatch.setattr(console, "CUTOVER_MARKER", tmp_path / "absent.json")
    monkeypatch.setattr(console, "MEM_SYNC_LOG", log)

    state = console.write_path_state()

    assert "mode" not in state
    assert state["age_hours"] > console.MAX_WRITE_PATH_AGE_HOURS
    assert "memory_write_path_stale" in codes_for(
        console, healthy_state(console, write_path=state))


def test_untrusted_marker_reports_unknown_phase(console, tmp_path, monkeypatch):
    """A half-written marker must not resurrect the retired-log criterion.

    `dual_write_observe.resolve_phase` is the single parser for this fact; it
    returns `None` for a marker without schema=1. Falling back to the log there
    would reproduce the 2026-11-29 false red the moment the marker was truncated.
    """
    marker = tmp_path / "cutover.json"
    marker.write_text(json.dumps({"phase": "cutover", "epoch": CUTOVER_EPOCH}))
    log = tmp_path / "mem-sync.out.log"
    log.write_text("")
    stale = log.stat().st_mtime - 7 * 24 * 3600
    os.utime(log, (stale, stale))
    monkeypatch.setattr(console, "CUTOVER_MARKER", marker)
    monkeypatch.setattr(console, "MEM_SYNC_LOG", log)

    state = console.write_path_state()

    assert state["mode"] == "unknown"
    assert "schema" in state["reason"]
    assert [alert["code"] for alert in console.evaluate_alerts(
        healthy_state(console, write_path=state))] == ["memory_phase_unknown"]


def test_a_broken_marker_is_not_treated_as_dual_write(console, tmp_path, monkeypatch):
    marker = tmp_path / "cutover.json"
    marker.write_text("{not json")
    monkeypatch.setattr(console, "CUTOVER_MARKER", marker)

    assert console.phase_state()[0] is None
    assert console.write_path_state()["mode"] == "unknown"


def test_local_profile_growth_fires(console):
    state = healthy_state(console, profile_growth={"shared": 18, "codex": 0})

    alerts = console.evaluate_alerts(state)

    assert [alert["code"] for alert in alerts] == ["local_profile_growth"]
    assert "shared gained 18 rows" in alerts[0]["detail"]


def test_growth_below_the_alert_threshold_does_not_fire(console):
    state = healthy_state(console, profile_growth={"shared": console.PROFILE_GROWTH_ALERT_ROWS - 1})

    assert console.evaluate_alerts(state) == []


def test_every_declared_code_has_a_firing_test(console):
    """Adding a threshold without proving it fires must fail this suite."""
    fired = set()
    fired |= codes_for(console, healthy_state(console, shadow={"alert_ledger_age_hours": 9.0}))
    fired |= codes_for(console, healthy_state(console, primary={"reachable": False}))
    fired |= codes_for(console, healthy_state(console, primary={
        "reachable": False, "error": "cli_missing: 'nmem' is not on PATH"}))
    fired |= codes_for(console, healthy_state(console, primary={
        "reachable": False,
        "error": "cli_not_configured: nmem is using http://127.0.0.1:14242 because "
                 "no client URL is saved yet; configure it with `nmem config set`"}))
    fired |= codes_for(console, healthy_state(console, primary={"status": "bad"}))
    fired |= codes_for(console, healthy_state(console, primary={"embedding_degraded": True}))
    fired |= codes_for(console, healthy_state(console, primary={
        "reviews": [{"expires_at": "2026-11-09T04:33:37Z"}]}))
    fired |= codes_for(console, healthy_state(console, primary={
        "health": {"total_backlog": 9999}}))
    fired |= codes_for(console, healthy_state(console, write_path={"exists": False}))
    fired |= codes_for(console, healthy_state(console, write_path={"exists": True,
                                                                   "age_hours": 99.0}))
    fired |= codes_for(console, healthy_state(console, write_path={
        "exists": True, "age_hours": 1.0, "last": {"failed": 1}}))
    fired |= codes_for(console, healthy_state(console, write_path=cutover_write_path(
        readable=False, error="OperationalError: no such table: units")))
    fired |= codes_for(console, healthy_state(console, write_path=cutover_write_path(units=0)))
    fired |= codes_for(console, healthy_state(console, write_path=cutover_write_path(
        age_hours=None)))
    fired |= codes_for(console, healthy_state(console, write_path={
        "mode": "unknown", "reason": "cutover marker invalid", "marker": "/tmp/cutover.json"}))
    fired |= codes_for(console, healthy_state(console, write_path=cutover_write_path(
        age_hours=console.LEDGER_IDLE_ADVISORY_DAYS * 24 + 1)))
    fired |= codes_for(console, healthy_state(console, profile_growth={"shared": 18}))

    assert fired == DECLARED_CODES, f"untested or undeclared codes: {fired ^ DECLARED_CODES}"


def test_snapshot_round_trip_and_growth_math(console, tmp_path):
    path = tmp_path / "snap.json"
    current = {"shared": {"rows": 20}, "codex": {"rows": 7}}

    console.write_snapshot(current, "2026-10-14T00:00:00+00:00", path=path)
    snapshot = console.read_snapshot(path)
    growth = console.profile_growth({"shared": {"rows": 38}, "codex": {"rows": 7}}, snapshot)

    assert snapshot["profiles"] == {"shared": 20, "codex": 7}
    assert growth == {"shared": 18, "codex": 0}


def test_read_snapshot_tolerates_missing_and_broken_files(console, tmp_path):
    assert console.read_snapshot(tmp_path / "absent.json") is None
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert console.read_snapshot(broken) is None


def test_profile_growth_is_empty_without_a_snapshot(console):
    assert console.profile_growth({"shared": {"rows": 5}}, None) == {}


def test_write_path_state_reads_the_last_json_line(console, tmp_path):
    log = tmp_path / "mem-sync.out.log"
    log.write_text('{"entries": 10, "failed": 0}\nnoise\n{"entries": 11, "failed": 2}\n')
    console.MEM_SYNC_LOG = log

    state = console.write_path_state()

    assert state["last"] == {"entries": 11, "failed": 2}, (
        "the newest run is the last JSON line, not the first")
    assert state["age_hours"] >= 0


def test_write_path_state_reports_a_missing_log(console, tmp_path):
    console.MEM_SYNC_LOG = tmp_path / "absent.log"

    state = console.write_path_state()

    assert state["exists"] is False


def test_primary_state_reports_unreachable_without_raising(console, monkeypatch):
    monkeypatch.setattr(console, "run_nmem", lambda *a, **k: (None, "ConnectTimeout"))

    state = console.primary_state()

    assert state["reachable"] is False and "ConnectTimeout" in state["error"]


def test_primary_state_summarizes_inbox_and_health(console, monkeypatch):
    status = {"status": "ok", "server_version": "0.10.86", "cli_version": "0.10.98",
              "database": True, "embedding": {"degraded": False}}
    stats = {"memories": 2341, "threads": 417}
    inbox = {"review_count": 1, "attention_count": 4,
             "health": {"health": {"state": "needs_review", "pressure": "high",
                                   "total_maintenance_review_backlog_count": 772}},
             "reviews": [{"id": "evt-1", "event_type": "flag_contradiction",
                          "severity": "action_required", "title": "Possible contradiction",
                          "review": {"expires_at": "2026-11-09T04:33:37Z",
                                     "recommended_action": "keep_both_linked"}}]}
    responses = {("status", "-j"): status, ("stats", "-j"): stats,
                 ("feed", "inbox", "-j"): inbox}
    monkeypatch.setattr(console, "run_nmem", lambda args, **k: (responses.get(tuple(args)), None))

    state = console.primary_state()

    assert state["stats"]["memories"] == 2341
    assert state["health"]["total_backlog"] == 772
    assert state["reviews"][0]["recommended_action"] == "keep_both_linked"
    assert state["reviews"][0]["expires_at"] == "2026-11-09T04:33:37Z"


def test_render_includes_the_sections_and_the_alerts(console):
    state = healthy_state(console)
    state["shadow"] = {"total": 1, "active": 1, "sync": {"missing": 0, "errors": [],
                                                         "tombstones_deferred": 0},
                       "index_state": "ready", "storage": {}, "probe_verdict": "ok",
                       "probe_recent_rate": 1.0, "backup_age_hours": 1.0,
                       "backup_readback_ok": True, "alert_ledger_age_hours": 0.5,
                       "active_alerts": []}
    state["write_path"] = {**state["write_path"], "dsh_tracks": 16, "dsh_daily_files": 46}

    text = console.render(state, console.evaluate_alerts(state))

    for marker in ("[影子镜像 / M3]", "[主库 / Nowledge]", "[写入路径 / DSH -> 主库]",
                   "[本地 profile", "[阈值判定]", "全部满足"):
        assert marker in text


def test_render_distinguishes_an_unconfigured_cli_from_an_outage(console):
    """The text must say "cannot judge" when the client has no target.

    The alert layer got a separate code on 2026-12-06; the report still printed
    不可达 for the same state, which is the sentence a reader repeats.
    """
    shadow = {"total": 1, "active": 1, "sync": {"missing": 0, "errors": [],
                                                "tombstones_deferred": 0},
              "index_state": "ready", "storage": {}, "probe_verdict": "ok",
              "probe_recent_rate": 1.0, "backup_age_hours": 1.0,
              "backup_readback_ok": True, "alert_ledger_age_hours": 0.5,
              "active_alerts": []}
    unconfigured = healthy_state(console, primary={
        "reachable": False,
        "error": "cli_not_configured: nmem is using http://127.0.0.1:14242 "
                 "because no client URL is saved yet"}, shadow=shadow)
    outage = healthy_state(console, primary={"reachable": False, "error": "Connection refused"},
                           shadow=shadow)

    unconfigured_text = console.render(unconfigured, console.evaluate_alerts(unconfigured))
    outage_text = console.render(outage, console.evaluate_alerts(outage))

    assert "CLI 未配置" in unconfigured_text
    assert "主库状态未知" in unconfigured_text
    assert "不可达" not in unconfigured_text
    assert "不可达" in outage_text


def test_codex_target_parser_reads_the_mcp_url(console, monkeypatch, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('[mcp_servers.nowledge-mem]\nurl = "http://100.68.106.96:14242/mcp/"\n',
                      encoding="utf-8")
    monkeypatch.setattr(console, "CODEX_CONFIG", config)

    url = console.codex_primary_url()

    assert url == "http://100.68.106.96:14242/mcp/"
    assert console._same_target(url, "http://100.68.106.96:14242") is True
    assert console._same_target(url, "http://127.0.0.1:14242") is False


def test_render_flags_a_target_mismatch(console, monkeypatch, tmp_path):
    """A healthy service on the wrong host is the failure this line exists for."""
    config = tmp_path / "config.toml"
    config.write_text('[mcp_servers.nowledge-mem]\nurl = "http://10.0.0.2:14242/mcp/"\n',
                      encoding="utf-8")
    monkeypatch.setattr(console, "CODEX_CONFIG", config)
    state = healthy_state(console, primary={"api_url": "http://10.0.0.1:14242"})
    state["shadow"] = {"total": 1, "active": 1, "sync": {"missing": 0, "errors": [],
                                                         "tombstones_deferred": 0},
                       "index_state": "ready", "storage": {}, "probe_verdict": "ok",
                       "probe_recent_rate": 1.0, "backup_age_hours": 1.0,
                       "backup_readback_ok": True, "alert_ledger_age_hours": 0.5,
                       "active_alerts": []}

    text = console.render(state, console.evaluate_alerts(state))

    assert "目标一致性  不一致" in text


def test_render_shows_the_ledger_in_the_cutover_phase(console):
    state = healthy_state(console, write_path=cutover_write_path())
    state["shadow"] = {"total": 1, "active": 1, "sync": {"missing": 0, "errors": [],
                                                         "tombstones_deferred": 0},
                       "index_state": "ready", "storage": {}, "probe_verdict": "ok",
                       "probe_recent_rate": 1.0, "backup_age_hours": 1.0,
                       "backup_readback_ok": True, "alert_ledger_age_hours": 0.5,
                       "active_alerts": []}

    text = console.render(state, console.evaluate_alerts(state))

    assert "[写入路径 / cutover：账本]" in text
    assert "7135 units" in text
    assert "已退役" in text
    assert "[写入路径 / DSH -> 主库]" not in text


def test_alert_mode_records_an_empty_ledger_row_and_exits_zero(console, monkeypatch, tmp_path):
    console.LEDGER = tmp_path / "console-alerts.jsonl"
    monkeypatch.setattr(console, "collect", lambda snapshot=None: healthy_state(console))
    monkeypatch.setattr(console, "read_snapshot", lambda: None)
    monkeypatch.setattr(console, "write_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(console.shadow, "alert_push_url", lambda: None)

    code = console.main(["alert", "--no-notify"])

    assert code == 0, "a healthy state with no channel configured is not a failure"
    rows = [json.loads(line) for line in console.LEDGER.read_text().splitlines() if line]
    assert len(rows) == 1
    assert rows[0]["alerts"] == []
    assert rows[0]["delivery"]["state"] == "suppressed"


def test_alert_mode_exits_nonzero_and_records_the_alert(console, monkeypatch, tmp_path):
    console.LEDGER = tmp_path / "console-alerts.jsonl"
    broken = healthy_state(console, write_path={"exists": False, "path": "/tmp/nope"})
    monkeypatch.setattr(console, "collect", lambda snapshot=None: broken)
    monkeypatch.setattr(console, "read_snapshot", lambda: None)
    monkeypatch.setattr(console, "write_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(console.shadow, "alert_push_url", lambda: None)

    code = console.main(["alert", "--no-notify"])

    assert code == 1
    rows = [json.loads(line) for line in console.LEDGER.read_text().splitlines() if line]
    assert [alert["code"] for alert in rows[0]["alerts"]] == ["memory_write_path_missing"]


def test_alert_mode_exit_zero_treats_delivered_alerts_as_success(console, monkeypatch, tmp_path):
    console.LEDGER = tmp_path / "console-alerts.jsonl"
    broken = healthy_state(console, write_path={"exists": False, "path": "/tmp/nope"})
    monkeypatch.setattr(console, "collect", lambda snapshot=None: broken)
    monkeypatch.setattr(console, "read_snapshot", lambda: None)
    monkeypatch.setattr(console, "write_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(console, "deliver",
                        lambda *a, **k: {"state": "pushed", "key": "test", "detail": "ok"})

    code = console.main(["alert", "--exit-zero"])

    assert code == 0, "a delivered alert set is a successful alert run"
    rows = [json.loads(line) for line in console.LEDGER.read_text().splitlines() if line]
    assert [alert["code"] for alert in rows[0]["alerts"]] == ["memory_write_path_missing"]


def test_alert_ledger_cap_addresses_this_scripts_ledger(console, tmp_path):
    """`alert` owns a second ledger, so it must cap that one, not the shadow's."""
    console.LEDGER = tmp_path / "console-alerts.jsonl"
    console.LEDGER.write_text('{"alerts": []}\n')

    cap = console.shadow.cap_ledger(path=console.LEDGER)

    assert cap.get("path") == str(console.LEDGER)
    assert cap.get("rotated") is False, "a tiny ledger has nothing to rotate"


class _FakeRun:
    """Captures the argv the delivery path would execute."""

    def __init__(self, returncode=0, stdout='{"ok":true}'):
        self.calls = []
        self.returncode = returncode
        self.stdout = stdout

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, "")


def test_deliver_names_the_sender_and_keys_on_the_state(console, tmp_path):
    script = tmp_path / "feishu-push.sh"
    script.write_text("#!/bin/sh\n")
    console.FEISHU_PUSH = script
    runner = _FakeRun()

    result = console.deliver(
        [{"code": "primary_review_backlog", "severity": "medium", "detail": "backlog 772"}],
        "2026-10-14T00:00:00+00:00", before=None, runner=runner)

    argv = runner.calls[0]
    assert result["state"] == "pushed"
    assert "--key" in argv and "memory-console-2026-10-14-primary_review_backlog" in argv
    body = argv[-1]
    assert body.startswith("记忆总览："), "the message must name the sender, not the monitor"
    assert "backlog 772" in body


def test_deliver_announces_recovery_once_the_alerts_clear(console, tmp_path):
    script = tmp_path / "feishu-push.sh"
    script.write_text("#!/bin/sh\n")
    console.FEISHU_PUSH = script
    runner = _FakeRun()

    result = console.deliver([], "2026-10-14T00:00:00+00:00",
                             before=[{"code": "primary_review_backlog"}], runner=runner)

    assert result["state"] == "pushed"
    assert "已恢复正常" in runner.calls[0][-1]
    assert "primary_review_backlog" in runner.calls[0][-1]


def test_deliver_stays_silent_with_nothing_to_say(console, tmp_path):
    script = tmp_path / "feishu-push.sh"
    script.write_text("#!/bin/sh\n")
    console.FEISHU_PUSH = script
    runner = _FakeRun()

    result = console.deliver([], "2026-10-14T00:00:00+00:00", before=[], runner=runner)

    assert result["state"] == "silent"
    assert runner.calls == [], "an all-clear with no prior alerts must not send"


def test_deliver_reports_a_missing_channel(console, tmp_path):
    console.FEISHU_PUSH = tmp_path / "absent.sh"

    result = console.deliver([{"code": "x", "severity": "high", "detail": "d"}],
                             "2026-10-14T00:00:00+00:00", runner=_FakeRun())

    assert result["state"] == "unconfigured"


def test_deliver_reports_a_failed_send(console, tmp_path):
    script = tmp_path / "feishu-push.sh"
    script.write_text("#!/bin/sh\n")
    console.FEISHU_PUSH = script

    result = console.deliver([{"code": "x", "severity": "high", "detail": "d"}],
                             "2026-10-14T00:00:00+00:00", runner=_FakeRun(returncode=3))

    assert result["state"] == "failed" and "exit 3" in result["detail"]
