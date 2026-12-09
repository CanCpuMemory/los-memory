# B2a · 重排 / 查询扩展 / 文本构造对照：有 +Δ，但没到 0.50（2026-12-09）

> 归属：`docs/design/nowledge-replacement-batches.md` B2 的后续证据面。
> 只读实验：模型、依赖、索引都在 `/tmp`（`/tmp/b2env`、`/tmp/b2models/*`、
> `/tmp/b2index-live-256.sqlite3`），不进仓库；私有用例只出现 case id 与聚合指标。
> 语料快照：`~/.local/share/los-memory-shadow/eval/snap-live.sqlite3`
> （2026-11-29 20:17，11,116 条 active；索引 generation `7eb60a78…ae55d`）。

## 0. 结论

1. **基线复现**：21 例改写探针 recall@5 **0.1905**（4/21）、MRR@10 **0.0952**、
   best@20 **0.3810**（8/21），与 11-29 报告逐位一致。
2. **最好变体**是“中文查询 + 人工英文翻译的候选并集 + Jina cross-encoder”：
   recall@5 **0.3810**（8/21）、MRR@10 **0.2901**、best@20 **0.4762**（10/21）。
   相对基线 +0.1905 recall、+0.1949 MRR、+0.0952 best@20。**MRR 过了 +0.10，但
   recall@5 距 0.50 还差 0.119 ⇒ B2a 未通过，B2 仍红。**
3. 单语 rerank、PRF、标题融合、句级最大、字面 bigram、查询前缀重复，没有一组
   recall@5 超过 **0.238**（5/21）。有 +Δ，但离 0.50 很远。干净文本只在 CE 诊断里试了
   target-vs-pool：p02/p17 变好、p13/p15 变差，没有形成全量可复现的增量。
4. **瓶颈不是“再换更大的 embedding”。** 中文 full/title/bigram + 英文翻译的候选并集
   在 top-300 已覆盖 **19/21**；加上句级通道覆盖 **20/21**。Jina 只把其中 8 个排进
   top-5，差距在 reranker 的排序精度，不在候选是否存在。把所有方法的 top-5 并起来也只有
   **10/21（0.476）**，所以靠现有方法调权重过不了 0.50。
5. **跨语言是 p05/p09 的主因**：中文查询对英文记录，e5 排名 10335 / 10044；人工英文
   翻译后分别是 **1 / 17**。离线 Argos zh→en 翻译质量不足（p05 的翻译丢掉了
   flowchart/edge/node 这些关键词），不能直接替代。
6. **字面 contract 已定案**：保留 lexical-fill fast path，RRF 只作用于语义重排。`auto`
   在 40 例上把 17 例按查询特征路由到 fast path、23 例走 RRF；fast path 字面 recall@5 **1.0**、
   前缀违规 **0**，只用 e5 填空、不跑 cross-encoder。RRF 的 12 个前缀违规仅在强制 RRF 诊断模式
   出现，不是生产默认。
7. **40 例也没有转绿**：按 project 过滤后的干净 baseline，e5 full 的语义指标是
   **0.675 / 0.6667 / 0.75**；修正后的 Jina CE 重跑把 MRR 抬到 **0.7167**，但语义
   recall 仍是 **0.675**、best@20 仍是 **0.75**，改写子类 **0.2**。21 例的增量没有
   平移到 40 例的 recall/best@20。

## 1. 方法与复现

| 项 | 值 |
| --- | --- |
| 用例 | 21 例私有改写探针（`paraphrase-probes.jsonl`；校验器 21/21 valid） |
| 语料 | 11,116 条 active；索引一条记录一条向量 |
| 第一段 | `multilingual-e5-small` int8，sha256 `f80102d3…c193`；文本 `title×2 + body[:1200]`，截断 256 |
| reranker A | `bge-reranker-base` int8，sha256 `dd98f3e6…3244` |
| reranker B | `jina-reranker-v2-base-multilingual` int8，sha256 `c5220cf8…15c3` |
| 指标 | recall@5（期望集合覆盖率）、MRR@10、best@20；字面类单独看 recall@5 与前缀一致性 |

复跑：

```bash
/tmp/b2env/bin/python scripts/build-semantic-index.py \
  --db ~/.local/share/los-memory-shadow/eval/snap-live.sqlite3 \
  --out /tmp/b2index-live-256.sqlite3 --model-dir /tmp/b2models/e5
/tmp/b2env/bin/python tools/spikes/b2a-rerank/probes.py
/tmp/b2env/bin/python tools/spikes/b2a-rerank/probes.py --reranker /tmp/b2models/reranker
/tmp/b2env/bin/python tools/spikes/b2a-rerank/probes.py \
  --reranker /tmp/b2models/jina-reranker --translations /tmp/b2a-translations.json
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py \
  --reranker /tmp/b2models/jina-reranker
```

## 1.1 评测缺陷修正与干净 baseline

第一版脚本有四处会让数字不可复核的缺陷，本轮已修：

1. `CrossEncoder` 把 padding id 硬编码为 `0`；Jina/XLM-R 的 `config.json` 是
   `pad_token_id=1`，原实现实际用了错误的 pad token。现在从 `config.json` 读，并用
   `id_to_token` 取对应 token。
2. `--topk` 默认 300，与报告里的 K=100 不一致；现在默认 100。
3. 双语 CE 只给中文 query 打分；现在对中文 query 和英文翻译各打一次，取 `max(zh, en)`。
4. 40 例的语义候选没有按 `scope.project` 过滤；现在通过 `record_facets(space, project)`
   限定候选。`cases40.py` 同时新增 `--fusion rrf|lexical-fill`（默认 RRF）和
   `--semantic full|sentence`（默认 full）。

修正后在同一个冻结快照、同一个 256-token 索引上重跑：

| 21 例探针 | recall@5 | MRR@10 | best@20 |
| --- | --- | --- | --- |
| e5 baseline | 0.1905 | 0.0952 | 0.3810 |

| 40 例 | 语义 recall@5 | 语义 MRR@10 | 语义 best@20 | 字面 recall@5 | 前缀违规 |
| --- | --- | --- | --- | --- | --- |
| lexical-fill + full | 0.675 | 0.6667 | 0.75 | 1.0 | 0 |
| lexical-fill + sentence | 0.675 | 0.6967 | 0.80 | 0.9 | 0 |
| lexical-fill + Jina CE | 0.675 | **0.7167** | 0.75 | 1.0 | 0 |
| RRF + full | 0.675 | 0.700 | 0.75 | 1.0 | 12 |
| RRF + sentence | 0.700 | 0.705 | 0.80 | 0.9 | 12 |

RRF 行的 12 个前缀违规是融合的预期副作用：RRF 会按两路排名重排 lexical top-20。
因此生产 contract 必须二选一：字面查询继续走 `lexical-fill`/literal fast path，或接受
RRF 重排并单独保证字面 recall（本轮 RRF 的字面 recall 仍为 1.0）。RRF 模式仍会在
字面 recall 低于 lexical 时 exit 1。RRF+full 的分类变化：chinese_short 0.8→1.0，
relational_multihop 0.4→0.5，semantic_paraphrase 0.0→0.2；40 例门槛仍是红的。

**修正对结论的影响：** 21 例 e5 baseline 逐位不变；40 例按 project 过滤后，e5 语义基线
是 **0.675 / 0.6667 / 0.75**，不是旧表的 0.700——旧口径没有过滤跨项目记录。
修正后的 40 例 Jina CE 重跑得到 **0.675 / 0.7167 / 0.75**（字面 1.0，前缀 0 违规），
MRR 确实过 0.70，但 recall 和 best@20 没动。21 例的“Jina 双语 CE 0.381”也已用修正后的
pad/双语打分复算，MRR 从 0.2099 修正到 **0.2901**，recall/best@20 不变。

## 2. 基线：召回都发生在很浅的位置

21 例里只有 8 例的期望记录在 e5 top-20；p02/p05/p09 在 top-1,000 之外。

| k | recall@k | 说明 |
| --- | --- | --- |
| 5 | 0.1905 | 4/21 |
| 20 | 0.3810 | 8/21 |
| 50 | 0.4286 | 9/21 |
| 100 | 0.4762 | 10/21 |
| 200 | 0.4762 | 10/21 |
| 500 | 0.7619 | 16/21 |
| 1000 | 0.8571 | 18/21 |
| 2000 | 0.8571 | 18/21；p02 6381、p05 10335、p09 10044 |

候选并集的覆盖率（每例取各通道 top-300）：

| 通道 | 覆盖 | 缺口 |
| --- | --- | --- |
| 中文 full | 12/21（0.571） | 9 例 |
| 中文 full + title + bigram | 15/21（0.714） | 6 例 |
| 再加英文翻译 full | 19/21（0.905） | p14、p17 |
| 再加句级 max | 20/21（0.952） | p17（句级 747） |

**候选不是主要瓶颈**：20/21 都能被某个通道在 top-300 找到；问题是怎么把它们排到前 5。

**本轮方法的 oracle 天花板**：把所有变体的 top-5 取并集，只有 **10/21** 个 case 曾把
期望记录排进 top-5（p04/p05/p06/p07/p08/p13/p16/p18/p19/p20）。即使有一个 oracle
在这 10 个 case 里都选中正确的候选，recall@5 也只有 **0.476 < 0.50**。要过线必须新增一个
通道或 reranker，把第 11 个 case 排进 top-5；在这些方法之间调权重不够。

## 3. 变体结果（21 例改写探针）

| 变体 | recall@5 | MRR@10 | best@20 | 结论 |
| --- | --- | --- | --- | --- |
| e5 基线 | 0.1905 | 0.0952 | 0.3810 | 4/21、8/21 |
| PRF（n=5，α=0.2） | 0.1905 | 0.0833 | 0.4286 | recall 没涨，MRR 反降 |
| 标题融合（w=0.3） | 0.1905 | 0.0974 | 0.3810 | recall 没涨 |
| 句级 max（w=0.5） | 0.2381 | 0.1421 | 0.4286 | 5/21；p19/p20 被推后 |
| 中文 bigram IDF | 0.1429 | 0.1190 | 0.2381 | 3/21；只在 p04/p07/p16 强 |
| 查询前缀重复 `query: query:` | 0.2381 | 0.1429 | 0.4286 | +1 例，量级不足 |
| bge CE，e5 top-300 | 0.2381 | 0.1497 | 0.4286 | 5/21；p06/p08/p13/p18 被推后 |
| bge CE，zh+en 并集 K=100 | 0.2857 | 0.1997 | 0.4286 | 6/21；MRR 过 +0.10 |
| **Jina CE，zh+en 并集 K=100** | **0.3810** | **0.2901** | **0.4762** | **8/21、10/21；仍未到 0.50** |

注：`bge CE，zh+en 并集 K=100` 那一行是修正前的数字，bge 也是 XLM-R（pad id=1），
同样受硬编码 pad=0 的影响；本轮没有复算 bge，不拿它和 Jina 做结论。

文本构造的另一个候选是“去掉标题/正文开头的 `[时间] [git main]` 噪声”。只在 CE 诊断的
target-vs-pool（1 个期望 + 100 随机 + top-20 语义近邻）里试过：p02 7→3、p17 9→3 变好，
p13 2→49、p15 31→64 变差；没有形成全量索引和可复现的正增量，因此没有进入上表。

### 3.1 逐例排名

`>20` 表示不在该方法保留的 top-20；基线列是完整 e5 排名的真实名次。
Jina 列是修正 pad/双语打分后的重跑；bge 列仍是修正前数字（pad 同样受影响），只作历史对照。

| case | 基线 | Jina zh+en | bge zh+en | 句级 max |
| --- | --- | --- | --- | --- |
| p02 | 6381 | >20 | >20 | >20 |
| p03 | 12 | 12 | 14 | 8 |
| p04 | 10 | 4 | 3 | 5 |
| p05 | 10335 | **1** | >20 | >20 |
| p06 | 5 | 5 | 13 | 8 |
| p07 | 2 | 1 | 1 | 1 |
| p08 | 5 | 2 | 4 | 3 |
| p09 | 10044 | >20 | >20 | >20 |
| p10 | 827 | >20 | >20 | >20 |
| p11 | 14 | >20 | >20 | 28 |
| p12 | 286 | >20 | >20 | >20 |
| p13 | 82 | **1** | >20 | 44 |
| p14 | 472 | >20 | >20 | 42 |
| p15 | 407 | >20 | >20 | >20 |
| p16 | 1 | 7 | 2 | 1 |
| p17 | 448 | >20 | >20 | >20 |
| p18 | 15 | >20 | 9 | 5 |
| p19 | 33 | **1** | 1 | 15 |
| p20 | 222 | **1** | 1 | 16 |
| p21 | 880 | >20 | >20 | >20 |
| p22 | 397 | >20 | >20 | 47 |

### 3.2 跨语言诊断

| case | 中文查询 e5 | 人工英文翻译 e5 | 说明 |
| --- | --- | --- | --- |
| p02 | 6381 | 146 | 英文翻译把候选拉进 top-200，但两个 reranker 都没排进 top-5 |
| p05 | 10335 | **1** | Jina 能识别，bge 不能（诊断池 73/121） |
| p09 | 10044 | 17 | 两个 reranker 都排不进 top-5（Jina 45/51、bge 110/121） |

离线 Argos zh→en 的翻译质量不足：p05 丢掉了 flowchart/edge/node 这些关键词，
union@100 只有 0.571，union@300 0.667；人工翻译的对应值是 0.619 / 0.762。

## 4. 40 例回归：project 过滤后的干净基线

| 指标 | auto + full | auto + Jina CE | lexical-fill + full | lexical-fill + sentence | RRF + full | RRF + sentence |
| --- | --- | --- | --- | --- | --- | --- |
| 语义 recall@5 | 0.675 | 0.675 | 0.675 | 0.675 | 0.675 | **0.700** |
| 语义 MRR@10 | **0.700** | **0.700** | 0.6667 | 0.6967 | **0.700** | **0.705** |
| 语义 best@20 | **0.75** | 0.70 | **0.75** | **0.80** | **0.75** | **0.80** |
| 字面 recall@5 | **1.0** | **1.0** | **1.0** | 0.9 | **1.0** | 0.9 |
| 字面前缀违规 | 0 | 0 | 0 | 0 | 12（RRF 重排） | 12（RRF 重排） |

旧表的 0.700 是未按 project 过滤的基线；过滤掉跨项目候选后，干净基线是 **0.675 / 0.6667 / 0.75**。
`auto` 是生产 contract：17 例按查询特征走 lexical-fill fast path，23 例走 RRF；fast path 保留
lexical 前缀，只用 e5 填空，不跑 cross-encoder，所以字面 recall 1.0、前缀违规 0。RRF+full 的
MRR 也是 0.700，但语义 recall 没变；RRF+sentence 把 recall 抬到 0.700、best@20 0.80，仍低于 0.85。
RRF 的 12 个前缀违规是重排的预期副作用，不能直接作为生产默认。auto + Jina CE 的 MRR 仍是
0.700，但 best@20 从 0.75 降到 0.70，所以 CE 只保留为语义分支的诊断，不作为默认。

强制 lexical-fill + Jina CE 的诊断重跑确认 MRR **0.7167**，但语义 recall **0.675**、best@20 **0.75**、
改写子类 **0.2** 没变。按 clean baseline，**40 例门槛仍是红的**；21 例的 +0.19 recall
没有平移到 40 例的语义 recall。CE 只作为语义分支的候选，不改变 literal fast path。

## 5. 判定与下一步

**B2a 判定：红。** 有真实增量（Jina 双语 +0.1905 recall、+0.1949 MRR），但没有达到
“recall@5 ≥0.50 且 MRR +0.10”的联合门槛。B2 不能转绿，B6 仍不启动。

下一步按证据排：

1. **查询改写，而不是再换 embedding。** 需要能保留技术词的 zh→en 改写（术语表 + LLM
   或可商用翻译服务）；人工翻译的 upper bound 已证明 p05 可到 1、p09 可到 17。
2. **reranker 精度。** 同一批候选，Jina 8/21、bge 6/21（bge 是修正前口径）；差距在排序，
   不在召回。40 例 clean baseline 的 best@20 仍是 0.75 ⇒ 需要的是“把正确答案推进 top-20”
   的能力，不只是把已命中的往前挪。下一步应测更强的多语 reranker，或做 bge+Jina 的
   rank fusion；先在小池上验证，再用 40 例判。
3. **成本。** 本轮 21 例同时跑单语 CE 和双语 CE（top-100、batch 32、CPU）实测约 17 分钟；
   40 例 CE 重跑约 5 分钟。这个量级不是可交互延迟，生产化前必须把候选缩到更小、做缓存或
   换更小的模型。
4. **不要再投入的方向**：PRF、标题加权、字面 bigram、查询前缀重复。这些在本轮都没有
   把 recall@5 推过 0.238；文本清洗只在诊断池里试过，没有形成全量变体，也不作为下一步。
5. **许可证**：Jina reranker v2 是 CC-BY-NC-4.0，只能研究/评估；商用要么换
   permissive 模型，要么买授权。bge-reranker-base 不是本轮的最好结果，但许可证更宽。

## 6. 不能证明什么

- 21 例每例 4.76pp；“0.238 vs 0.190”只多 1 例，差异在噪声量级。只有 0.381（+4 例）
  和 MRR +0.195 才算可读的增量。
- 人工英文翻译是 upper bound，不是可部署方法；Argos 的失败说明“随便找个翻译模型”
  不成立。
- 40 例 CE 的语义指标只代表这一份 11-29 快照和这套候选；不是生产时延/吞吐结论。
- 没有做 bge+Jina 融合、没有做 cross-encoder 全量重排、没有做 LLM 查询改写；
  这些是下一步候选，不是已验证的改进。

## 7. 证据层

- 环境：Python 3.11.16；numpy 2.4.6；onnxruntime 1.32.0；tokenizers 0.23.3。
- 索引：11,116 vectors；generation `7eb60a7889b6629a7cd88cda96b46be9b6c40227a85c52d3c6f81f2f080ae55d`；
  `text_mode=title_repeat_1200`；`max_tokens=256`。
- 模型 sha256：e5 `f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193`；
  bge reranker `dd98f3e67837d23210a6b7550c08cced4f61845b940ac45be3565840a10f3244`；
  Jina `c5220cf8fe023f8aa0ed2a3eb787d4451a7f17cf53f6b787e35718dd4b8815c3`。
- 修正后 Jina CE：单语 `0.2857 / 0.1623 / 0.3810`；双语 `max(zh, en)`
  `0.3810 / 0.2901 / 0.4762`（recall@5 / MRR@10 / best@20）。
- 代码：`tools/spikes/b2a-rerank/probes.py`（基线、PRF、标题、句级、bigram、CE、双语 CE）与
  `tools/spikes/b2a-rerank/cases40.py`（40 例字面回归；RRF / lexical-fill、full / sentence、project 过滤）。
- 回滚：本轮不改生产代码；删除 `tools/spikes/b2a-rerank/` 与本报告即回滚。模型与索引本来就不在仓库。
