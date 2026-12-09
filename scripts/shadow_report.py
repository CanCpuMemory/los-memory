#!/usr/bin/env python3
"""Period operation report and alert evaluation for the M3 Nowledge shadow.

Reads only: the M3 sync log, the M3 shadow database (via `shadow status` /
`shadow summary`), and the local off-host backup ledger. Nothing here writes to
M3, so it is safe to run on a schedule.

Why the log *and* the database: the log holds per-run history (and survives a
database rebuild), while the database holds point-in-time coverage, freshness and
the metering ledger. A report that reads only one of them cannot tell "the job
stopped running" apart from "the job runs but nothing changes".
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.parse
import urllib.request

M3_HOST = os.environ.get("SHADOW_M3_HOST", "m3-t")
M3_LOG = os.environ.get("SHADOW_M3_LOG", "~/.local/share/los-memory-shadow/sync.out.log")
M3_DB = os.environ.get("SHADOW_M3_DB", "~/.local/share/los-memory-shadow/shadow.sqlite3")
M3_PROBE_LOG = os.environ.get(
    "SHADOW_M3_PROBE_LOG", "~/.local/share/los-memory-shadow/recall-probe.out.log")
STATE_DIR = Path(os.environ.get("SHADOW_STATE_DIR",
                                Path.home() / ".local/share/los-memory-shadow"))
LEDGER = STATE_DIR / "backup-ledger.jsonl"
ALERTS = STATE_DIR / "alerts.jsonl"
# A Uptime Kuma *push* URL (or any endpoint accepting ?status=up|down&msg=).
# Unset keeps the pre-existing behaviour: the ledger plus a non-zero exit.
ALERT_PUSH_URL = STATE_DIR / "alert-push-url"

# Thresholds. Each is a stated budget from the design docs, not a tuned guess.
MAX_OLDEST_VERIFY_HOURS = 24      # migration gate 1
MAX_SILENCE_MINUTES = 30          # 300 s cadence + slack before "job died"
MAX_BACKUP_AGE_HOURS = 24         # RPO gate
MANIFEST_DROP_RATIO = 0.95        # a listing that suddenly shrinks is suspicious
MAX_RECALL_PROBE_AGE_HOURS = 12   # probe runs every 6 h; two missed runs is silence


def ssh(host, command):
    return subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                           host, command], capture_output=True, check=False)


def fetch_log():
    result = ssh(M3_HOST, f"cat {M3_LOG}")
    if result.returncode != 0:
        raise SystemExit("cannot read the M3 sync log: " + result.stderr.decode()[:500])
    runs = []
    for line in result.stdout.decode(errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            runs.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return runs


def fetch_status():
    result = ssh(M3_HOST, f"cd ~ && python3 -m memory_tool.shadow status --db {M3_DB}")
    if result.returncode != 0:
        # fall back to the deployed release, which has the module on its path
        result = ssh(M3_HOST, "cd ~/.local/share/los-memory-shadow && "
                              f"ls -td releases/*/ | head -1 | xargs -I{{}} sh -c "
                              f"'cd {{}} && python3 -m memory_tool.shadow status --db {M3_DB}'")
    if result.returncode != 0:
        # 第三条回退：远端**直读库**（标准库 sqlite3，不需要 M3 上装 memory_tool）。
        # 跨机面越薄越好 ——「某台没装包」这种失败形态不该出现在一条判断链上；
        # 而它一旦发生，就会让判定退回到某个更早的取值（本文件 2026-10-15 的争议正源于此）。
        script = ("python3 - <<'PY'\n"
                  "import json, os, sqlite3\n"
                  f"c = sqlite3.connect(os.path.expanduser({M3_DB!r}))\n"
                  "r = c.execute('SELECT count(*), sum(active), min(verified_at), max(verified_at) "
                  "FROM records').fetchone()\n"
                  "a = c.execute('SELECT min(verified_at) FROM records WHERE active=1').fetchone()[0]\n"
                  "print(json.dumps({'total': r[0], 'active': r[1], "
                  "'oldest_verified_at': r[2], 'oldest_active_verified_at': a, "
                  "'max_verified_at': r[3], 'source': 'sqlite-direct'}))\n"
                  "PY")
        result = ssh(M3_HOST, script)
    if result.returncode != 0:
        raise SystemExit("cannot read shadow status: " + result.stderr.decode()[:500])
    status = json.loads(result.stdout.decode())
    # Deployed releases before 2026-12-09 only expose the all-records oldest,
    # which includes tombstones deliberately rechecked once per 24 h. Ask the
    # same DB for active-only oldest so a tombstone cannot make a healthy
    # active mirror page as stale.
    if status.get("oldest_active_verified_at") is None:
        space = status.get("space_id", "default")
        script = ("python3 - <<'PY'\n"
                  "import json, os, sqlite3\n"
                  f"c = sqlite3.connect(os.path.expanduser({M3_DB!r}))\n"
                  f"r = c.execute('SELECT min(verified_at) FROM records WHERE space=? AND active=1', ({space!r},)).fetchone()\n"
                  "print(json.dumps({'oldest_active_verified_at': r[0]}))\n"
                  "PY")
        extra = ssh(M3_HOST, script)
        if extra.returncode == 0:
            try:
                status["oldest_active_verified_at"] = json.loads(
                    extra.stdout.decode())["oldest_active_verified_at"]
            except (ValueError, KeyError, TypeError):
                pass
    return status


def alert_inputs(status, stats, backups, probe):
    """报警据以判定的**输入**。必须落盘。

    为什么（2026-10-15 实测）：影子层的 `stale_verification` 在 21:24/22:25 报 24.1h/24.0h，
    而同一时段直读远端库得到的是 2.5h —— 两边**都无法从留存的记录里复核**，因为
    `alerts.jsonl` 只记了 alerts 与 delivery，判定的输入（status/stats/阈值）只在内存里过了一遍。
    于是任何争议都只能靠现场复现，而现场已经过去了。

    判据：一条历史告警必须能**只用这条记录**复算出同一个结论。
    """
    return {
        "thresholds": {
            "max_oldest_verify_hours": MAX_OLDEST_VERIFY_HOURS,
            "max_silence_minutes": MAX_SILENCE_MINUTES,
            "max_backup_age_hours": MAX_BACKUP_AGE_HOURS,
            "manifest_drop_ratio": MANIFEST_DROP_RATIO,
            "max_recall_probe_age_hours": MAX_RECALL_PROBE_AGE_HOURS,
        },
        "status": status,
        "stats": stats,
        "backups": backups,
        "probe": probe,
    }


def disk_state():
    """Data-directory growth, and the WAL that a reader must never copy raw."""
    result = ssh(M3_HOST, "cd ~/.local/share/los-memory-shadow && "
                          "du -sk . 2>/dev/null | cut -f1 && "
                          "stat -f '%z' shadow.sqlite3 2>/dev/null && "
                          "stat -f '%z' shadow.sqlite3-wal 2>/dev/null || true")
    lines = [line.strip() for line in result.stdout.decode().splitlines() if line.strip()]
    if result.returncode != 0 or not lines:
        return {"error": "unavailable"}
    values = [int(line) for line in lines if line.isdigit()]
    return {"total_bytes": values[0] * 1024 if len(values) > 0 else None,
            "db_bytes": values[1] if len(values) > 1 else None,
            "wal_bytes": values[2] if len(values) > 2 else None}


def handshake_state():
    """Probe the *same* path clients use, so the report answers 'can clients reach it'.

    A config file existing is not reachability; this performs a real MCP
    initialize + tools/list over the launcher the clients point at.
    """
    script = ('printf \'%s\\n\' \'{"jsonrpc":"2.0","id":1,"method":"initialize",'
              '"params":{"protocolVersion":"2025-06-18"}}\' '
              '\'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\' | '
              '~/.local/share/los-memory-shadow/serve')
    result = ssh(M3_HOST, script)
    tools, server = None, None
    for line in result.stdout.decode(errors="replace").splitlines():
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if payload.get("id") == 2 and "result" in payload:
            tools = [entry["name"] for entry in payload["result"].get("tools", [])]
        if payload.get("id") == 1 and "result" in payload:
            server = payload["result"].get("serverInfo", {}).get("name")
    return {"ok": tools is not None, "server": server, "tools": tools}


def backup_state():
    if not LEDGER.exists():
        return {"last": None, "newest_age_hours": None}
    entries = [json.loads(line) for line in LEDGER.read_text().splitlines() if line.strip()]
    if not entries:
        return {"last": None, "newest_age_hours": None}
    last = entries[-1]
    return {"last": last, "newest_age_hours": round((datetime.datetime.now().timestamp()
                                                     - last["ts"]) / 3600, 2)}


def recall_probe_state():
    """The newest `shadow recall-probe` verdict, or why there isn't one.

    The probe is the only instrument that can see a primary which reports
    `Search Index: available` while content written after some point is
    unretrievable — every other threshold in this file reads the mirror's own
    health and is structurally blind to that. Reporting it without alarming on
    it would leave the blind spot *recorded* rather than *watched*.

    The file itself carries the run time (the probe payload has none), so age
    comes from the log's mtime.
    """
    result = ssh(M3_HOST, f"stat -f '%m' {M3_PROBE_LOG} 2>/dev/null; "
                          f"tail -n 1 {M3_PROBE_LOG} 2>/dev/null || true")
    if result.returncode != 0:
        return {"state": "unreadable", "detail": result.stderr.decode()[:200]}
    lines = [line for line in result.stdout.decode(errors="replace").splitlines() if line.strip()]
    if not lines:
        return {"state": "absent", "detail": "no recall-probe output yet"}
    try:
        modified = float(lines[0])
    except ValueError:
        return {"state": "unreadable", "detail": "cannot read the probe log mtime"}
    if len(lines) < 2:
        return {"state": "absent", "detail": "probe log exists but holds no result"}
    try:
        payload = json.loads(lines[-1])
    except json.JSONDecodeError:
        return {"state": "unreadable", "detail": "newest probe line is not JSON"}
    return {"state": "ok",
            "verdict": payload.get("verdict"),
            "recent_rate": payload.get("recent_rate"),
            "control_rate": payload.get("control_rate"),
            "recent_probes": payload.get("recent_probes"),
            "control_probes": payload.get("control_probes"),
            "errors": payload.get("errors"),
            "age_hours": round((datetime.datetime.now().timestamp() - modified) / 3600, 2)}


def alert_push_url():
    """Where to deliver, if anywhere: env wins, then a 0600 file, else nothing."""
    from_env = os.environ.get("SHADOW_ALERT_PUSH_URL")
    if from_env:
        return from_env.strip()
    try:
        if ALERT_PUSH_URL.exists():
            return ALERT_PUSH_URL.read_text().strip() or None
    except OSError:
        return None
    return None


def cap_ledger(max_bytes=8 * 1024 * 1024, keep=5, path=None):
    """Cap `alerts.jsonl`, which is written by this script on M1.

    It was first added to the *M3* maintenance job's rotation list — but the
    ledger lives on M1, where the alert job runs, so that entry only ever
    reported `missing`. Rather than add a fourth launchd job on the other host,
    the writer caps its own file, reusing the tested `rotate_log`.

    `path` defaults to this script's own ledger so existing callers are
    unchanged; `scripts/memory_console.py` passes its own, because a second
    writer with an uncapped ledger would recreate the problem this solves.

    The import is lazy and the outcome is returned, never raised: this runs on
    the alert path, and a rotation problem must not stop an alert from being
    recorded.
    """
    # launchd runs this as `python3 /path/to/scripts/shadow_report.py`, which puts
    # `scripts/` on sys.path -- not the repository root -- so the package is not
    # importable by default. Pytest hides that (it inserts the rootdir), which is
    # why this was caught by the live run rather than by the unit tests.
    root = str(Path(__file__).resolve().parents[1])
    try:
        if root not in sys.path:
            sys.path.insert(0, root)
        from memory_tool.shadow import rotate_log
    except Exception as error:  # noqa: BLE001 - any import failure is reported, not fatal
        return {"rotated": False, "reason": f"rotate unavailable: {type(error).__name__}"}
    try:
        return rotate_log(Path(path) if path else ALERTS, max_bytes, keep)
    except OSError as error:
        return {"rotated": False, "reason": f"{type(error).__name__}: {error}"[:200]}


def write_push_url(url, path=None):
    """Store (or clear) the delivery URL, always at 0600.

    The URL embeds a push token, so this directory is 0700 and the file is
    created under `umask 077` plus an explicit chmod. This project already had
    one incident where a webhook token ended up world-readable in a 644 plist
    (see `kuma-webhook-bridge-wrapper.sh`), so the permission is set here rather
    than left to whatever shell redirection the operator used.
    """
    target = Path(path or ALERT_PUSH_URL)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not url:
        if target.exists():
            target.unlink()
            return {"state": "cleared", "path": str(target)}
        return {"state": "absent", "path": str(target)}
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("push URL must start with http:// or https://")
    previous = os.umask(0o077)
    try:
        target.write_text(url)
    finally:
        os.umask(previous)
    os.chmod(target, 0o600)
    return {"state": "written", "path": str(target),
            "mode": oct(target.stat().st_mode & 0o777),
            "next": "run `shadow_report.py alert` to push the real status"}


def notify(url, alerts, generated_at, label="los-memory shadow"):
    """Best-effort delivery, recorded either way.

    The project already has exactly one notification chain — Uptime Kuma
    webhook -> kuma-webhook-bridge -> `feishu-push.sh` -> Feishu — so this
    reuses it rather than adding a second one. A *push* monitor is preferred
    over a plain webhook because it also detects a watcher that stopped
    running: on 2026-10-10 the alert job silently missed four hourly runs while
    M1 slept, and an alert-only channel cannot see that.

    `label` names the sender in the message, so one channel can carry more than
    one watcher without the reader having to guess which one spoke.

    Delivery failure is recorded and makes the job exit non-zero. A channel that
    can break without saying so would reproduce the blindness the thresholds
    were added to remove.
    """
    if not url:
        return {"state": "unconfigured",
                "detail": "no push URL; alerts are recorded to the ledger and the job "
                          "exits 1, but nothing is notified"}
    status = "down" if alerts else "up"
    if alerts:
        summary = "; ".join(f"{alert['code']}({alert['severity']})" for alert in alerts)
        message = f"{label}: {len(alerts)} alert(s) - {summary}"
    else:
        message = f"{label}: all thresholds satisfied"
    separator = "&" if "?" in url else "?"
    target = f"{url}{separator}status={status}&msg={urllib.parse.quote(message)}"
    try:
        with urllib.request.urlopen(target, timeout=10) as response:
            code, body = response.status, response.read(200).decode(errors="replace").strip()
        return {"state": "pushed", "status": status, "http_status": code, "detail": body[:200]}
    except Exception as error:  # noqa: BLE001 - any transport failure is a delivery failure
        return {"state": "failed", "status": status,
                "detail": f"{type(error).__name__}: {error}"[:200]}


def analyse(runs, now=None):
    now = now or datetime.datetime.now().timestamp()
    starts = [run.get("started_at") for run in runs if run.get("started_at")]
    if not starts:
        return {"runs": 0}
    gaps = [starts[index + 1] - starts[index] for index in range(len(starts) - 1)]
    ideal = (starts[-1] - starts[0]) / 300 if starts[-1] > starts[0] else 0
    with_errors = [run for run in runs if run.get("errors")]
    daily = {}
    for run in runs:
        day = datetime.datetime.fromtimestamp(run["started_at"]).strftime("%Y-%m-%d")
        bucket = daily.setdefault(day, {"runs": 0, "errors": 0, "changed": 0, "checked": 0,
                                        "missing": 0})
        bucket["runs"] += 1
        bucket["checked"] += run.get("checked", 0)
        bucket["changed"] += run.get("changed", 0)
        bucket["missing"] += run.get("missing", 0)
        bucket["errors"] += 1 if run.get("errors") else 0
    metered = [run for run in runs if run.get("bytes")]
    return {
        "runs": len(runs),
        "first": datetime.datetime.fromtimestamp(starts[0]).isoformat(timespec="seconds"),
        "last": datetime.datetime.fromtimestamp(starts[-1]).isoformat(timespec="seconds"),
        "span_days": round((starts[-1] - starts[0]) / 86400, 2),
        "expected_runs": int(ideal),
        "cadence_pct": round(len(runs) / ideal * 100, 1) if ideal else None,
        "median_gap_seconds": round(sorted(gaps)[len(gaps) // 2], 1) if gaps else None,
        "max_gap_minutes": round(max(gaps) / 60, 1) if gaps else None,
        "runs_with_errors": len(with_errors),
        "total_checked": sum(run.get("checked", 0) for run in runs),
        "total_changed": sum(run.get("changed", 0) for run in runs),
        "seconds_since_last_run": round(now - starts[-1], 1),
        "metered_runs": len(metered),
        "metered_bytes": sum(run.get("bytes", 0) for run in metered),
        "metered_requests": sum(run.get("requests", 0) for run in metered),
        "daily": daily,
    }


def evaluate_alerts(status, stats, backups, runs, probe):
    """Every threshold, including the probe state, which is required.

    `probe` has no default on purpose: it feeds the only threshold that looks
    outside the mirror, and a default would let a future caller silently skip
    it — which is the exact failure mode (a blind spot nobody watches) this
    threshold exists to remove.
    """
    if probe is None:
        raise ValueError("probe state is required; omitting it would silently skip the "
                         "only threshold that looks outside the mirror")
    alerts = []
    oldest = status.get("oldest_active_verified_at")
    if oldest is None:
        oldest = status.get("oldest_verified_at")
    if oldest:
        age_hours = (datetime.datetime.now().timestamp() - oldest) / 3600
        if age_hours > MAX_OLDEST_VERIFY_HOURS:
            alerts.append({"code": "stale_verification", "severity": "high",
                           "detail": f"oldest active verified record is {age_hours:.1f}h old "
                                     f"(budget {MAX_OLDEST_VERIFY_HOURS}h)"})
    silence = stats.get("seconds_since_last_run")
    if silence is not None and silence > MAX_SILENCE_MINUTES * 60:
        alerts.append({"code": "sync_silent", "severity": "high",
                       "detail": f"no sync run for {silence / 60:.1f} min "
                                 f"(budget {MAX_SILENCE_MINUTES} min) — is the launchd job alive?"})
    metering = status.get("metering", {})
    if metering.get("errors"):
        alerts.append({"code": "sync_errors", "severity": "high",
                       "detail": f"{metering['errors']} failed run(s) in the last "
                                 f"{metering.get('window_hours')}h"})
    index = status.get("search_index", {})
    if status.get("total") and index.get("state") != "ready":
        alerts.append({"code": "index_not_ready", "severity": "high",
                       "detail": f"search_index.state = {index.get('state')}"})
    coverage = status.get("contract", {})
    if status.get("total") and not coverage.get("project_assigned"):
        alerts.append({"code": "contract_empty", "severity": "medium",
                       "detail": "no record carries a contract project — the facet rebuild "
                                 "may not have run"})
    manifests = [run.get("manifest_count") for run in runs if run.get("manifest_count")]
    if len(manifests) >= 2 and manifests[-1] < manifests[-2] * MANIFEST_DROP_RATIO:
        alerts.append({"code": "manifest_shrank", "severity": "high",
                       "detail": f"manifest {manifests[-2]} -> {manifests[-1]}"})
    age = backups.get("newest_age_hours")
    if age is None:
        alerts.append({"code": "no_offhost_backup", "severity": "high",
                       "detail": "no off-host backup ledger entry"})
    elif age > MAX_BACKUP_AGE_HOURS:
        alerts.append({"code": "backup_stale", "severity": "high",
                       "detail": f"newest off-host backup is {age}h old "
                                 f"(budget {MAX_BACKUP_AGE_HOURS}h)"})

    # The one threshold that looks outside the mirror. This condition is
    # expected to keep firing until the primary's index is repaired; that is the
    # point — it is an external defect, and silencing it would restore exactly
    # the blindness the probe was built to remove. Tracked in TODO.md.
    state = probe.get("state")
    if state == "absent":
        alerts.append({"code": "recall_probe_absent", "severity": "medium",
                       "detail": "no recall-probe result: the primary-retrieval blind spot "
                                 "is not being watched"})
    elif state == "unreadable":
        alerts.append({"code": "recall_probe_unreadable", "severity": "medium",
                       "detail": f"cannot read the recall-probe result: {probe.get('detail')}"})
    elif state == "ok":
        probe_age = probe.get("age_hours")
        if probe_age is not None and probe_age > MAX_RECALL_PROBE_AGE_HOURS:
            alerts.append({"code": "recall_probe_stale", "severity": "high",
                           "detail": f"newest recall probe is {probe_age}h old "
                                     f"(budget {MAX_RECALL_PROBE_AGE_HOURS}h, 6 h job) — "
                                     f"the blind spot is unwatched again"})
        # `primary_not_answering` is deliberately not alerted here: the mirror's
        # own `sync_errors`/`stale_verification` thresholds already cover a dead
        # primary, and double-reporting one outage as two codes trains the reader
        # to ignore both.
        if probe.get("verdict") == "stale_projection_suspected":
            alerts.append({"code": "primary_stale_projection", "severity": "high",
                           "detail": "primary answers control probes "
                                     f"({probe.get('control_rate')}) but not recent ones "
                                     f"(recent_rate {probe.get('recent_rate')}, "
                                     f"{probe.get('recent_probes')} probes) while still "
                                     "reporting search_index available"})
    return alerts


def _mb(value):
    return "n/a" if not value else f"{value / 1048576:.1f} MiB"


def render_markdown(stats, status, backups, alerts, generated_at, disk=None, handshake=None,
                    probe=None):
    lines = ["# 影子服务运行报告", "",
             f"生成时间：{generated_at}。数据来源：M3 `sync.out.log`、M3 影子库 `shadow status`、"
             "本机异机备份台账。只读采集。", ""]
    lines += ["## 1. 可用性与调度", "",
              "| 指标 | 实测 |", "| --- | --- |",
              f"| 成功/失败轮数 | {stats.get('runs')} / {stats.get('runs_with_errors')} |",
              f"| 观察窗口 | {stats.get('first')} → {stats.get('last')}"
              f"（{stats.get('span_days')} 天） |",
              f"| 到位率（对 300 s 理想轮数） | {stats.get('cadence_pct')}% |",
              f"| 中位间隔 / 最大间隔 | {stats.get('median_gap_seconds')} s / "
              f"{stats.get('max_gap_minutes')} min |",
              f"| 距最近一轮 | {stats.get('seconds_since_last_run')} s |",
              f"| 累计 checked / changed | {stats.get('total_checked')} / "
              f"{stats.get('total_changed')} |", ""]
    lines += ["## 2. 覆盖与新鲜度", "",
              "| 指标 | 实测 |", "| --- | --- |",
              f"| 记录 total / active | {status.get('total')} / {status.get('active')} |",
              f"| unhydrated | {(status.get('sync') or {}).get('unhydrated')} |",
              f"| 最旧 active 验证时间 | {datetime.datetime.fromtimestamp(status.get('oldest_active_verified_at') or status['oldest_verified_at']).isoformat(timespec='seconds') if (status.get('oldest_active_verified_at') or status.get('oldest_verified_at')) else None} |",
              f"| 检索索引 | {status.get('search_index', {}).get('state')}"
              f"（indexed {status.get('search_index', {}).get('indexed')}） |",
              f"| 契约覆盖 | project {status.get('contract', {}).get('project_assigned')}"
              f"/{status.get('contract', {}).get('records')}"
              f"（{status.get('contract', {}).get('project_coverage')}），"
              f"claim_undeclared {status.get('contract', {}).get('claim_undeclared')} |",
              f"| 失败台账 | {status.get('error_ledger', {}).get('size')} 条 |", ""]
    metering = status.get("metering", {})
    lines += ["## 3. 流量计量", "",
              "| 指标 | 实测 |", "| --- | --- |",
              f"| 计量轮数（滚动 {metering.get('window_hours')}h） | {metering.get('runs')} |",
              f"| 响应字节 | {metering.get('bytes')} |",
              f"| 请求数 | {metering.get('requests')} |",
              f"| 预计日流量 | {metering.get('projected_bytes_per_day')} |",
              f"| 日志内可计量轮数 | {stats.get('metered_runs')}"
              f"（累计 {stats.get('metered_bytes')} 字节 / {stats.get('metered_requests')} 请求） |", ""]
    last = backups.get("last") or {}
    lines += ["## 4. 异机备份", "",
              "| 指标 | 实测 |", "| --- | --- |",
              f"| 最近备份 | {last.get('name')} |",
              f"| 大小 / 记录数 | {last.get('bytes')} / {last.get('records')} |",
              f"| 回读校验 | {last.get('readback_ok')} |",
              f"| 距今天数（小时） | {backups.get('newest_age_hours')} |",
              f"| 上次 RTO | {last.get('total_seconds')} s（备份） |", ""]
    lines += ["## 5. 每日明细", "",
              "| 日期 | 轮数 | 失败 | checked | changed | missing |", "| --- | --- | --- | --- | --- | --- |"]
    for day in sorted(stats.get("daily", {})):
        bucket = stats["daily"][day]
        lines.append(f"| {day} | {bucket['runs']} | {bucket['errors']} | {bucket['checked']} | "
                     f"{bucket['changed']} | {bucket['missing']} |")
    lines += ["", "## 6. 告警", ""]
    if alerts:
        lines += ["| 代码 | 级别 | 详情 |", "| --- | --- | --- |"]
        lines += [f"| {item['code']} | {item['severity']} | {item['detail']} |" for item in alerts]
    else:
        lines.append("无告警：所有门槛（最旧验证 ≤24h、轮询未中断、无失败轮、索引 ready、"
                     "契约非空、清单未骤降、异机备份 ≤24h）均满足。")
    if disk:
        lines += ["", "## 6b. 磁盘与容量", "",
                  "| 指标 | 实测 |", "| --- | --- |",
                  f"| 数据目录 | {_mb(disk.get('total_bytes'))} |",
                  f"| shadow.sqlite3 | {_mb(disk.get('db_bytes'))} |",
                  f"| 预写日志 WAL | {_mb(disk.get('wal_bytes'))} |"]
    if handshake is not None:
        lines += ["", "## 6c. 客户端可达性（走客户端同一条路径实测）", "",
                  "| 指标 | 实测 |", "| --- | --- |",
                  f"| MCP 握手 | {'OK' if handshake.get('ok') else 'FAILED'} |",
                  f"| serverInfo.name | {handshake.get('server')} |",
                  f"| 工具面 | {handshake.get('tools')} |"]
    if probe is not None:
        lines += ["", "## 6d. 主库召回探测（唯一看向主库的指标）", "",
                  "| 指标 | 实测 |", "| --- | --- |"]
        if probe.get("state") == "ok":
            lines += [f"| 判定 | **{probe.get('verdict')}** |",
                      f"| recent_rate | {probe.get('recent_rate')} "
                      f"（{probe.get('recent_probes')} 个探针） |",
                      f"| control_rate | {probe.get('control_rate')} "
                      f"（{probe.get('control_probes')} 个探针） |",
                      f"| 距离最近一次探测 | {probe.get('age_hours')} h "
                      f"（预算 {MAX_RECALL_PROBE_AGE_HOURS} h） |",
                      f"| 探测自身错误 | {probe.get('errors')} |",
                      "",
                      "`stale_projection_suspected` 表示主库**在应答**（control 健康）但取不回近期内容，"
                      "而它同时报 `search_index available`。该条会持续告警直到主库修复——这是刻意的，"
                      "静音它就等于恢复它当初能静默两周的盲区。"]
        else:
            lines += [f"| 状态 | {probe.get('state')}（{probe.get('detail')}） |"]
    lines += ["", "## 7. 未达标项与口径说明", "",
              "- 14 天窗口的**正式**判定必须在窗口满 14 天后重跑本脚本；本报告若早于该时点，"
              "只作为滚动观察，不能当作门槛已通过。",
              "- 到位率不是 SLA：缺口可能来自休眠/重启，需与 `max_gap_minutes` 一起读。",
              "- 流量只有本轮计量上线后的数据；上线前的历史轮次不计入 `metered_*`。", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    subparsers = parser.add_subparsers(dest="action", required=True)
    report = subparsers.add_parser("report")
    report.add_argument("--out", default=None, help="write markdown here as well as stdout")
    subparsers.add_parser("alert")
    push = subparsers.add_parser("set-push-url",
                                 help="store the delivery URL (0600), or clear it")
    push.add_argument("--url", default=None, help="omit to clear the stored URL")
    args = parser.parse_args()
    os.umask(0o077)

    # Handled before any fetch: configuring delivery must not depend on M3 being
    # reachable, and must not append to the ledger.
    if args.action == "set-push-url":
        try:
            result = write_push_url(args.url)
        except ValueError as error:
            raise SystemExit(f"invalid push URL: {error}") from None
        print(json.dumps(result, ensure_ascii=False))
        return

    runs = fetch_log()
    status = fetch_status()
    backups = backup_state()
    probe = recall_probe_state()
    stats = analyse(runs)
    alerts = evaluate_alerts(status, stats, backups, runs, probe)
    generated_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")

    if args.action == "alert":
        STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        rotation = cap_ledger()
        delivery = notify(alert_push_url(), alerts, generated_at)
        record = {"ts": datetime.datetime.now().timestamp(), "generated_at": generated_at,
                  "alerts": alerts, "delivery": delivery, "ledger_cap": rotation,
                  "inputs": alert_inputs(status, stats, backups, probe)}
        with open(ALERTS, "a") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        os.chmod(ALERTS, 0o600)
        print(json.dumps(record, ensure_ascii=False))
        # Exit non-zero for a broken channel too: a delivery path that fails
        # quietly is the failure this whole exercise is about.
        raise SystemExit(1 if (alerts or delivery["state"] == "failed") else 0)

    disk, handshake = disk_state(), handshake_state()
    markdown = render_markdown(stats, status, backups, alerts, generated_at, disk, handshake,
                               probe)
    if args.out:
        Path(args.out).write_text(markdown)
    print(markdown)
    print(json.dumps({"stats": stats, "alerts": alerts,
                      "metering": status.get("metering"),
                      "contract": status.get("contract"),
                      "disk": disk, "handshake": handshake, "recall_probe": probe},
                     ensure_ascii=False, default=str),
          file=sys.stderr)


if __name__ == "__main__":
    main()
