# B3 写入运行时第一增量：幂等、receipt/outbox、撤回与 N1–N11（2026-12-09）

状态：**已实现（隔离库）**。分支 `feat/b3-write-runtime`，基线 `main fba4d85`。
范围仅限 `service.sqlite3` 的写运行时；**不写 Nowledge、不做 B7 cutover、不开跨设备生产**。

## 0. 这一轮补的是哪几个缺口

B3 的验收面里，真正挡住“真实客户端写入 → 可检索”的是四件事：写入没有幂等键、
回执不区分“已持久化 / 已可检索 / 已进语义索引”、缺席了“撤回”（只有 archive/erase）、
以及 N1–N11 只在内存契约适配器上跑过、没有在 SQLite 运行时上跑过。本轮按这个顺序补齐：

1. `(principal, client_event_id)` 幂等键；同键同载荷重放返回同一 receipt，同键异载荷 `409`
   （本地 CLI 为 exit 1 + `idempotency_conflict`），不覆盖、不新增。
2. 持久化 `write_receipts` + `write_outbox`；receipt 的
   `canonical_committed / lexical_ready / semantic_ready` 三段位独立可读。
3. `replace` / `supersede` 的 `base_revision` 乐观并发；`retract`（withdraw）与 tombstone；
   `erase` 的 tombstone 与恢复后重放清单。
4. `tests/unit/test_write_runtime_negative.py`：N1–N11 在 SQLite 运行时上的负向测试。
5. 真实客户端闭环：DSH web 实际加载的 `dsh-memory-tools` 插件 → `mem add` → `mem search` /
   MCP `memory_search`。见 §6。

## 1. Schema v2（只做加法）

`SCHEMA_VERSION` 1 → 2。`init_schema` 对旧库执行 `_migrate`：只给 `units` 加
`retracted_at TEXT`，并创建三张新表；不改写任何 unit / revision / event。

```sql
write_receipts(receipt_id PK, client_event_id, principal, operation, payload_hash,
               state, canonical_committed, lexical_ready, semantic_ready, graph_ready,
               created_at, event_id, unit_id, revision_id, detail_json)
  -- UNIQUE(principal, client_event_id) WHERE client_event_id IS NOT NULL
write_outbox(job_id PK, receipt_id, operation, idempotency_key UNIQUE, target,
             state, attempts, created_at, completed_at, detail_json)
tombstones(unit_id PK, operation, reason, created_at, receipt_id)
units.retracted_at TEXT
```

`server_seq` 取 `events.id`，不是 receipt 自己的计数器：重放、恢复、重新打开连接都不会换号。

## 2. 幂等与 409

- 键：`(principal='local', client_event_id)`。本地单用户账本没有真正的 principal；`local`
  是命名空间标签，不是认证。服务层的凭据/授权仍归契约层。
- `client_event_id` 可缺省。缺省时保留旧行为（内容 dedupe 仍有效），但没有“同键重放”语义。
- 同键 + 同 canonical payload → 返回**同一条** receipt（同 `server_seq`），结果带 `replayed: true`。
- 同键 + 不同 payload → `IdempotencyConflictError`：报 `stored_payload_hash` /
  `submitted_payload_hash` / 已存在 receipt，什么都不写。CLI 输出 `error.code =
  idempotency_conflict`，exit 1；HTTP 适配器应映射 409。
- payload hash 覆盖客户端提交的字段（track/content/project/branch/slot/day/claim_status/
  origin/actor/asserted_at/on_conflict），在服务端默认值（daily 的 day）和 slug→hash 解析之前计算，
  所以“同一次客户端请求”重试会命中，而换一个 project 别名会被判为不同载荷。
- 锁竞争：`MEMORY_SERVICE_BUSY_MS` 控制 SQLite busy budget（默认 30000 ms）。超过预算时
  CLI 返回 `error.code = ledger_busy`（exit 2，判不了但可重试），MCP 返回 `isError: true`；
  调用方必须用同一个 `client_event_id` 重试，由 receipt 判定前一次是否已提交。

## 3. Receipt 三段位与 outbox

| 位 | 何时为 true | 说明 |
| --- | --- | --- |
| `canonical_committed` | event + receipt 已提交 | `accepted` 只承诺这一位 |
| `lexical_ready` | `units_fts` / `cjk_bigrams` 已按本次操作更新 | add/replace/supersede 建索引；retract/erase 删索引 |
| `semantic_ready` | 语义索引已更新 | 本运行时恒为 false；receipt 带 `semantic_unavailable` degradation |
| `graph_ready` | 图投影已更新 | 恒为 false；本运行时没有图投影 |

`write_outbox` 只记录本运行时真的会做的投影：`project.index` / `project.unindex`，
在同一个事务里内联执行并标 `done`。**没有伪造 semantic job**：B2 未绿，造一个永远
`pending` 的 job 只会让“待办”看起来像“在跑”。`mem status` / `memory_status` 报
`receipts` 与 `outbox` 的按状态计数；`mem receipt` / `memory_receipt` 报单条 receipt 与其 jobs。

## 4. 修订、取代、撤回、擦除

- `replace --base-revision <n|rev_id>` / `supersede --base-revision ...`：不匹配时写
  `revision_conflict` 事件（含 `submitted_content`，即输家提案），写一条 `state=refused` 的
  receipt，然后抛 `RevisionConflictError`。当前 revision 不变；`expand` 仍只读赢家。
  `RevisionConflictError.keep_audit = True`：`transaction()` 在收到它时先 commit 审计，再向上抛；
  `--dry-run` 仍走 savepoint，全部回滚。
- `retract --reason`：`units.retracted_at` + `tombstones`（不含原文）+ 删除两套词法索引；
  `expand` 默认拒绝（`record_retracted`），`expand --history` 可读；`restore` / `replace` /
  `supersede` 对已撤回单元拒绝；`rebuild_index` 跳过已撤回单元。
- `erase --reason --yes`：物理删除 + 事件脱敏 + tombstone；receipt 的 `remaining` 必须为 0，
  `residual_copies` 明确列出本库够不到的副本。
- `erasures --export FILE` / `erasures --replay FILE --yes`：恢复备份后重放 tombstone，
  删除被恢复的单元并再次清索引；重复重放是幂等的。
- 顺带修了一个属性测试暴露的 slot 不变量：`restore` 一个 archived 单元时，如果同 scope/slot
  已有 active 占用者，恢复会把占用者置 `deprecated`（而不是留下两个 active）；新增
  `test_restore_hands_off_an_occupied_slot`。

## 5. N1–N11 覆盖

`tests/unit/test_write_runtime_negative.py`（14 条）在 SQLite 运行时上覆盖：

| # | 运行时测试 | 说明 |
| --- | --- | --- |
| N1 | `test_n1_*` | 100 次同键 → 1 unit / 1 event / 1 receipt，`server_seq` 相同 |
| N2 | `test_n2_*`（2 条） | 同键异载荷不覆盖；CLI 映射 exit 1 + typed error |
| N3 | `test_n3_*` | 关闭连接模拟进程中断，乱序重放 24 条，无重复、序号稳定 |
| N4 | `test_n4_*` | 两个连接基于 revision 1 修改；输家 409 式拒绝，双方提案都在 event 里 |
| N5 | `test_n5_*`（2 条） | 本地边界：project 隔离泄露 0；CLI/MCP 不接受 owner/space/visibility。完整七面授权仍由契约层测 |
| N6 | `test_n6_*` | key 轨缺 project 拒绝，不默认、不扩权 |
| N7 | `test_n7_*` | slug 只在注册表映射；路径不被截成 basename |
| N8 | `test_n8_*` | 撤回立即阻断普通读取、删派生索引、history 可读、rebuild 不复活 |
| N9 | `test_n9_*` | 备份副本 → erase → 重放 tombstone → 不复活 |
| N10 | `test_n10_*` | 本地运行时没有 cursor 面；epoch cursor 由服务层/契约层负责 |
| N11 | `test_n11_*` | 三个 client 身份真实写、检索、读 receipt，三段位一致 |

完整的多 principal / 七面授权 / `resnapshot_required` 断言仍在
`tests/unit/test_service_contract_negative.py`。两套一起跑才算 N1–N11 全绿；
单跑运行时文件不会把它读成“服务层也验过了”。

## 6. 真实客户端写入 → 检索闭环

驱动的是 DSH web profile 实际加载的 `dsh-memory-tools`（`~/.dsh/profiles/web/cordis.patch.yml`
里的 `- id: dsh-memory-tools`），不是模拟客户端。做法：

- 用插件导出的 `apply(ctx, config)` 注册 `memory` 工具；`losMemoryRepo` 指向本 worktree，
  `memCommand` 为 `python3 -m memory_tool mem`，`MEMORY_SERVICE_DB` 指向临时库。
- 调 `memory` 的 `add` 写 `DSH web client wrote B3TOKEN 2026-12-09`；插件走真实 CLI 子进程。
- 再用同一临时库查：
  - `mem search B3TOKEN` → 1 hit，`snippet` 命中；
  - MCP `memory_search` → 同一条 unit；
  - `mem receipt --last` → `accepted memory.add server_seq=1 stages=canonical:1
    lexical:1 semantic:0 graph:0 jobs=1`。

可复跑的骨架（路径按机器替换；不写默认库）：

```js
// MEMORY_SERVICE_DB=$(mktemp -d)/client.sqlite3 node --input-type=module
import { apply } from '<dsplugins>/dsh-memory-tools/lib/index.js'
const registry = {}
const ctx = { tools: { register(d) { registry[d.name] = d } }, effect(fn) { fn() } }
apply(ctx, {
  losMemoryRepo: '<los-memory-b3>',
  memCommand: 'python3 -m memory_tool mem',
  timeoutMs: 15000,
})
const exec = { agent: { session: { header: { cwd: '<los-memory-b3>' } } } }
await registry.memory.execute({
  action: 'add', target: 'memory',
  content: 'DSH web client wrote B3TOKEN 2026-12-09',
}, exec)
```

边界：没有改 web profile、没有重启宿主、没有写生产库；这是“真实客户端代码 + 真实 CLI +
隔离库”的闭环，不是一次在线 web 会话。宿主工具（`dsh-memory-tools` v1.1）已透传
`client_event_id` / `base_revision` 并回显 receipt；本仓的闭环验证仍只证明写入与检索，
幂等/冲突由 CLI/MCP 的 `--event-id` / `client_event_id` 与宿主工具测试分别验证。

## 7. 测试与迁移证据

```
# 定向验收
.venv/bin/python -m pytest -q \
  tests/unit/test_service_contract_negative.py tests/unit/test_write_runtime_negative.py
# 58 passed

# 涉及运行时/CLI/MCP/导入的回归
.venv/bin/python -m pytest -q \
  tests/unit/test_ledger_store.py tests/unit/test_ledger_lifecycle.py \
  tests/unit/test_ledger_concurrency.py tests/unit/test_ledger_mcp.py \
  tests/unit/test_ledger_cli.py tests/unit/test_ledger_import.py \
  tests/unit/test_ledger_export.py
# 95 passed

# 全量 unit（排除一个既有 flaky：test_adapter_dual_write 的
# test_thread_local_connections 在 close 之后比较 id(conn)，CPython 会复用对象 id）
.venv/bin/python -m pytest -q tests/unit \
  --deselect tests/unit/test_adapter_dual_write.py::TestDualWriteManagerThreadSafety::test_thread_local_connections
# 1219 passed, 2 skipped, 1 deselected, 1 xfailed
```

迁移在**真实库副本**上验证（`sqlite3` backup API，不碰生产文件）：
136 MiB / `schema_version=1` → 打开后 `schema_version=2`、`retracted_at` 列与三张新表就位，
`units=7406 revisions=7415 events=7493 fts_rows=7406 bigram_rows=624552` 不变，
`mem search los-memory` 仍为 `index+filter` 且有命中。

## 8. 剩余缺口与后续拆解

1. **宿主工具还没有幂等键**：`dsh-memory-tools` 的 `memory` schema 没有 `client_event_id`，
   也不把 receipt 透给 agent。下一步在该插件仓生成并传递 key（或由宿主会话 id + turn 派生），
   再把 `receipt_id` 放进允许的输出白名单（需要同步改插件测试与 evolve parity）。
2. **语义 outbox 仍是空的**：B2 未绿，`semantic_ready` 恒 false。B2 有独立门禁；绿了以后加
   `project.semantic` job 与 worker，receipt 的该位才允许变 true。
3. **服务层身份/授权/epoch cursor**：N5/N6/N7/N10 的完整断言在契约层；真正落地需要
   principal/grant/`resnapshot_required` 的传输适配器，本轮不碰。
4. **merge/split/cleanup/import 还没有 receipt**：import 是故意关闭 receipt 的（6,700 条历史
   语料不是客户端写请求）；merge/split/cleanup 属于 B5，后续补 receipt 时沿用同一
   `write_receipts` 表即可。
5. **擦除恢复还是手动**：`erasures --replay` 已可用，但没有接到备份恢复脚本的自动步骤；
   跨设备/离线备份仍按 P1/P2-03 的门。
6. **部署与 cutover 未做**：没有部署到 M3、没有迁移生产库、没有改 P0 `shadow.py`、
   没有写 Nowledge；B7 仍需要独立的 cutover epoch。
7. **`keep_audit` 的边界**：冲突审计的 commit 发生在调用方的 `transaction()` 里；
   一个事务里如果先有别的写、再撞 revision 冲突，那些写也会一起提交。写方法目前都是单操作，
   但批量调用方需要知道这一点；后续可把审计改到独立连接/独立事务。

## 9. 变更文件

- `memory_tool/ledger/schema.py`：v2 DDL、迁移、冲突异常类型。
- `memory_tool/ledger/receipts.py`：receipt/outbox 存储与 wire 形状。
- `memory_tool/ledger/store.py`：幂等、`base_revision`、retract、tombstone、恢复重放、
  retracted 读过滤、status 扩展。
- `memory_tool/ledger/cli.py`：`--event-id`、`--base-revision`、`retract`、`receipt`、
  `erasures`、`expand --history`、`list --state retracted`。
- `memory_tool/ledger/import_evolve.py`：导入期间关闭 receipt。
- `memory_tool/ledger_mcp.py`：`memory_retract`、`memory_receipt`、`client_event_id`、
  `base_revision`、`history`、status 扩展。
- `tests/unit/test_write_runtime_negative.py`：N1–N11 运行时负向测试。
- `tests/unit/test_ledger_mcp.py`：新工具与 receipt/retract 闭环。
- `tests/unit/test_ledger_store.py`：restore 的 slot 交接回归。
- `tests/unit/test_ledger_cli.py`：receipt/retract CLI 面。

## 10. 回退

隔离库整体删除即可；生产 `service.sqlite3` 未迁移、未部署。schema v2 只加列/加表，
旧代码读新库会因 `schema_version=2 > 1` 拒绝（`service_ledger_schema_newer`），
所以回退需要同时回代码与库，或保留 v2 库并用本分支读。
