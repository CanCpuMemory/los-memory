# 替换就绪度总表（2026-11-29 收口）

> 这一页把 B0–B7 每一格的**证据、颜色、缺口和要谁拍板**汇在一起，作为当前阶段的收口。
> 结论先行：**不能宣布 Nowledge 替换完成**；DSH `web` profile 的写/读/回退已经本地化，
> 但 B2（语义）红、B6/B7 未启动。所有数字都有可复跑的落点，见 §6 证据索引。

## 0. 一句话结论

**DSH `web` 的记忆已经不再依赖 Nowledge（写入口、注入面、回退面都在本地账本）；
Nowledge 仍然是其他客户端的正式主库，B2 的语义召回在现网 11k 上不达标，B6/B7 没有启动条件。**

## 1. 颜色总表

| 批 | 内容 | 状态 | 一句话证据 |
| --- | --- | --- | --- |
| B0 | 尺子（40 例冻结集 + 双后端基线） | ✅ | 基线文件与 `shadow_eval.py` 都在；2026-10 影子 0.771 / Nowledge 0.200 |
| B1 | 记录契约（kind/project/claim/source） | 🟡 | 镜像 11,116 active；project 覆盖 **9.81%**（ceiling 53.05%）；claim 2,326 record / 8,790 undeclared；冲突 0 |
| B2 | 语义召回 | ❌ | 21 例改写探针 recall@5 **0.190**、MRR 0.095；e5-base 更差 0.048；门槛 0.70/0.85 未过 |
| B3 | 写入运行时（隔离库） | 🟡 | DSH 五轨写入口 live（7,178 units）；N1–N11、outbox/receipt、跨设备未做 |
| B4 | 总结 / 工作上下文 | 🟡 | `mem bundle`（21 例）+ `mem handoff`（21 例）已落地；LLM 总结、定时 WM、20 组续接验收未做 |
| B5 | 语义清理 | 🟡 | merge/split/erase（20 例）+ plan/apply/revert（12 例）；merge 聚类、erase 跨投影、hygiene 抽样未接 |
| B6 | 读路径切换 | ❌ | 未启动；compare 台账只有 **2** 条样本，离每形态 ≥30 很远 |
| B7 | 写入口切换（Nowledge） | ❌ | 未启动；无 cutover epoch、无回灌/14 天只读窗口；其他客户端仍写 Nowledge |

图例：✅ 可声称完成；🟡 有可复核的一半，缺口明确；❌ 不满足启动条件。

## 2. 运行面现状（2026-11-29 21:30 前后实测）

| 面 | 数字 | 判读 |
| --- | --- | --- |
| 本地账本 | `units 7,178 / active 7,134 / archived 16 / deprecated 28`，139 MB | DSH web 的写/读/注入都在这里 |
| cutover 判据 | `dual_write_observe` **rc=0**；`corpus_contained` 余量 memory+6/project+1/daily+1；`rollback_exportable 7178/7178` | 切换后健康，回退面可生成 |
| 回退面 | `~/.dsh/backups/rollback-corpus-20261129T190713/`（7,178；213 文件；6.3 MB） | 冷回退可用（先停导入器、合并覆盖） |
| 影子镜像 | 11,310 records / 11,116 active；0 sync errors；index ready | 本体健康 |
| 影子成本 | 24 h **232 轮 / 5.75 GB**；文件 **747 MB**（freelist **315 MB**、FTS **214 MB**） | 比 10 月的 1.75 GB/天、70 MB 都退化；VACUUM 仍按需 |
| 影子新鲜度 | oldest verify ≈20 h；备份 RPO **23.9 h** | 轮转与 RPO 都贴着门槛 |
| Nowledge 主库 | reviews **0**；backlog **3,833**；增长 189.77/天 vs 审核上限 192/天 | 待审清零，但维护仍在临界点（catch-up lane active） |
| 插件树 | 252 项，**failed=0**；host-tools/memory-tools/inject active；无 evolve 行 | P5 卸载后运行时干净 |
| 作业 | import / dw-observe / lifecycle / shadow-alert/backup 绿；inject-observe 修复后 rc=0 | 卸载带来的 config 假红已修 |
| 测试 | los-memory **1,102 passed / 2 skipped**；dsh-memory-inject **106 passed** | — |

## 3. 现在能声称什么 / 不能声称什么

**能声称**：

- DSH `web` 的记忆**写入**已从 `dsh-memory-evolve` 切到本地账本（cutover `2026-11-18T12:18:38Z`，
  已记录 marker 与证据）；
- 注入面读的是同一个账本（`dsh-memory-inject` mode=inject），`~/.dsh/memories` 冻结为回退语料；
- `dsh-memory-evolve` 的依赖/配置/两个旧 launchd 作业已卸载，插件树 0 failed；
- 账本有可复核的回退面、合并/拆分/擦除、计划→执行→回退闭环、bundle/handoff 读面；
- 切换后的判据已按相位重定（`corpus_contained`/`rollback_exportable`），不再用失效的旧门。

**不能声称**：

- “Nowledge 可以退役”——B2 红、B6/B7 未启动，其他客户端仍以 Nowledge 为主库；
- “语义召回可替代 Nowledge”——21 例改写 0.190，MRR/best@20 未达 0.70/0.85；
- “读切换有每形态证据”——compare 台账只有 2 条；
- “B4 总结完成”——只有 bundle/handoff，没有 LLM 总结与续接验收；
- “B5 清理完成”——只有可逆 archive 计划；merge 聚类与跨投影对账未做。

## 4. 缺口与要谁拍板

| # | 缺口 | 需要谁 | 具体选择 |
| --- | --- | --- | --- |
| 1 | B2 语义召回在 11k 上不达标（0.190；e5-base 更差） | **用户** | 继续投入重排/查询扩展/文本构造（要新模型与对照），还是接受“语义仍由 Nowledge 承担” |
| 2 | B4 的 LLM 总结生成器 | **用户** | 用哪个模型/依赖、允许多大内存；否则只保留 bundle/handoff |
| 3 | B6 的真实查询采集 | 工程 + 用户 | “真实查询”从哪里采（MCP/CLI 埋点？），compare 工具如何被真正使用 |
| 4 | B5 merge 候选聚类 | 工程 | 近重复只复核是否够；merge 需要所有者 + 人工确认 |
| 5 | desktop profile 无记忆面 | **用户** | 接同一套 inject/tools，还是明确“桌面不提供记忆” |
| 6 | Nowledge 的 DSH 增量停更 | 工程 + 用户 | `mem-sync-evolve` 已停；要么改指账本（B3/B6），要么明确接受 DSH 语料不再进 Nowledge |
| 7 | 影子成本/新鲜度退化 | 工程 | 747 MB / 315 MB freelist / 5.75 GB 日 / verify 20 h：VACUUM、节奏或采样策略 |
| 8 | Nowledge 主库维护临界 | **用户** | backlog 3,833、增长≈审核上限；catch-up lane 在跑，是否需要人工参与/提额 |

## 5. 建议的下一阶段（如果继续投入）

1. **先做 B2 的“重排/查询扩展”对照**（不是再换大模型）：用同一 21 例探针判，先证明 +Δ，再谈接线；
2. **B6 采集面**：把“真实查询”定义为可埋点事件（MCP/CLI），先积累每形态 ≥30 再判；
3. **B5 只补 erase 跨投影对账**（bundle/导出），merge 聚类留人工；
4. **B4 的 LLM 总结**只有在 B2 的模型/预算决定之后再做，避免第二次“选了模型但没过门”；
5. 桌面 profile 与 Nowledge 非 DSH 客户端的处置，先要一条明确的产品边界。

## 6. 证据索引

| 主题 | 落点 |
| --- | --- |
| cutover 事实与相位重定 | `docs/design/evolve-replacement-plan.md` §7.13 |
| P5 卸载与验证边界 | 同文件 §7.14；备份 `~/.dsh/backups/p5-uninstall-20261129T193742/` |
| 账本运行时/CLI | `docs/design/m1-writable-ledger.md` §1–§12 |
| B2 选型与实测 | `docs/reports/2026-10-21-b2-model-selection.md`；`docs/reports/2026-11-29-b2-step2-hybrid.md` |
| B5 清理设计 | `docs/design/memory-hygiene-and-consolidation.md` |
| B0 尺子 | `docs/reports/2026-10-21-b0-ruler-and-baseline.md`；`~/.local/share/los-memory-shadow/eval/` |
| 测试 | `tests/unit/test_ledger_*.py`（lifecycle 20 / bundle 21 / handoff 21 / cleanup 12 / export 9 等） |
| 插件观测 | `dsplugins/dsh-memory-inject`（106 tests，commit `87c3b90`） |

## 7. 2026-12-06 复核

一周后的实测，只记变化与偏差；未提到的行仍按上文。

| 面 | 11-29 | 12-06 实测 | 判读 |
| --- | --- | --- | --- |
| 本地账本 | 7,178 units / 139 MB | **7,348 units / 141.7 MB**（active 7,300；daily 3,062 / project 3,052 / key 817 / memory 363 / user 6） | 仍每日写入（最后 04:19Z） |
| 测试 | 1,102 passed | **1,337 passed / 2 skipped / 1 xfailed**（`.venv`，81.5 s） | 12-05 的属性测试矩阵已并入 |
| Nowledge 主库 | backlog 3,833，增长 189.77/天 | **backlog 3,422**（cleanup 161 / relation 3,261），增长 **112.63/天**，审核上限 135/天 | 压力从“超限”降为“临界内”，仍 high |
| 主库探活 | 未记 | **曾连续 5 天假红**（12-01 19:40 → 12-06 12:42，37 条 `primary_unreachable`）：本机 `nmem` CLI 缺 `~/.nowledge-mem/config.json`，探活打到 `127.0.0.1:14242`；真实主库 `100.68.106.96:14242` 活着（401）。已修（配置 client + key），见 [`2026-12-06-console-primary-probe-fix.md`](./2026-12-06-console-primary-probe-fix.md) | 假红已清；`primary_reviews_pending` / `primary_review_backlog` 两条中等级别告警仍在，属真实维护压力 |
| 桌面 profile | 记忆工具已接，注入面待观察 | 注入 600→150 条（首轮 84,411→31,620 字符）后无新结论 | 按 **#5 缺口已关闭**处理，但仍缺 14 天观测 |
| B6 采集面 | 未启动（compare 2 条） | `query-tap.jsonl` 只有 **2 条、全 `source=cli`、形态 `short_cjk`**；`b6_query_forms.py` 报 **0 条 client**（门槛 30/形态，缺 90） | **不是“再等等”**：DSH 的记忆工具只在带 `filter` 时走 `mem search`（`dsplugins/dsh-memory-tools/lib/memory-tool.js:375`），无 filter 走 list ⇒ 不产生事件；今天起 MCP 的 `memory_search` 也写 tap（`source=mcp`）；os-seams 走 `LOS_MEMORY_SOURCE=os-seams`。下一步要定“真实查询”是否只算 search |

**本轮不改颜色**：B2 仍红（0.190）、B6/B7 仍未启动、`safe-delete set = 0`；这三条是 12-05 那批
（MCP/daemon/懒注册/属性测试/删除清单）没有触及的面 —— 它们改的是**读延迟与可验证性**，不是召回质量。

