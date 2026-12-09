# P0 监控基线与修复（2026-12-09）

状态：P0 监控面通过
范围：M1 的 shadow-alert、memory-console-alert、memory-inject-observe；M3 影子状态只读。
结论：三个 M1 作业均已 exit 0；影子 active oldest 11.48 h（预算 24 h）；最近一次影子告警为空；console 的两条 medium 告警已投递并按日去重；inject-observe 为 pass。

## 1. 修复

### 1.1 stale_verification 不再被 tombstone 触发

- 现象：2026-12-09 12:18 报 oldest verified 24.1 h，13:18 自动恢复。
- 根因：status 的 oldest_verified_at 统计全部 records，包含 204 条 inactive/tombstone。tombstone 按设计最多 24 h 才重新探活，因此会在 24 h 边界反复触发。
- 改动：
  - memory_tool/shadow.py status 新增 oldest_active_verified_at（active=1 的最小 verified_at）。
  - scripts/shadow_report.py 的 stale_verification 改用 active-only；旧版 status 缺字段时，额外用远端 sqlite 查一次 active-only 最小值。
  - 报告表改为“最旧 active 验证时间”。
- 证据：active oldest 11.48 h；all-records oldest 23.15 h；inactive oldest 23.15 h（204 条）。

### 1.2 console alert 不再把“有告警”当作业失败

- 现象：memory-console-alert 每 3 h 因两条 medium 告警 exit 1；launchd 看起来是红的。
- 改动：
  - scripts/memory_console.py 新增 --exit-zero。
  - plist ProgramArguments 增加 --exit-zero。
  - 语义：告警集合成功投递/记录（pushed/silent/suppressed）⇒ exit 0；投递失败（failed）或无渠道（unconfigured）仍 exit 1。告警本身继续进 memory-console-alerts.jsonl 和飞书。
- 证据：2026-12-09 14:27 的 console 运行 delivery.state=pushed（dedup），exit 0。

### 1.3 inject-observe 的 currency 不再被 sqlite3 CLI 组合坑到

- 现象：13:58 的 verdict=fail，failures=currency: 读不到账本；手动重跑又 pass。
- 根因：本机 sqlite3 3.54.0 在 Node spawnSync 下对 -readonly/-cmd 的参数解析会把 SQL 误判成文件名；叠加小时级导入的写锁，出现假红。
- 改动：
  - countLedgerUnits 改为 sqlite3 库路径 + SQL 字符串。
  - SQL 前置 PRAGMA busy_timeout=5000 和 PRAGMA query_only=ON。
  - 读取失败重试 2 次，每次间隔 500 ms。
- 证据：observe.mjs 连续 3 次 pass；observe-run.sh 一次 pass rc=0。

## 2. 基线（2026-12-09 14:27 CST）

| 面 | 数值 |
| --- | --- |
| 影子 records | total 11,430 / active 11,226 |
| 影子 oldest active / all | 11.48 h / 23.15 h |
| tombstones | 204 |
| 同步 | missing 0 / errors 0 / index ready |
| 影子存储 | 747.2 MiB（freelist 221.2 MiB，FTS 297.4 MiB） |
| 异机备份 | 9.75 h 前，readback true |
| 召回探针 | ok，recent_rate 1.0 |
| 本地账本 | 7,403 units，136.2 MiB，最后写入 06:10Z |
| Nowledge | status ok；backlog 3,215（cleanup 161 / relation 3,054）；growth 91.43/日 vs 上限 114/日；待裁决 2 条 |
| M1 作业 | shadow-alert 0 / console-alert 0 / inject-observe 0 |

## 3. 验证

    cd ~/syncfolder/project/los-memory
    python3 -m pytest tests/unit/test_shadow_alerts.py tests/unit/test_shadow.py tests/unit/test_memory_console.py -q
    # 133 passed

    cd ~/syncfolder/project/dsplugins/dsh-memory-inject
    npm test
    # 115 passed
    node scripts/observe.mjs --json --window-hours 24   # 3/3 pass
    bash scripts/observe-run.sh --window-hours 24       # pass rc=0

    launchctl list | grep -E 'memory-console-alert|los-memory-shadow-alert|memory-inject-observe'
    # 三个作业 last exit code 均为 0

影子告警账本最后一行：alerts=[]；console 最近一行：delivery=pushed，alerts 为两条 medium（primary_reviews_pending / primary_review_backlog）。

## 4. 残留

- memory-console.err.log 里仍有 2026-12-07 的 SSH timeout 旧行，文件 mtime 12-07；当前 fetch_status 已正常，不需要把旧行当现状。后续可在日志轮转时清掉。
- 两条 medium 告警是 Nowledge 主库维护压力（backlog 3,215，增长接近审核上限），属于真实运营项，不是 P0 监控故障。
- 影子 storage/freshness 仍贴着预算：all-records oldest 23.15 h 是 tombstone 的 24 h 设计；active 11.48 h 有余量。freelist 221.2 MiB、FTS 297.4 MiB，后续按 shadow compact/VACUUM 策略处理。
- 本次只完成 P0；B2a 对照实验和 B3 契约缺口尚未开始。

