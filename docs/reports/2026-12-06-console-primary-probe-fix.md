# memory-console 主库探活假红：根因与修复（2026-12-06）

## 0. 结论

不是 Nowledge 主库挂了，是本机 `nmem` CLI **没有客户端连接配置**：它回退到默认
`http://127.0.0.1:14242`（本机没有服务），而真实主库在 `http://100.68.106.96:14242`（tailnet）。
补上 `nmem config` 后 `nmem status/stats/feed` 全部恢复，`primary_unreachable` 告警消失；
剩下的 `primary_reviews_pending` / `primary_review_backlog` 是真实的维护压力，不是故障。

## 1. 症状（可复核）

- `~/.local/share/los-memory-shadow/memory-console-alerts.jsonl`：
  自 **2026-12-01T11:40Z** 起连续 **37 条** `primary_unreachable`（`severity: high`），
  每 3 h 一轮；飞书去重后每天一条。此前最后一次纯净不可达行是 11-27，中间夹着
  `memory_write_path_stale`。
- `nmem status` 手工执行同样失败：
  `connecting to http://127.0.0.1:14242 … tcp connect error: Connection refused (os error 61)`。
- `nmem doctor` 直接点名：
  `credential home /Users/echerlos/.nowledge-mem/config.json not present — using http://127.0.0.1:14242 (default), no api key`。

## 2. 根因

`scripts/memory_console.py` 通过 `subprocess` 调 `nmem status -j` / `nmem stats -j` /
`nmem feed inbox -j`（`run_nmem()`），探活地址完全由 CLI 的客户端配置决定。
本机 `~/.nowledge-mem/` 目录存在（且 12-01 16:39 有 `session-sync/` 写入），但 `config.json`
不存在 ⇒ CLI 走默认 localhost ⇒ 探活必然失败，且 `stats`/`inbox` 一起拿不到（主库统计为空）。

真实主库地址以两个外部证据为准：

1. `~/.codex/config.toml` 的 `[mcp_servers.nowledge-mem] url = http://100.68.106.96:14242/mcp/`；
2. `curl http://100.68.106.96:14242/health/details` → **401**（活着，缺鉴权）。

## 3. 修复（只写工具自己的凭据 home，不改用户配置）

```bash
KEY=$(/Users/echerlos/.local/bin/keychain-credential print --service NMEM_API_KEY --account echerlos)
nmem config set --url http://100.68.106.96:14242 --api-key "$KEY"
chmod 600 ~/.nowledge-mem/config.json     # 实测已是 -rw------- 
```

没有改 `~/.codex/config.toml`、没有把密钥写进 plist/文档；密钥仍在 Keychain，
`config.json` 是 `nmem` 自己的凭据文件（0600）。

## 4. 验证（2026-12-06 13:39–13:40 本地）

| 检查 | 结果 |
| --- | --- |
| `nmem status -j` | `status: ok`，`mode: remote`，server/cli 0.10.86 / 0.10.101，embedding 未降级 |
| `nmem stats -j` | `memories 11,218 / threads 1,098 / entities 2,911 / labels 5,658 / communities 25` |
| `nmem feed inbox -j` | 正常返回 reviews |
| `python3 scripts/memory_console.py alert` | **`primary_unreachable` 消失**；剩 `primary_reviews_pending`（2 条，最近自动丢弃 2027-01-01）与 `primary_review_backlog`（3,422：cleanup 161 / relation 3,261，增长 112.63/天，审核上限 135/天） |

## 5. 残留与回滚

- 残留：两条 medium 告警是**真实的**维护压力（backlog 3,422、增长接近上限），不要当噪声抑制；
  处置见 scorecard §4 第 8 项（人工参与/提额）。
- 回滚：`nmem config client clear`（或删除 `~/.nowledge-mem/config.json`），行为回到 12-06 之前。
- 防复发（**2026-12-06 已做**）：`primary_state()` 在 `nmem status` 失败后会再问一次
  `nmem config show -j`；若 `effective.apiUrlSource == "default"`（即本机没有保存地址），
  错误前缀改为 `cli_not_configured`，`evaluate_alerts()` 发出**独立告警码** `cli_not_configured`
  （detail 直接给修复命令），不再报 `primary_unreachable`。回归在
  `tests/unit/test_memory_console.py`：新增 3 例（未配置 / 已配置但真不可达 / `primary_state` 先问
  再判），并把它加进 `DECLARED_CODES` 的“每个码必须有开火测试”守卫。
