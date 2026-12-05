# 删除消费者清单（2026-12-05）

> 工具：[`scripts/deletion_manifest.py`](../../scripts/deletion_manifest.py)（`--self-test 7/7`，可复跑）。
> 口径：runtime = 从真实入口（console script、文档里的 `python -m`、`scripts/` 的 import、
> MCP stdio 入口 `shadow_mcp`）可达；deprecated = approval 迁移面；tests_only / documented_only /
> unreachable 依次是“只有测试 / 只有文档 / 都没有”的剩余。**静态不可达不等于没有消费者。**

## 1. 结论先行

- **整模块删除的理论上限是 27.70%（10,435 / 37,678 行）**，不是 50%。
- 即使把这 27.70% 全删掉，仍有 **72.30%（27,243 行）** 是运行面；要到 50%（18,839 行）必须再删
  **8,404 行运行面代码**——那是砍功能，不是清理。
- **安全删除集 = 0 个模块。** 唯一“零 importer / 零测试 / 零文档”的
  `memory_tool.schema.validator`（235 行）是一个未导出的公共工具模块，仓库内无消费者，但外部
  是否 import 无法由静态分析证明；按 Codex 的规则（静态可达只能提供候选），不在本轮删除。
- **approval 仍不能删**：16 个模块 / 5,610 行（14.89%），但没有迁移完成的机械证据（见 §3）。

## 2. 分类（整模块）

| category | modules | LOC | 占全仓 | 含义 |
| --- | ---: | ---: | ---: | --- |
| runtime | 68 | 27,243 | **72.30%** | 任一真实入口可达 |
| deprecated | 16 | 5,610 | **14.89%** | approval 迁移面，不能直接删 |
| documented_only | 18 | 4,287 | **11.38%** | 只有文档引用，没有运行路径 |
| tests_only | 2 | 303 | **0.80%** | 只有测试引用 |
| unreachable | 1 | 235 | **0.62%** | 无运行时/测试/文档路径（不等于无外部消费者） |
| **非运行合计** | **37** | **10,435** | **27.70%** | 整模块删除的天花板 |

（百分比按 37,678 行；四舍五入。）

## 3. approval 为什么还不能删

Codex 2026-12-05 的审阅结论：`dual_write_observe` 记录的是**记忆写路径 cutover**，不能证明
approval 迁移完成。approval 自身还有 `local-only` / `dual-write` / `remote-only` 三种配置
（`migrate_out/approval/config.py`），仓库仍有公开用法与迁移测试。删除前至少要补齐：

1. 每个部署的远端接管证据（哪些客户端已经不再调用 approval）；
2. 数据与未完成请求的对账（迁移窗口内没有悬挂请求）；
3. 调用方迁移清单（CLI、脚本、集成方）；
4. 回退恢复演练（删掉后能按备份恢复）；
5. 迁移回归结果与观察窗口/阈值。

缺任一条即不通过。**本轮只出清单，不删 approval。**

## 4. 唯一“零消费者”候选

`memory_tool/schema/validator.py`：235 行，`importers=[]`、`tests=0`、`docs=0`，不在
`schema/__init__.py` 的 `__all__` 里。它是 JSON Schema 的可选校验工具（无消费者时不会被执行）。
建议：**先留一个发布周期的弃用窗口，再由 owner 拍板**；如果确认外部没有 import，可单独一个提交删除，
并同步 `schema/__init__.py` 文档。`summarize_hook` 曾被误判为无引用；它实际是
`MEMORY_LLM_HOOK=.../summarize_hook.py` 的文档化可选 hook，已在清单里计为 documented_only。

## 5. 如果一定要接近 50%

只能做产品决策，逐面退役并同步消费者：

- `service_contract`（3,609 行）：P2-01 契约层，文档+测试引用，无运行路径；
- `core` shim（138 行）+ `memory_tool.memory_tool`（58 行）：兼容入口，文档引用；
- 运行面里的 `shadow`（约 1,900 行）、`viewer`（811 行）、`hub_lite`（602 行）等：各有 MCP/
  文档/脚本消费者，删它们要同步改消费者并接受功能消失。

**这些都不是“清理”，是产品范围变更。** 本清单只提供证据，不做这个决定。

---

## 附录：生成的清单

Repository: `/Users/echerlos/syncfolder/project/los-memory`

## Summary

| category | modules | LOC | meaning |
| --- | ---: | ---: | --- |
| runtime | 68 | 27243 | reachable from a real entry point |
| deprecated | 16 | 5610 | approval migration surface (never delete without evidence) |
| tests_only | 2 | 303 | only tests reference it — a decision, not a finding |
| documented_only | 18 | 4287 | docs name it, no runtime path — a decision |
| unreachable | 1 | 235 | no runtime/test/doc path (not proof of no consumer) |

Total: **105 modules / 37678 LOC**.

## Roots

- `memory_tool`
- `memory_tool.__main__`
- `memory_tool.cli`
- `memory_tool.client`
- `memory_tool.daemon`
- `memory_tool.database`
- `memory_tool.hub_lite`
- `memory_tool.ingest`
- `memory_tool.ledger`
- `memory_tool.operations`
- `memory_tool.semantic`
- `memory_tool.semantic.encoder`
- `memory_tool.shadow`
- `memory_tool.shadow_mcp`
- `memory_tool.shadow_registry`
- `memory_tool.utils`
- `memory_tool.viewer`

## deprecated (16)

| module | LOC | tests | docs |
| --- | ---: | ---: | ---: |
| `memory_tool.migrate_out.approval.adapter` | 588 | 2 | 2 |
| `memory_tool.approval_api` | 581 | 1 | 1 |
| `memory_tool.approval_store` | 564 | 2 | 2 |
| `memory_tool.migrate_out.approval.dual_write` | 459 | 2 | 0 |
| `memory_tool.migrate_out.approval.vps_client` | 428 | 1 | 0 |
| `memory_tool.approval_events` | 419 | 2 | 1 |
| `memory_tool.cli_approval` | 384 | 0 | 0 |
| `memory_tool.approval_security` | 370 | 3 | 1 |
| `memory_tool.migrate_out.approval.sse_proxy.connection` | 326 | 1 | 0 |
| `memory_tool.migrate_out.approval.sse_proxy.transform` | 314 | 1 | 0 |
| `memory_tool.migrate_out.approval.sse_proxy.proxy` | 299 | 1 | 0 |
| `memory_tool.migrate_out.approval.hmac_bridge` | 260 | 2 | 0 |
| `memory_tool.migrate_out.approval.sse_proxy.buffer` | 253 | 1 | 0 |
| `memory_tool.migrate_out.approval.config` | 194 | 7 | 2 |
| `memory_tool.migrate_out.approval` | 135 | 0 | 1 |
| `memory_tool.migrate_out.approval.sse_proxy` | 36 | 0 | 0 |

## tests_only (2)

| module | LOC | tests | docs |
| --- | ---: | ---: | ---: |
| `memory_tool.service_contract` | 198 | 2 | 1 |
| `memory_tool.core` | 105 | 1 | 1 |

## documented_only (18)

| module | LOC | tests | docs |
| --- | ---: | ---: | ---: |
| `memory_tool.service_contract.adapter` | 1252 | 0 | 2 |
| `memory_tool.service_contract.models` | 702 | 0 | 2 |
| `memory_tool.service_contract.identity` | 511 | 0 | 2 |
| `memory_tool.service_contract.store` | 385 | 0 | 1 |
| `memory_tool.service_contract.versioning` | 302 | 0 | 2 |
| `memory_tool.service_contract.storage` | 288 | 0 | 2 |
| `memory_tool.service_contract.receipts` | 240 | 0 | 2 |
| `memory_tool.summarize_hook` | 209 | 0 | 1 |
| `memory_tool.service_contract.errors` | 189 | 0 | 1 |
| `memory_tool.memory_tool` | 58 | 0 | 2 |
| `memory_tool.core.operations` | 32 | 0 | 2 |
| `memory_tool.core.sessions` | 28 | 0 | 2 |
| `memory_tool.core.checkpoints` | 18 | 0 | 2 |
| `memory_tool.core.feedback` | 18 | 0 | 2 |
| `memory_tool.core.links` | 18 | 0 | 2 |
| `memory_tool.core.analytics` | 16 | 0 | 2 |
| `memory_tool.migrate_out` | 15 | 0 | 1 |
| `memory_tool.core.cli` | 6 | 0 | 2 |

## unreachable (1)

| module | LOC | tests | docs |
| --- | ---: | ---: | ---: |
| `memory_tool.schema.validator` | 235 | 0 | 0 |

## Runtime (top 20 by LOC)

| module | LOC |
| --- | ---: |
| `memory_tool.cli` | 1922 |
| `memory_tool.ledger.store` | 1919 |
| `memory_tool.database` | 1615 |
| `memory_tool.shadow` | 1582 |
| `memory_tool.client` | 1260 |
| `memory_tool.ledger.cli` | 1182 |
| `memory_tool.operations` | 1105 |
| `memory_tool.viewer` | 811 |
| `memory_tool.knowledge_base` | 750 |
| `memory_tool.output` | 659 |
| `memory_tool.attribution_engine` | 651 |
| `memory_tool.doctor` | 641 |
| `memory_tool.hub_lite` | 602 |
| `memory_tool.daemon` | 582 |
| `memory_tool.recovery_executor` | 507 |
| `memory_tool.share` | 463 |
| `memory_tool.errors` | 459 |
| `memory_tool.ledger.handoff` | 457 |
| `memory_tool.recovery_actions` | 457 |
| `memory_tool.ledger.bundle` | 456 |
