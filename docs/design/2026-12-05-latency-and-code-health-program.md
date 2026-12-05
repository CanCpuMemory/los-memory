# 延迟与代码健康计划（2026-12-05）

> 目标不是"看起来更快"，而是**每一步都有可复跑的数字和一个会失败的判据**。
> 结论先行：100x 只对 trivial 读成立，且需要去掉"每次起进程"；snapshot/search 有物理地板。
> 删除 50% 在"不破坏任何东西"的前提下不成立；能安全删的是已声明弃用的 approval（15.2%）。

## 1. 基线（本机，7,289 units / 140 MB，2026-12-05 15:40）

| 阶段 | p50 | 说明 |
| --- | ---: | --- |
| 解释器 + site | 26 ms | 每条命令都付 |
| `import memory_tool.cli` | 22 ms（累计 48） | |
| 构建 parser（`--help`） | 55 ms（累计 103） | 其中 ~49 ms 是扩展/approval 的 eager import |
| `mem list --limit 1` 全程 | 123 ms | 真正干活约 20 ms |
| 库内：开库 / count / 单条读 | 0.27 / 0.74 / 0.04 ms | |
| 库内：search（索引命中） | 7–12 ms | |
| 库内：snapshot 构建 | 35 ms | 16k 字符渲染 |

推论：

- trivial 读的 100x（≤1.2 ms）**必须**由常驻进程直接服务；Python CLI 冷启动的地板是 ~48 ms。
- search 地板 7–12 ms ⇒ 最多 10–17x；snapshot 地板 35 ms ⇒ 最多 3–4x。**不对这两条承诺 100x。**

## 2. Stage A：按 argv 只注册需要的扩展（目标 1.6–1.8x）

现状：`_build_parser()` 无条件 import 四个扩展的 CLI 模块（`cli_knowledge` 等，连带
`knowledge_base` / recovery / attribution），约 49 ms；而绝大多数命令（`mem *`、`memory *`）
并不需要它们。

设计：

- `_build_parser(extensions: set[str] | None = None)`；`None` = 全量（保持 `--help` 原样）。
- `parse_args` 先做 legacy 重写，再用**一个**共享扫描器 `_locate_command(argv)` 找命令：
  - 扫描器只认全局 flag/value（与 legacy 重写同一份数据），遇到未知选项或顶层
    `-h/--help` ⇒ 返回 None ⇒ 全量（错误/帮助必须列全）。
  - 命令在 `-h/--help` **之前** ⇒ 全量；帮助在命令**之后** ⇒ 只注册该命令的组
    （那是子命令自己的帮助，不依赖其他组）。
  - 首 token 是顶层扩展组（`incident/recovery/knowledge/approval`）⇒ 只注册该组；
    `attribution` 不是顶层命令（它是 `incident` 的子命令），刻意不算组。
  - 已知核心命令 ⇒ 不注册扩展组；未知 token ⇒ 全量（choices 与全量解析器一致）。
  - `MEMORY_DISABLE_EXTENSIONS` 命中 ⇒ 全量（否则错误信息会少列其他已启用命令）。
- `register_extensions(..., names=...)` 增加可选过滤，默认全量；approval 同样按需。
- 执行路径不变：`get_extension_handler(name)` 仍按需 import。

可观测：

- `LOS_MEMORY_TIMING=1` 时把 `{"phase":"build_parser","ms":…,"extensions":[…]}` 打到 stderr
  （只加一行，不改变 stdout/退出码）；默认关闭，零行为影响。
- 新增 `scripts/bench_cli.py`：对命令矩阵跑 N 次，输出 p50/p95、相对基线的比值，
  可按 `--max-ms` 设阈值并以非零退出（CI/人工都能用）。

可验证（必须全过）：

1. 命令矩阵 parity：`--help`、`mem list`、`mem search`、`mem snapshot`、`memory list`、
   `knowledge --help`、未知命令；stdout/退出码与改动前一致（`--help` 逐字节或结构化快照）。
2. import 断言（子进程）：`_build_parser(extensions=set())` 后 `sys.modules` 不得出现
   `memory_tool.cli_knowledge` 等；`extensions={"knowledge"}` 后必须出现。
3. `MEMORY_DISABLE_EXTENSIONS=knowledge` 时，`knowledge` 仍按"未知命令"处理（与现状一致）。
4. 全量 `tests/unit` 与 `tests/cli` 绿。

风险：help 文案漂移、legacy 重写与扩展名冲突、未知命令的错误信息变化。三者都由上面的
parity 用例覆盖。回滚：`_build_parser()` 缺省行为即全量，删除 argv 判定即可。

## 3. Stage B：常驻 daemon（只对 trivial 读承诺 60–100x）

**立项前提（必须写进文档，否则是假 100x）**：Python CLI 每条命令仍要付 ~48 ms 启动；
100x 只在**直接连 socket 的调用方**成立（Node/DSH 插件、`nc` 客户端、未来的原生客户端）。
若调用方仍是 `python -m memory_tool`，Stage B 只能把 123 ms 降到 ~55–70 ms（约 2x）。

架构（最小可用）：

- `los-memory daemon`：Unix socket `<state>/memd.sock`（目录 0700、socket 0600），
  单线程事件循环，启动时构建一次 parser；读请求复用只读连接，写请求每请求新连接
  （避免跨命令事务状态泄漏）。
- 协议：一行一个 JSON 请求 `{"v":1,"argv":[…],"cwd":…}`，一行响应
  `{"v":1,"rc":…,"stdout":…,"stderr":…}`；单请求 1 MiB 上限、5 s 超时。
- 客户端：`LOS_MEMORY_DAEMON=auto|off`（默认 off，先影子）；连不上/版本不符/超时即回退
  进程内执行，并把 `fallback_reason` 记到 stderr 一行。
- 安全：仅 Unix socket；`SO_PEERCRED` 校验 uid；无 TCP；拒绝 `..`/环境注入；不转发 env。

可观测（`mem daemon status --json`）：

- `pid`、`started_at`、`version`、`requests_total`、`p50_ms`、`p95_ms`、`fallbacks`、
  `last_fallback_reason`、`db_path`、`idle_s`；结构化日志一行一请求（argv 摘要，不记内容）。

可验证：

1. parity：同一 argv 经 daemon 与进程内执行，stdout/rc 一致（覆盖读、写、错误、非 UTF-8）。
2. 故障：`kill -9` 后进行中请求返回可判别错误、下一个请求自动重启/回退；陈旧 socket 清理；
   版本不匹配拒绝并回退；并发 8 客户端无交叉污染。
3. 权限：socket 0600、目录 0700、其他 uid 连接被拒。
4. 性能判据：`bench_cli.py --daemon` 对 `mem list` p50 ≤ 5 ms（直接 socket 客户端），
   且不劣于进程内；search/snapshot 只要求 parity，不承诺 100x。

回滚：`LOS_MEMORY_DAEMON=off` + 删 socket；CLI 永远保留进程内路径。

## 4. Stage C：删除（可验证的消费者清单）

现状：`memory_tool` 36,950 行；把 `cli/client/viewer/ingest/shadow_mcp/scripts` 都当入口，
静态不可达 36.6%（13,534 行）；其中 approval 5,610 行（15.2%）已声明弃用/迁移中。

规则：

- 每个候选先建**消费者清单**：pyproject scripts、README 命令、MCP/launchd 配置、`scripts/`
  import、tests、docs 引用；任一存在即不删，除非同步改消费者。
- 先删 approval（迁移完成的判据：`dual_write_observe` 相位、旧作业无引用、回退面存在），
  单独提交；再删静态不可达且无消费者的 helper（vulture + 覆盖率双证）。
- 50% 只能通过产品决策（删 shadow/service_contract/viewer 等有契约的面），不在本计划内。

验证：删除前后 `tests/unit`、`tests/cli` 全绿；`mem --help` 快照差异只允许是预期项；
重新生成 import 图，不出现新的悬挂引用。

## 5. Stage D：属性测试与不变量

- 29 个 `fix` 提交按类分：搜索/召回、shadow/存储、ledger 生命周期/预算、console/注入、CI/卫生。
  环境类不适合属性测试；其余逐一映射为 Hypothesis 性质。
- 已完成：唯一子串召回、任意输入不抛未登记异常；抓到 3 个反例（已修 2，NUL 严格 xfail）。
- 下一批：slot 唯一、revision 连续、archive/restore 恒等、import 幂等、bundle 预算、
  cleanup apply/revert 恒等。
- 不变量：现场 SQL 体检（13 项）+ 对小状态机（slot/revision）做有界穷举。
  `add_blocked` 是无 unit 的合法事件——不变量要写成"除它之外"。

## 6. 给 Codex 的三个问题

1. Stage A 的 argv 选择性注册：`--help`、未知命令、`MEMORY_DISABLE_EXTENSIONS` 的边界是否
   覆盖全？有没有比"按首 token 过滤"更简单且不漂移的做法？
2. Stage B：单线程 + 读连接复用/写每请求新连接，是否会在 SQLite WAL 下产生
   `database is locked` 或读到旧快照？`SO_PEERCRED` 与陈旧 socket 的最小正确做法？
3. Stage C：approval 迁移完成的可机械判定条件是什么？在没有消费者清单时，删除的
   最小安全集应该怎么定义？


## 7. 执行状态（2026-12-05 16:05）与 Codex 评审处置

### 7.1 Stage A 已落地（可复跑）

- 代码：`_locate_command` 单一扫描器；`_build_parser(extensions)`；`extensions.register_extensions(names=...)`。
- 观测：`LOS_MEMORY_TIMING=1` 输出 `{"phase":"build_parser","ms":…,"extensions":[…]}`；
  `scripts/bench_cli.py --runs N [--max-p50 NAME=MS]` 输出 p50/p95 并可失败。
- 实测（本机，波动区间）：
  | 命令 | 改前 p50 | 改后 p50 |
  | --- | ---: | ---: |
  | `mem list` | 123 ms | 83–100 ms |
  | `mem search` | 117 ms | 85–95 ms |
  | `mem snapshot` | 128 ms | 99–107 ms |
  | `mem --help` | 103 ms | 74 ms |
  | 顶层 `--help` | 103 ms | 106 ms（仍需全量，属预期） |
  - parser 构建：核心命令 20–32 ms（改前 47–55 ms）；`knowledge --help` 24 ms。
- 判据（已进 `tests/unit/test_cli_lazy_extensions.py`，12 例）：核心/legacy 命令不注册扩展；
  帮助位置；顶层帮助列全；未知/禁用扩展回退全量；子进程 `sys.modules` 证明未导入
  `cli_knowledge`/`knowledge_base`/`recovery_executor`；**选择性 parser 与全量 parser 的
  `mem --help` / `knowledge --help` 输出逐字节相同**（Codex 建议的对照）。

### 7.2 Codex 评审的三条修正（已采纳）

1. **A：** 不要维护两套 argv 扫描器；用全量 parser 作对照比较 stdout/stderr/退出码；
   未知或含糊输入默认全量。→ 已合成 `_locate_command`，并加逐字节对照用例。
2. **B：** 单线程只串行 daemon 内请求，挡不住其他进程写库；读事务/游标会保留旧快照并妨碍
   checkpoint；`schema.py` 的 busy timeout 30 s 超过方案的 5 s；`SO_PEERCRED` 是 Linux 接口。
   **写请求超时后不能自动重放**（提交可能已成功，应返回“结果未知”）。
   最小落地顺序：先只支持经验证的**读命令**；每请求结束关闭游标/事务，出错丢弃连接；
   锁等待服从请求期限；macOS 用 `getpeereid`/`LOCAL_PEERCRED`；启动时单实例锁 +
   校验 socket 类型/属主/活跃性，只在锁内删陈旧 socket；用两个独立进程验证外部写入可见性、
   持锁超时与 WAL checkpoint。
3. **C：** `dual_write_observe` 记录的是记忆写路径 cutover，**不能**证明 approval 迁移完成；
   approval 自身有 local-only / dual-write / remote-only 配置，仓库仍有公开用法与迁移测试。
   **没有消费者清单时，安全删除集为空**；静态不可达和覆盖率只能提供候选。
   最小验收：每个部署记录远端接管证据、数据与未完成请求对账、调用方迁移、回退恢复演练、
   迁移回归结果，并规定观察窗口与阈值；缺任一不通过。

### 7.3 当前结论

- Stage A 完成；Stage B 的**只读原型**完成（默认关闭，未接入 CLI）；Stage C 的消费者清单已完成（§7.6），**仍不删任何代码**：安全删除集为 0，approval 缺迁移证据。
- 下一步（需拍板）：先做 Stage B 的**只读命令**原型 + parity/故障用例；approval 删除
  等消费者清单与迁移证据齐备后再动。


### 7.4 Stage B 只读原型已落地（2026-12-05，默认关闭）

- 代码：`memory_tool/daemon.py`；`python -m memory_tool.daemon serve --db PATH --state-dir DIR`
  （`status` 子命令读指标）。协议一行 JSON：`{"v":1,"op":"exec","argv":[…]}` → `{rc,stdout,stderr,ms}`。
- 范围（刻意窄）：只服务 `mem {list,expand,search,status,conflicts}`；写命令 rc=2；
  `--db/--profile` 覆盖一律拒绝；daemon 绑定一个库；每请求走 CLI 自己的连接（外部写入下一次
  请求可见）；请求期间 `SIGALRM` 超时返回 rc=2 且**不重放**；daemon 内 `LOS_MEMORY_QUERY_TAP=off`
  （tap 是 CLI 埋点，不属于只读面）。
- 安全/生命周期：Unix socket 0600 + 状态目录 0700；peer uid 必须等于自己
  （macOS `getpeereid` 经 libc/ctypes，Python 未暴露；Linux `SO_PEERCRED`；都不支持则拒绝启动）；
  `flock` 单实例；陈旧 socket 仅在锁内且确认是 socket/属主是自己时删除；空闲退出并删 socket。
- 实测（`scripts/bench_daemon.py --runs 20`，7.3k units 的本机库）：
  | 口径 | p50 | p95 |
  | --- | ---: | ---: |
  | daemon 服务端（响应里的 `ms`） | **1.4–1.7 ms** | 2.4 ms |
  | daemon 端到端（Python 客户端） | 1.6–1.9 ms | 2.6 ms |
  | 冷启动 CLI（同命令） | 72–74 ms | 78–83 ms |
  → **服务端/端到端约 45–50x**；不是 100x（冷启动已因 Stage A 降到 74 ms，且服务端已有 ~1.6 ms 地板）。
  结论：100x 需要调用方不经 Python 启动（Node/原生 socket 客户端），且只对 trivial 读成立。
- 判据（`tests/unit/test_daemon_readonly.py`，**18 例**）：与直连 CLI 的 stdout/rc **逐字节**一致
  （list/search/status）；外部写入下一次请求可见；写命令与 `--db/--profile` 被拒；socket/目录权限；
  陈旧 socket 回收；第二实例被拒；空闲退出并删 socket；peer uid = 当前用户；无 peer 凭据时拒绝启动；
  deadline 真的打断慢活。
- **未做**：CLI 的 `LOS_MEMORY_DAEMON=auto` 自动接入、写请求（需要“超时=结果未知”的幂等语义）、
  多客户端并发（当前单线程串行）、非本用户连接的端到端测试（需要 sudo/另一个 uid）、socket 路径
  过长时的自动降级（当前明确报 `socket_path_too_long`）。


### 7.5 Stage B.1：`LOS_MEMORY_DAEMON=auto`（2026-12-05，默认 off）

- 开关：`LOS_MEMORY_DAEMON=off|auto`（默认 off）、`LOS_MEMORY_DAEMON_SOCKET`（默认状态目录）、
  `LOS_MEMORY_DAEMON_DEBUG=1`（把 `{"daemon":"fallback","reason":…}` 打到 stderr）。
- `cli.main` 在 auto 时先调 `daemon.maybe_forward`：只有 daemon 白名单内的只读命令会转发；
  写命令、`--db/--profile` 覆盖一律本地执行；socket 不存在/连不上/超时/响应异常都回退进程内；
  **已收到响应就不再重跑**（只读命令重跑安全，但没必要）。
- daemon 内部 `_run_cli` 强制 `LOS_MEMORY_DAEMON=off`：即使 auto 漏进 daemon 环境，也不会自递归。
- 对 Python CLI **不是加速**：它仍付 ~48 ms 启动 + 1–2 ms IPC；auto 的价值是让真实调用者走同一条
  daemon 路径、验证 parity，并为未来的非 Python 客户端铺路。
- 判据（`tests/unit/test_daemon_auto.py`，**8 例**）：转发后 daemon `requests` +1 且 stdout 与
  本地 CLI 逐字节一致；写与 `--db` 覆盖不转发；socket 缺失回退 `socket_absent`；默认 off；
  `maybe_forward` 对写命令在碰 socket 前就拒绝；daemon 内部执行不自转发。
- ⚠️ **事故与修复**：测试里一次 `mem add` 忘了 `--db`，写进了生产 profile 库
  （`unit_38412d240a35`）。已用 `mem erase` 物理删除（receipt `erase_abe5d74eee61`），
  并在测试 helper 加了机械守卫：写动作且无 `--db` 直接 `AssertionError`，不允许再静默写生产库。


### 7.6 Stage C 证据：删除消费者清单（2026-12-05）

- 工具 `scripts/deletion_manifest.py`（`--self-test 7/7`，CI quality 里跑自检）；报告
  [`docs/reports/2026-12-05-deletion-consumer-manifest.md`](../reports/2026-12-05-deletion-consumer-manifest.md)。
- 口径：runtime 根 = console script + 文档里的 `python -m` + `scripts/` import + MCP `shadow_mcp`；
  解析相对导入（含 `__init__.py`）与扩展注册表的字符串动态导入。两类盲区都在第一版清单里暴露并修掉。
- 结果：105 模块 / 37,678 行；runtime **68 / 27,243（72.30%）**、deprecated **16 / 5,610（14.89%）**、
  documented_only 18 / 4,287、tests_only 2 / 303、unreachable 1 / 235。
  **整模块删除上限 = 27.70%（10,435 行）**；要到 50%（18,839 行）还得再删 8,404 行运行面代码。
- **安全删除集 = 0**：唯一零消费者模块是 `memory_tool.schema.validator`（235 行，未导出、无测试/文档/
  importer），但外部 import 无法由静态分析证明，留给 owner 拍板；`summarize_hook` 是
  `MEMORY_LLM_HOOK` 文档化 hook，不删；approval 仍缺迁移证据（Codex 清单），不删。


### 7.7 Stage D：属性测试矩阵（2026-12-05）

新文件 `tests/unit/test_ledger_invariants.py`（Hypothesis，7 条性质，每条 20 例；全量套件里跑）：

| 性质 | 防的历史缺陷 |
| --- | --- |
| 随机 add/replace/archive/restore 后：同 slot 至多一条 active；revision 连续 1..n；digest=sha256(content) | slot 冲突、revision 漂移 |
| archive → restore 恒等（content/revision/digest/state） | 归档/恢复丢内容 |
| bundle 的 `used_tokens ≤ min(max_tokens, HARD_MAX)`、`rendered ≤ used`、`entries + omitted = considered` | 预算按 body 计费 / 静默丢条 |
| 同一语料导入两次：第二次 `created=0 / updated=0`，unit 数不变 | 导入重复（历史 4→8） |
| merge → split：每个成员 content/revision/digest 逐字节还原，合并体 archived | 半还原 / 成员漂移 |
| cleanup plan → apply → revert：被归档的条目全部恢复，plan_id 内容寻址 | apply 半成功 / revert 假成功 |
| snapshot 在 `max_entries=k` 时保留**最新 k 条**（与 `list_units` 的自然顺序尾段逐 id 相等） | 2026-12-01 裁切方向错误（丢最新 470 条） |

结果：**7 条全过，0 反例**（search 的召回/异常性质在 `test_ledger_properties.py`，NUL 仍是严格 xfail）。
边界要说清：这是**随机化反例搜索**，不是证明；每条 20 例、库规模 1–12 条，覆盖的是状态机与预算，
不覆盖并发（事务内单线程）和真实 11k 语料。下一批可加：handoff 证据链、concurrency（双连接 CAS）、
11k 规模下的快照预算。


### 7.8 Tranche 1：双连接 CAS + 11k 规模（2026-12-05）

**CAS 反例（修复前，两个独立连接）**：

1. 两个并发 `supersede` 同一旧 unit → **两个 active 后继**（同一 slot），旧 unit 的
   `superseded_by` 只指向其中一个；slot 唯一性被破坏。
2. 两个并发 `replace` 同一 unit → 一个正常写 revision N+1，另一个抛裸
   `sqlite3.IntegrityError`（唯一 revision 索引兜住了数据，但错误契约破了）。

修法：`add` / `replace` / `supersede` 在**第一次读之前** `self._begin_write()`（`BEGIN IMMEDIATE`）。
失败方现在会等锁、重读，然后得到正常结果或 `LedgerRefusedError("unit_not_active")`；
`merge/split/erase` 早已这么做，`add/replace/supersede` 是漏掉的三个。

判据 `tests/unit/test_ledger_concurrency.py` **3 例**：
- 并发同 slot `add` → 仍只有 1 条 active；
- 并发 `replace` → 两个都成功，revision 1/2/3 连续，无裸 `IntegrityError`；
- 并发 `supersede` → 1 个成功 + 1 个 typed refusal，恰有 1 个 active 后继。

**11k 规模**（`tests/unit/test_ledger_scale.py`，直接 bulk-insert 11,000 条，绕过写路径）：

| 口径 | p50 | 预算判据 |
| --- | ---: | --- |
| snapshot `max_entries=150` | 123.7 ms | 保留最新 150、`count-truncated==150` |
| snapshot `max_entries=600` | 119.6 ms | 同上 |
| bundle 600 tokens | 70.5 ms | `used≤600`、`rendered≤used`、`entries+omitted=considered` |

**注意·性能债**：7.3k 时 snapshot 150 是 42.7 ms，11k 时 123.7 ms——预算正确，但读取是线性的。
这是注入热路径的已知成本；按本计划**不在这一轮优化**，留给“决定采用 bundle/11k 语料”时再做
（可行方向：`COUNT/SUM(length)` 聚合 + 只取最新 K 条，而不是全量读入再裁）。

全量套件 **1,230 passed / 2 skipped / 1 xfailed**。做完这一轮，**停止优化/重构，转产品**：
优先 web `maxEntries` 600→150 + 注入质量（无模型阻塞）；B2/B4/Nowledge/approval 删除需拍板。
