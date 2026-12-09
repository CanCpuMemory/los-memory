# M1 写入运行时：可写台账 + `mem` CLI + evolve 导入（2026-11-13）

状态：**已实现**。范围 = 写库、写/读 CLI、语料导入、检索。**不含**注入面（P2）与切换（P4），见 §7。

## 0. 与既有文档的边界（先读这节，否则会误判本层违约）

| 既有物 | 本层怎么处理 |
| --- | --- |
| `memory_tool/service_contract/` | **原样保留**：契约层仍无运行时、不建库、不被 CLI 导入。本层是新加的一层，不 import 它，也不改它的测试期望 |
| `memory_tool/shadow*.py` | **未改**（读写路径、schema、语义都不动）。只复用其语料词汇的理解，不 import 其运行时 |
| 三个 profile 库（codex/claude/shared） | 不读不写。`mem` 在**配置解析之前**分派，profile 参数对它无意义（有负向测试） |
| Nowledge | 不写、不读，不参与本层 |

**与 `p2-write-path-minimal-loop.md` 的字面冲突：已裁决（2026-11-13，Lead）**——二者的对象不同：该文 I1/§8 管的是 **Nowledge 主库替换线（B0–B7）**，M1 承接的是 **DSH 记忆语料 `~/.dsh/memories`**（原由 `dsh-memory-evolve` 写）。M1 满足 I2（独立库/独立 schema/不导入旧库），**不接管 Nowledge 主库的写入权，I1 仍然成立**。裁决已落成两处状态注：该文 §8 末尾 + `nowledge-replacement-batches.md` B3 一栏（标明"仅 DSH 语料侧的 B3 前置"）。

## 1. schema（`SCHEMA_VERSION = 2`，2026-12-09 起）

路径：`~/.local/share/los-memory/service.sqlite3`；`MEMORY_SERVICE_DB` 覆盖；`--db` 再覆盖。WAL + `foreign_keys=ON`。

```
units(id PK, track, project, branch_scope, scope_key, state, slot, superseded_by,
      created_at, updated_at, day, origin, origin_key, retracted_at)
revisions(revision_id PK, unit_id, revision, content, digest, claim_status, created_at)
events(id PK AUTOINCREMENT, kind, unit_id, revision_id, actor, at, payload_json)  -- 只追加
units_fts(trigram) / cjk_bigrams(term, unit_id)              -- 派生，可重建
write_receipts(...) / write_outbox(...) / tombstones(...)    -- B3：幂等回执/投影队列/墓碑
```

- `track ∈ {memory,user,key,project,daily}`；`state ∈ {active,archived,deprecated}`。
- `scope_key = track|project|branch|day`（值里出现 `|` 一律拒绝，避免作用域歧义）。
- **`project` 身份 = evolve 目录名 = `sha1(字面绝对 cwd)[:12]`**（稳定、可机械反解）；人类 slug 是**显示层**，由工作区注册表在读取期解析（见 §2.2）。写侧传 slug 或 hash 都会解析成 hash 落库，所以同一事实不会因为导入时带了什么参数而变成两个可寻址名字。
- **`branch_scope`**：`NULL` = 所有分支可见（`evolve` 对"没有 `[branch:…]` 标签"的语义），否则逗号分隔的分支集（`[branch:main,dev]`）。命中判定是**集合相交**（`main` 不会误匹配 `main-old`）。
- `revisions.content` 存**整条原文**（含 `[id:…]`/`[date]` 等头标记），可回读；`digest = sha256(canonical)`。
- `events` **只追加**：本包不 UPDATE/DELETE 它（有测试对比写入前后的历史行）。
- `origin ∈ {cli, import:evolve}`；`origin_key` 唯一索引 —— 导入幂等靠它，不靠文本相似度。
- v1→v2 是**加法迁移**：只给 `units` 加 `retracted_at`，再建三张新表；不改写 unit/revision/event。
  已在 136 MiB 真实库副本上验证（`schema_version 1→2`，`units=7406` 等计数不变）。

## 2. CLI 形态（`los-memory mem …` / `python3 -m memory_tool mem …`）

| 子命令 | 关键参数 |
| --- | --- |
| `mem add` | `--track --project --branch --slot --day --content/--content-file - [--claim-status] [--dry-run]` |
| `mem replace` | `--id --content/--content-file - [--base-revision] [--event-id]` |
| `mem supersede` | `--id --content/--content-file - [--slot] [--base-revision] [--event-id]` |
| `mem archive` | `--id [--reason] [--event-id]` |
| `mem retract` | `--id --reason [--event-id]`（撤回：阻断普通读取、删词法索引、history 可读） |
| `mem merge` | `<ids...> --content/--content-file - [--slot] [--evidence] [--claim-status]`（同 scope、≥2、全 active） |
| `mem split` | `--id [--reason]`（从 merge 清单还原） |
| `mem erase` | `--id --reason --yes [--event-id]`（不可逆；回执列出剩余与不可达副本） |
| `mem receipt` | `--id | --event-id | --last`（三段位 + outbox jobs） |
| `mem erasures` | `--export FILE` / `--replay FILE --yes`（恢复备份后重放墓碑） |
| `mem list` | `--track --project --branch --day --state {active,archived,deprecated,retracted,all} --limit --offset` |
| `mem expand` | `--id [--history]`（unit + 全部 revisions + events；`--history` 允许读已撤回） |
| `mem search` | `<query> --track --project --limit --include-archived --rebuild-index` |
| `mem import-evolve` | `--root ~/.dsh/memories --only <tracks> --project-map <json> --project-map-from-registry [<path>] --samples N [--dry-run]` |
| `mem bundle` | `--cwd --branch --project --task --principal --max-tokens [--check FILE] [--no-alias-map]`（B4，§10） |
| `mem handoff` | `--from-file FILE [--check FILE]`（B4，§11；文件/`-` 均为 JSON） |
| `mem cleanup` | `plan [--project --max-candidates --near-dup-threshold --no-review]` / `apply --plan FILE --yes` / `revert --plan-id ID --yes`（B5，§12） |
| `mem snapshot` | `--cwd --branch --project --date --max-entries --max-chars --full-threshold-entries --full-threshold-chars --summary-chars --json`（§2.1） |
| `mem init` / `mem status` | `--db`；`status` 另报 `project_slug_assigned/unassigned`（§2.2） |

输出：默认 JSON（`{"ok","command","dry_run","db","simulated_fresh","data"}`；失败为 `{"ok":false,"error":{"code","message"},"details"}`），`--format text` 为人类视图。

**退出码是三态，不是 `errors.py` 的 0–5**（两套并存、不混用；后者是 profile 命令的错误码）：

| 码 | 含义 | 例 |
| --- | --- | --- |
| `0` | 判完了（含"空结果"） | 检索无命中、`list` 空、`dry-run` 成功 |
| `1` | 真否定：请求成立但目标不允许 | `--id` 不存在、`replace` 打在 archived 上 |
| `2` | 判不了：缺库/未初始化/输入不可用/请求不成立 | 空 content、缺 `--project`、语料根不存在、库缺失 |

失败路径最多到 `2`，**绝不返回 0**（工具崩了不能读成"没事"）。

**dry-run 语义**：库已存在且已初始化 ⇒ 在真库内 `SAVEPOINT` + `ROLLBACK`（"这次会对这个库做什么"）；库缺失或为空文件 ⇒ 在 **scratch 内存库**上模拟，并回报 `simulated_fresh:true`（`--dry-run` 绝不创建它要检查的文件）。
**读写纪律**：写命令可建库；**读命令（list/expand/search/status）绝不建库**（对齐 `admin doctor` 的既有纪律）。

### 2.1 `mem snapshot` 契约（P2 注入插件每回合只调它一次）

成功时**直接输出以下对象**（不套 `{"ok","command","data"}` 信封，字段名定死；失败仍走上面的错误信封）：

```json
{"ok":true,"schema":1,"cwd":"…","branch":"main","project":"2d4994d462af","project_slug":"dsfolder",
 "tracks":{"memory":{"mode":"summary","count":340,"entries":[{"id":"…","summary":"…","content_len":2304}],"truncated":0},
           "user":{"mode":"full","count":4,"entries":[…],"truncated":0},
           "key":{"mode":"summary","count":451,"entries":[…],"truncated":0,"branch_filtered":true}},
 "daily":{"date":"2026-11-13","count":55},"project_log":{"count":1819},
 "slots":{"active":48,"deprecated":19,"same_slot_multi_active":0},
 "degraded":[]}
```

- `count` = 该轨活跃条目**自然条数**；`truncated` = 因 `--max-entries`/`--max-chars` 被裁掉的条数，恒有 `count - truncated == len(entries)`。**裁的是最旧的条目**：选择按"新→旧"进行，发射仍按"旧→新"，所以未触发裁切的 payload 与旧行为逐字节一致（2026-12-01 修正；旧实现按"旧→新"选择，`--max-entries 5` 在现网只保留 2026-11-13 的五条、丢掉 470 条更新的——"保留尾部便于与 evolve 逐段 diff"这条理由随 evolve 于 2026-11-29 卸载而失效）。
- `mode` = **判定结果**：仅当"条目数 ≤ `--full-threshold-entries` **且** 总字符（按**正文**）≤ `--full-threshold-chars`"才 `full`（边界含等号）。它**不改变**裁切行为（裁切只由 `--max-*` 决定），由渲染方决定怎么呈现。
- **`--max-chars` 计的是"实际发射的字符"，不是"存储的正文字符"**：`summary` 模式每条按 `len(summary) + len(id) + "- [id] " 前缀` 计；`full` 模式才按正文长度计（同一函数分支）。**计费对象必须等于发射对象**——2026-11-13 这里出过一个静默丢条缺陷（旧实现一律按正文计费：340 条摘要只发 32.7k 字符，却被 340 条正文约 1MB 判超限，`truncated=130`），已修并配 3 条负向测试（把旧实现放回去前两条必红）。**只丢整条、不留半条摘要**；单条自身超过 `max_chars` 且轨道非空时仍发射 1 条（短答优于空轨），差额计入 `truncated`。
- 默认 caps 已按现网尺度校准：`--max-entries 500`、`--max-chars 120000`（`summary_chars` 160）。实测见 §8：memory 340 条摘要 ≈ 5.3 万字符、key 451 条约 5.7 万 ⇒ 默认下**三轨零截断**，余量约 1.8 倍。
- `entries[].summary` = `[summary:…]` 标签，否则正文首行（受 `--summary-chars` 限制）；**正文永不返回**（省 token，全文用 `expand --id`）。
- `branch` 缺省取 `git -C <cwd> rev-parse --abbrev-ref HEAD`；取不到（无 git / detached HEAD）⇒ **不过滤** + `degraded:["branch_unresolved"]`（fail-open，与 evolve 同策略）。`--branch` 显式给出则不依赖 git，且 `branch_filtered:true`。
- `degraded` 另可含 `project_map_unavailable`（注册表读不到）。**缺库不是 degraded，是 exit 2**（读命令不建库）。

### 2.2 `--project-map-from-registry`（机械反解，不猜）

`project` 的 hash 就是 `sha1(字面绝对 cwd)[:12]`，所以把**工作区注册表里的项目根逐个算 sha1** 即可建 `hash → registry key` 映射（默认 `~/syncfolder/project/los-workspace/.workspace/projects.json`；注册表里 `children` 无 `path` 的按 `<父路径>/<key>` 推导——那是注册表自己的嵌套契约，不是猜测）。**没有目录名兜底**：解析不到的 hash 保持 `project_slug: null`。

显式给了 `--project-map-from-registry` 而文件缺失/结构不认识 ⇒ **exit 2**（判不了）；未给则该映射是**尽力而为**：不可用时报 `degraded`/`project_map.available:false`，命令继续（命令不得因为本机没有工作区登记而不可用，CI 也要能跑）。`status` 用同一映射报 `project_slug_assigned/unassigned`（对 `key`+`project` 轨的去重 project 值计数；hash 或已解析 slug 两种存量形态都算 assigned）。

**已知限制（不是缺陷，2026-11-13 裁决）**：11/73 是**注册表表达力的真实上限**——其余是子目录 cwd（如 `<repo>/dsplugins/x`）或搬迁前的字面路径（如 `~/Downloads/projects/*`），注册表里没有这些"项目根"，机械反解就没有候选可算。**P4 对账时按 `project_slug_unassigned` 计数处理，不判失败**；要提高覆盖只能新增数据源（会话 cwd 台账），那是 P2/P4 的决策，不是 M1 的欠账。

**实测覆盖（2026-11-13）**：注册表 36 个 hash，语料 73 个 project 目录**只命中 11**（`dsfolder` ✓，`project_hash('/Users/echerlos/syncfolder/project/dsfolder') = 2d4994d462af`）。其余是子目录 cwd 或搬迁前的字面路径（如 `~/Downloads/projects/*`），注册表本身表达不了（见下方「已知限制」）。

## 3. 写与检索语义

- **幂等**：同 `scope_key` + 同 digest 且仍 active ⇒ 返回同一 id，不产生第二修订（只追加 `add_deduped` 事件）。`origin_key` 命中时，digest 变化 ⇒ **追加修订**而非新建。
- **槽位**（`slot`）：同 scope_key 同 slot 只允许一个 active；新的激活会把旧的置 `deprecated` + `superseded_by=新id` + `slot_supersede` 事件。**不同 project/scope 的同名 slot 互不影响**（负向测试）。
- **取代**（`supersede`）：新建单元 + 旧单元 `deprecated`，链上只有一个 active 头；历史原文仍可由 `expand` 读到。
- **归档**（`archive`）：默认召回（`list`/`search`）排除，`expand` 仍可读。
- **修订追加**（`replace`）：只对 active 单元；同内容替换=零写入。
- **幂等键**（B3）：写命令可带 `--event-id`；同键同载荷返回同一 receipt（同 `server_seq`），
  同键异载荷拒绝为 `idempotency_conflict`（exit 1，传输层 409），不覆盖。
- **receipt**（B3）：每条写都有 `receipt_id`；`canonical_committed` / `lexical_ready` /
  `semantic_ready` 分开，`semantic_ready` 目前恒 false 并带 `semantic_unavailable`。
- **撤回**（B3 `retract`）：写 `tombstones`（不含原文）、置 `retracted_at`、删两套词法索引；
  普通 `expand` 拒绝，`expand --history` 可读；`restore`/`replace`/`supersede` 拒绝；
  `rebuild_index` 跳过。`erase` 也写 tombstone，供恢复后 `erasures --replay`。
- **检索**：每词按能力选路 —— ≥3 字符走 `units_fts`(trigram)，2 字符 CJK 走 `cjk_bigrams`，其余 `scan`。索引**只收窄候选**，Python 子串判定保持权威 ⇒ 召回不会比全扫差（索引缺失时降级为 scan，而不是返回空）。`meta` 报 `paths/usable/mode/scan_terms/candidates`，让"没命中"与"索引没建"可分。评分 = 命中词数 + 出现密度（非学习型相关性）。
- 索引索引的是**正文 + 人类可读头标记（`[summary:…]`/`[<project>]`）**，不含 `[id:…]`/日期，避免按元数据命中。

## 4. 导入映射（evolve markdown → track）

| 语料 | track | project / day |
| --- | --- | --- |
| `MEMORY.md` | memory | — |
| `USER.md` | user | — |
| `projects/<hash>/KEY.md` | key | `project = <hash>`（= `sha1(字面 cwd)[:12]`，可复核；不猜 slug） |
| `projects/<hash>/MEMORY.md` | project | 同上 |
| `daily/YYYY-MM-DD.md` | daily | `day = 文件名`（显式排除 `*.todo.md`） |
| `TODOS*.md`、`projects/<hash>/TODOS.md` | **不导入** | 计数 + 字节数写进报告（待办归宿主插件） |

- **`§` 只有独占一行才是分隔符**：行内 `§`（章节引用）保留。实测语料 9,617 个独立 `§` 行、**867 行含行内 `§`**；`text.split("§")` 会造出碎片。
- **文件身份是 `(st_dev, st_ino)`**：symlink 目录与硬链接都只读一次，别名分组写进报告（实测 7 组 symlink + 14 组别名，含 `projects/faab4b6033b2 → 2d4994d462af`）。
- **导入身份**：有 `[id:8hex]` ⇒ `evolve:id:<track>:<project>:<id>`（上游改文 ⇒ 同单元新修订）；无 id ⇒ `evolve:hash:<track>:<project>:<rel>:<digest>[#n]`（同文件真重复保留并记 `duplicates_kept`）。
- **生命周期 token**：`[slot:]` → 槽位交接；`[supersedes:xxxx]` → 目标置 deprecated（解析不到则计 `supersede_unresolved`，不静默）；`[deprecated(:xxxx)]` → 该单元直接 deprecated。
- **只增不删**：第二遍必须 `created=0`；上游删除不由本层处理（P4 对账）。

## 5. 实测（2026-11-13 21:03，语料是活的，数字带时间戳）

```
python3 -m memory_tool mem import-evolve --root ~/.dsh/memories --dry-run
  memory 340 / user 4 / key 768 / project 2772 / daily 2808 / 合计 6,692 条（184 文件）
  deprecated_imported 19 / supersede_edges 19 / unresolved 0 / duplicates_kept 0
  TODOS 跳过 16 文件 / 344,587 B；别名 14 组；dry-run 未创建任何文件（7.6 s）
python3 -m memory_tool mem import-evolve --root ~/.dsh/memories --db <临时库>
  第 1 遍 created=6692（5.8 s）；第 2 遍 created=0 / unchanged=6692（0.46 s）
  status：units 6692 / revisions 6692 / events 6730 / fts 6692 / bigram 557,251 / 128.7 MB
```
检索实测（同一临时库）：`superagent` 491 命中·trigram；`记忆` 195·bigram；`los-memory` 51·trigram；多词 `superagent 派发` 104·混合路；单次 CLI 0.16–0.24 s。`网关端口` 0 命中 —— 已用 `grep -F` 复核语料确无该连续串（不是漏检）。

## 6. 测试

`tests/unit/test_ledger_{store,import,cli,snapshot,export,lifecycle,bundle,handoff}.py`：**160 条**（`lifecycle` 20 条见 §9；`bundle` 21 条见 §10；`handoff` 21 条见 §11；`cleanup` 12 条见 §12；`export` 9 条是回退面），`python3 -m pytest tests/unit/test_ledger_store.py tests/unit/test_ledger_import.py tests/unit/test_ledger_cli.py tests/unit/test_ledger_snapshot.py tests/unit/test_ledger_export.py tests/unit/test_ledger_lifecycle.py tests/unit/test_ledger_bundle.py tests/unit/test_ledger_handoff.py tests/unit/test_ledger_cleanup.py -q`。

**已修的缺陷（2026-11-13 真库联调发现）**：`_render_track` 的预算按**正文**长度计费，而 `summary` 模式只发摘要 ⇒ 340 条摘要（32.7k 字符）被判超 200k 预算、`truncated=130`；注入侧不看 `truncated` 就等于**静默丢条**。修法 = 按实际发射字符计费（`full` 分支才按正文）。回归 `test_budget_is_charged_for_what_is_emitted_not_the_body` / `test_truncation_follows_the_title_budget` / `test_full_mode_budget_still_charges_the_body`：把旧实现放回去前两条必红，把 `full` 分支改成按摘要计第三条必红（两种变异均已实测）。
负向控制（每条都验证"守卫坏掉就会红"）：同 slot 第二个 add 必须把旧条 deprecated 且 `same_slot_multi_active==0`；**同名 slot 换 project 不得被弃**；重复 add 幂等且 revisions 不增；supersede 链只剩一个 active；archive 后 list 不含而 expand 可读；replace 打在 archived 上被拒；空 content ⇒ exit 2；库缺失 ⇒ exit 2 且**不创建文件**；dry-run 前后 events/revisions 不变且缺失库不被创建；events 历史行逐字节不变；`§` 行内不切（并断言 naive split 会切）；导入第二遍 created=0；`[supersedes:]` 落成真边；改文变修订不变单元；symlink 别名只导一次；TODOS 计数且零导入；`--only` 生效；语料根缺失 ⇒ exit 2；`mem` 不落 profile 库（重定向 HOME 验）。

## 7. 裁决记录与未做项

**四项裁决（2026-11-13，Lead，已落进本文与关联文档）**：①契约冲突 → M1 是 DSH 语料写入线，不接管 Nowledge 主库替换线，I1 成立（§0，两处状态注已加）；②退出码 → **两套并存不合并**（`mem` 仪器三态 vs `exit_codes.py` 的 0–5 profile 错误码），只在 §2 保留分工说明；③`project` → 不猜，改机械反解（§2.2），映射进 `status`；④命名统一用 **M1**（P1 只作阶段别名）。

未做 / 仍需决策：

**已由后续阶段接上（2026-11-29 更正）**：注入面 P2（`dsh-memory-inject`，mode=inject）与写入口 P4 都已上线——DSH web profile 自 2026-11-18 起用本层作为唯一写者，本层不再是"没有调用方"。仍未做的是这一层之上的 B4（Working Memory/bundle/handoff）与 B5 的计划器集成（见 §9）。

**2026-12-09 B3 第一增量**：幂等/409、receipt 三段位 + outbox、`base_revision` 冲突、
`retract`/tombstone、erase 恢复重放与 N1–N11 运行时测试已落地，见
[`b3-write-runtime-increment.md`](b3-write-runtime-increment.md)。仍未做：宿主工具透传幂等键、
语义 outbox worker、服务层 principal/epoch cursor、跨设备传输。

1. **project slug 覆盖 11/73**（§2.2）。要不要把"会话 cwd 台账"（如 `dsh_session_catalog` / session 记录里的 cwd 列表）也作为**声明的**候选来源喂进反解？那仍是查表，但会引入新的数据依赖，属 P2 决策。
2. **`snapshot` 默认 caps 已按现网尺度校准（2026-11-13）**：`max_entries=500` / `max_chars=120000` / `summary_chars=160`，实测默认下 memory/user/key 三轨零截断（evolve 现网注入约 67k 字符，两边不互为短板；P2 侧传 `maxEntries=600`）。最终注入体积仍以 P2 diff 为准——这里给的是"不会平白丢条"的下限。
3. **`daily`/`project_log` 只给计数不给条目**（按 Lead 给的 schema）。若 P2 想在注入里显示「今天已写 N 条」以外的内容，需要扩 schema（`schema` 字段就是为这种变更留的）。

## 8. 样例（2026-11-13，真实语料导入临时库后实测）

`mem status`（临时库，避免在默认路径留状态）：
```
$ python3 -m memory_tool mem status --db "$T/s.sqlite3" --format text
db: /var/folders/…/s.sqlite3 (schema v1)
units=6696 revisions=6696 events=6734 fts_rows=6696 bigram_rows=557578 bytes=128876544
by_track={'daily': 2810, 'key': 768, 'memory': 340, 'project': 2774, 'user': 4}
by_state={'active': 6677, 'deprecated': 19}
project_slug: assigned=11 unassigned=62 (registry available=True, mapped_projects=36)
```

（此行是 2026-11-13 的样例，当时 schema 为 v1；2026-12-09 起为 v2，迁移只加列/加表。）

`mem snapshot`（cwd=dsfolder，**默认 caps**；`--format text` 是同一 payload 的人类视图。此为本轮预算修复后的实测）：
```
cwd=/Users/echerlos/syncfolder/project/dsfolder branch=main project=2d4994d462af slug=dsfolder
memory  summary count=340   shown=340   truncated=0
user    full    count=4     shown=4     truncated=0
key     summary count=451   shown=451   truncated=0
daily 2026-11-13 count=55
project_log count=1819
slots active=48 deprecated=19 same_slot_multi_active=0
degraded=[]
```
`key count=451` 是**分支过滤后**的条数（该 project 的 key 活跃条共 451，其中 419 条无 `[branch:]` 标签、32 条带 `main`）；换 `--branch superagent/T104-…` 得 419——过滤是真生效的，不是空转。

同一 cwd 抬到 `--max-entries 800 --max-chars 200000` 结果不变（三轨仍 340/4/451 全发射）。**旧实现**在同一条命令下是 `memory n=210/trunc=130`、`key n=178/trunc=273`，而实际发射的摘要只有 32,664 / 21,630 字符——这就是"计费对象不是发射对象"的可复现证据。

## 9. 生命周期动作：merge / split / erase（B5，2026-11-29）

这三条对应 `memory-hygiene-and-consolidation.md` §5 的状态机；实现只做**存储层**，
复审队列与 `plan_id` 仍归清理计划器（`hygiene_cleanup.py`）那一层。

| 动作 | 机械后果 | 拒绝码（exit 1） |
| --- | --- | --- |
| `merge(ids, content, evidence)` | 新建 1 条 active 单元；成员置 `deprecated` + `superseded_by=新id`；`merge_formed` 事件里写**拆分清单**（每个成员的 id/revision/state/slot/digest/superseded_by/track/scope_key）。`evidence` 必填（存储层与 CLI 都拒空） | `merge_needs_two_units` / `merge_target_not_active` / `merge_scope_mismatch`（scope_key 必须相同）/ `merge_target_in_open_conflict` / `merge_target_is_merged`（只支持一层）/ `merge_duplicate_content`（同 scope 已有同 digest 的 active）/ `slot_occupied` / `sensitive_content_refused` |
| `split(id)` | 按清单把成员恢复成合并前状态（active、`superseded_by=NULL`），合并单元转 `archived`；先校验**成员集合 == 清单**、revision/digest/track/scope 未漂移、槽位未被他人占用，任一不符整组拒绝；`merge_split` 事件记录 `merge_event_id` | `not_a_merged_unit` / `merged_unit_not_active` / `member_state_drift` / `member_revision_drift` / `member_scope_drift` / `member_track_drift` / `split_member_set_mismatch` / `split_manifest_invalid` / `slot_occupied_after_merge` / `split_manifest_empty` |
| `erase(id, reason, --yes)` | 先取写锁；物理删除 `units`（revisions 走 FK 级联）、按 `unit_id` 删 `units_fts` 行与 `cjk_bigrams`；**按字段**脱敏 `content/excerpt/text`（保留 `conflict_id` 等结构），并对 `conflict_escalated` 按 digest/existing_id 关联同一段正文；删除后重算三处投影，任一非 0 即抛错回滚；插入 `erase` 事件作为审计锚点 | `erase_has_successor`（有别的单元指向它）/ `erase_merge_member`（仍是 active 合并的成员 ⇒ 先 split）/ `erase_open_conflict` / `erase_incomplete`（删除行数≠1 或投影残留）；**CLI 缺 `--yes` 是 exit 2**（请求未被授权，还没碰库） |

- **为什么 merge 不改写成员**：改写会让 `split` 无法逐字段还原；保留成员行、只动
  `state/superseded_by`，`split` 就是一次状态恢复（测试逐字段比对 content/revision/scope/slot）。
- **为什么清单放事件里**：`events` 是 append-only 的既有审计面，不引入第二张真值表。
  `split` 取该单元**最新**一条 `merge_formed`；**只支持一层合并**（再合并会被
  `merge_target_is_merged` 拒绝——嵌套会让拆分顺序影响结果，不假装支持）。
- **写锁**：三个动作在第一次读之前 `BEGIN IMMEDIATE`（`transaction()` 本身不显式开事务，
  否则"读成员 → 校验 → 写"之间另一个连接可以插进来；2026-11-29 双连接实测过）。
- **erase 回执**的 `residual_copies` 是合同的一部分：加密异地备份、别的单元自己的正文、
  导出的 markdown 语料都不在这个库里，回执必须点名，不能声称"到处都没了"。
  注意：**本库内**引用被擦正文的事件会被按字段脱敏，所以"库内事件"不再算残留。
- **未做**：复审队列的 `plan_id` 绑定、`merge` 候选聚类、`erase` 的跨投影对账（bundle/导出）。
  它们属于清理计划器，不在存储层伪造。

测试：`tests/unit/test_ledger_lifecycle.py`（20 例）。负向控制覆盖：跨 scope、非 active、开放冲突、
敏感正文、重复正文、二次 split、成员状态/修订/槽位漂移、成员集合不符、有后继 erase、缺 `--yes`、
缺 `--evidence`、dry-run 零写入、带空格 id、以及"擦除后冲突提案不可重放"。

## 10. Working-context bundle（B4，2026-11-29）

`mem bundle` 是 B4 的**读面**：把账本里已在作用域内的规范条目按预算组装成一份可追溯、可失效的
上下文，不做生成式总结（那需要模型，另立一层）。

**输出**（默认 JSON）：`cwd/cwd_raw/cwd_aliased_from`、`project/branch/task/principal`、
`budget`、`sections`（preferences / project_facts / global_facts / recent_project 各自的
count/emitted/omitted）、`entries[]`、`omitted`、`daily` 计数、`conflicts{open,ids}`、
`degraded`、`invalidation{generation_key, sources, scope_cursor, project_map_digest,
invalidates_on}`。

- **预算计费对象 = `rendered`**：把每条渲染成 `- [unit] (track rN) summary`，按该行估 token
  （CJK 1 token/字、其余 ceil(chars/4)，`budget.estimator` 明说不是模型 tokenizer），加 5 token
  结构开销；正文不参与计费；单条超预算就跳过并计入 `omitted`，`used_tokens` **不超过**
  `effective_tokens`（默认 2000，硬上限 6000，超出时 `clamped=true`）。`rendered` 是真正的
  受预算约束产物；JSON 的 `omitted.unit_ids`（≤200）与 `conflicts.ids`（≤50）另有列表上限，
  文档不再声称"整个 JSON 不超过预算"。
- **可追溯**：`list_units` 现在把 `revision_id` 与 `revision/digest/content` 从**同一行**取出，
  整个 build 在一个 SQLite 读快照里完成 ⇒ 并发 `replace` 不会出现"摘要是 r1、revision_id 指向 r2"。
  没有 source revision 的条目**不发射**（计入 omitted + `source_unresolved` degraded）。
- **失效键**：`generation_key = sha256(recipe, budget_tokens, cwd, project, branch, principal,
  task, sorted(sources), project_map_digest, scope_cursor, event_cursor, open_conflict_ids,
  daily{date,count})`。`event_cursor` 取 append-only `events` 的 `MAX(id)`，所以"只新增一条待裁决
  提案"和"同一秒内的修改"也会失效；`daily` 让跨午夜失效。
- **check**：`mem bundle --check FILE` 接受**标准信封**（`mem bundle > f.json` 可直接回灌）或裸 payload；
  先校验 `entries` 与 `sources` 一一对应、每个 `revision_id` 在 `revisions` 里与 unit/revision/digest
  一致（对不上 ⇒ exit 2 `bundle_source_corrupt`，不是 valid）；再用保存的元数据重建并比较键，
  逐条分类 `ok/changed/retired/missing`。exit `0` 有效 / `1` stale / `2` 判不了。重建时显式
  `alias_map=None`（cwd 已规范化）并用文件记录的 project-map 路径。
- **作用域**：`key` 轨按 project+branch 过滤（集合相交，`main` 不匹配 `main-old`），`memory/user`
  全局，`project` 轨用 SQL `DESC + LIMIT 40` 取**最新** 40 条；`daily` 只给计数。
  `--project` 显式给空白 ⇒ exit 2 `project_required`（**不允许**退化成"不过滤"把别的项目 KEY 混进来）。
- **冲突只给 id**：`conflicts.open` 是待裁决提案的计数与 id，不含正文——提案不是规范记忆。
- **打包是硬优先级，没有配额**：preferences → project_facts → global_facts → recent_project。
  实测 dsfolder（475 条 key）在 2,000 token 下只发出 6 条偏好 + 15 条 key，
  `global_facts` / `recent_project` 为 0（`sections` 如实显示）。按节保底是 recipe 的演进项，
  不是当前行为——不要把它读成"这些轨没有内容"。
- **诚实边界**：账本没有 principal/私密列，`principal` 进键但**不能**过滤行，构建结果**始终**含
  `degraded: ["principal_not_enforced"]`（可能还有别的降级）；LLM 总结生成器未做；handoff 见 §11。

测试：`tests/unit/test_ledger_bundle.py`（21 例：预算不超/只计渲染、跨项目隔离、空白 project 拒绝、
分支过滤、最新 40、逐条可回查、确定性、check 的 valid/changed/retired/missing/新条目/新冲突失效、
损坏 source ⇒ exit 2、空账本 valid、CLI 信封回灌、缺库 exit 2、CLI stale=1）。

## 11. Handoff（B4，2026-11-29）

`mem handoff` 处理**作者写的**交接记录：目标、已完成（claim + evidence ids）、未完成、失败、约束、
来源 threads、代码 revision。工具不生成内容，只做三件事：解析证据、把不可验证的结论降级、给出可复核的失效键。

- **verified 的机械定义**：一条 claim 至少引用一条 evidence，且**全部** evidence 当前 `active`、其
  `revision_id` 确实属于该 unit、`revision/digest` 与记录一致。否则是 `unverified`：
  `no_evidence`（没给引用）或 `missing_evidence`（有引用但缺失/退役/变更）。渲染把未验证的放在
  「待验证（不可作为高可信）」，不混进「已完成」。**引用内容是否真的支持结论，工具判不了**，
  接收者要 `mem expand` 回读。
- **check**：重新解析每条证据（`ok/changed/retired/missing/corrupt`；`corrupt` = revision_id 不存在、
  属于别的 unit、或与记录的 revision/digest 不符），重新推导 claim 的 status/reason 并与文件里的比较，
  重新跑 `git rev-parse --git-dir` + `rev-parse --verify <rev>^{commit}` 校验代码 revision，
  最后重算 `generation_key` 并（键一致时）重新渲染比对。exit `0` valid / `1` stale / `2` 判不了。
- **代码 revision 三态**：`ok`（本地能解析）/ `missing`（仓库能打开但 commit 不存在 ⇒ stale）/
  `unverified`（目录不在、不是 git 仓、超时 ⇒ 只记 degraded，**不判 stale**）。只核验本地已有对象，
  不自动 fetch；`repo` 在输入规范化时转成绝对路径，避免随接收者 cwd 漂移。
- **失效键**：`sha256(recipe, goal, project, branch, claims[{claim, evidence[{unit,state,revision,digest}]}],
  remaining, failures, constraints, threads, code{requested_revision,commit})`。所以改 claim 正文、
  改某条 claim 的证据绑定、改 remaining/failures/constraints，都会 stale；不只是 evidence 变更。
- **信封回灌**：`mem handoff > f.json` 的产物可直接 `--from-file` 重建（`normalize` 从 evidence 对象取
  `unit_id`、从 `requested_revision` 取请求值）；`--check` 也接受信封。**text 输出是 markdown，
  `--check` 只接受 JSON/JSON 信封**——markdown 是给人读的，不是可复核输入。
- **能力边界（如实）**：没有签名。键能发现"意外改动/过期"，不能证明"谁写的"；一个能重算键的人可以伪造。
  需要作者身份时必须另加签名/权限层（P2 契约里才有）。

测试：`tests/unit/test_ledger_handoff.py`（21 例：verified/无证据/缺失/退役、check 的 changed/retired/
missing、改 claim status、借别的 unit 的 revision_id、代码 revision 的 ok/missing/unverified、
缺失→可解析的 stale、信封回灌、markdown 不是 check 输入、goal 被改、CLI 参数二选一）。

## 12. 清理计划器：plan / apply / revert（B5，2026-11-29）

`memory-hygiene-and-consolidation.md` §8.3 要求"预览与执行是同一次点击的两个阶段、执行回显
`plan_id`、台账可审计"。账本侧的实现是：

| 命令 | 行为 | 写入 |
| --- | --- | --- |
| `mem cleanup plan` | 扫 active 单元，产出**只读**计划：可执行动作 + 仅供复核的近似重复 | 无 |
| `mem cleanup apply --plan FILE --yes` | 用计划里的 inputs **重建**计划并比对 `plan_id`；逐条校验 revision/digest/state；全部通过才 archive | 账本 + `cleanup-ledger.jsonl` |
| `mem cleanup revert --plan-id ID --yes` | 读台账里该 plan 的**最后一次 apply**，校验仍是 archived 且 revision/digest 未变，再 restore | 账本 + 台账一行 `revert` |

- **可执行动作只有可逆的 archive**：`exact_duplicate`（同 track+scope+canonical digest 的重复，
  保留最新一条）与 `slot_multi_active`（同 scope+slot 多于一条 active）。近似重复（5-gram
  Jaccard ≥ 阈值）只进 `review`，`handling` 明写 `review_only`——merge/split 仍是显式所有者动作。
- **plan_id 是内容寻址**：`sha256(recipe, inputs, actions)`。apply 用计划里的 inputs 重建，
  动作集合一变（目标被改、重复消失/新增）就 `plan_stale` 并**在第一次写之前**拒绝；
  无关单元的新增不改变动作集合，计划不会因此失效。
- **scope**：给 `--project` 时只收窄 key/project 轨；`memory/user` 是全局轨。近似重复扫描按
  track+scope 分桶、每桶只看最近 60 条（`near_dup_window` 明示），避免 O(n²) 失控。
- **台账**：`~/.dsh/memory-inject/cleanup-ledger.jsonl`，一行一次 apply/revert，含
  `plan_id` / `actor` / `inputs` / `applied[{unit_id,code,expected,actual}]` / `restored`。
  台账行在 **DB 事务提交之后**写（回滚的 apply 不留假记录）；`--dry-run` 既不写台账也不提交。
- **dry-run**：`apply --dry-run` 在事务内执行并回滚，且**不写台账**；revert 同理。
- **未做**：merge 候选聚类（近重复只复核）、erase 的跨投影对账、把审核结论接回 `hygiene_verify`
  的抽样面。它们不阻塞当前可逆闭环。

现网实测（2026-11-29，11,116 active）：`plan` 用时 ~3 s，`actions=0`、`review=2`
（账本没有精确重复/槽位冲突；两条近重复只提名）。

测试：`tests/unit/test_ledger_cleanup.py`（12 例：plan 内容寻址、无关写入不失效、apply 归档+台账、
stale 计划零写入、revert 恢复、revert 冲突、近重复只复核、project 隔离、缺 `--yes` exit 2、
CLI plan→apply→revert 闭环、restore 拒绝非 archived）。
