# B2 步2 · 混合检索在现网 11k 语料上的实测：召回变好，但 MRR/best@20 门槛**没有通过**（2026-11-29）

> 归属：`docs/design/nowledge-replacement-batches.md` B2 的第二步证据面。
> 只读实验：模型/依赖/索引都在 `/tmp`（`/tmp/b2env`、`/tmp/b2models/e5`、`/tmp/b2index-*.sqlite3`），
> 不进仓库；私有用例只出现聚合指标与 case id。语料快照在
> `~/.local/share/los-memory-shadow/eval/snap-live.sqlite3`（747 MB，不进仓库）。

## 0. 结论

1. **生产编码器此前跑不起来**：`load_onnx_encoder` 只开了 truncation、没开 padding，`encode_batch`
   返回不等长 id 列表，ONNX 直接报 `Could not create tensor from given input list`；池化还是纯 Python
   双重循环（11k 条要小时级）。本次修掉：padding + numpy 池化 + 32 条/批 + 截断可配。
2. **索引 generation 漏了截断参数**：256 与 512 token 建出的两个索引 generation **完全相同**，
   消费者无法区分。已把 `max_tokens` 纳入 `compute_generation`/manifest，并加回归测试。
3. **现网 11k 语料上，混合检索把 40 例的语义类 recall@5 从 0.60 提到 0.70（+0.10）、中文短词
   0.80→1.00，且字面类不退化**；但 **MRR@10 0.679、best@20 0.75**，低于 B2 的 0.70 / 0.85 门槛。
4. **扩到 21 例改写探针后，5 例时的"改写 0.40"不成立**：hybrid 改写 recall@5 只有 **0.190**、
   MRR 0.095、best@20 0.381（256 索引；512 更差）。e5-small 在当前 11k 语料上不能承担改写召回。
5. **换 e5-base 也没有救回来**：同一 21 例探针 0.048 / 0.053 / 0.190，比 e5-small 更差；
   索引时间 8m12。瓶颈不是模型容量（见 §6）。
5. **选型时的 0.746 / 0.90 不能外推到现网**：那是 2,676 条语料上的 embedding-only 结果；
   同一批 case 在 11k 语料上 semantic-only 只有 **MRR 0.595 / best@20 0.75**。B2 仍是**红**，B6 不能据此启动。

## 1. 方法与语料

| 项 | 值 |
| --- | --- |
| 用例 | `~/.local/share/los-memory-shadow/eval/cases.jsonl`（40 例；relevance≥2 的期望 id 共 37 个，现场 11,116 条 active 中全部存在） |
| 现网快照 | 2026-11-29 20:17 从 M3 `.backup` 出的 torn-free 副本，11,116 active |
| 2k 对照快照 | 由 `eval/records.jsonl`（2,048 条）重建的 `snap.sqlite3`，仅用于与选型实验对照；45 个期望 id 全在 |
| 模型 | Xenova `multilingual-e5-small` int8，`model_quantized.onnx` 113 MB，sha256 `f80102d3…c193` |
| 运行时 | Python 3.11 / onnxruntime 1.32.0 / tokenizers 0.23.3 / numpy 2.4.6（`/tmp/b2env`） |
| 索引 | 一条 active 记录一条向量；文本 `title×2 + body[:1200]`；`query: ` 前缀；截断 256（默认）与 512 各建一份 |
| 指标 | recall@5 按 relevance≥2 的期望集合覆盖率；语义类 MRR@10 / best@20；字面类做"不退化"控制；hybrid 的前缀必须与 literal 结果逐 id 相同 |

复跑：

```bash
/tmp/b2env/bin/python scripts/build-semantic-index.py \
  --db ~/.local/share/los-memory-shadow/eval/snap-live.sqlite3 \
  --out /tmp/b2index-live-256.sqlite3 --model-dir /tmp/b2models/e5
/tmp/b2env/bin/python scripts/eval_hybrid_b2.py \
  --index /tmp/b2index-live-256.sqlite3 --model-dir /tmp/b2models/e5 --json
```

## 2. 结果（现网 11k，hybrid = 字面原序 + 语义填空）

### 2.1 截断 512（生产代码原默认）

| 类目 | cases | lex recall@5 | hyb recall@5 | Δ |
| --- | --- | --- | --- | --- |
| semantic_paraphrase | 5 | 0.000 | **0.400** | +0.400 |
| relational_multihop | 5 | 0.400 | 0.400 | 0 |
| fact_revision | 5 | 1.000 | 1.000 | 0 |
| cross_tool_continuation | 5 | 1.000 | 1.000 | 0 |
| chinese_short | 5 | 0.800 | **1.000** | +0.200 |
| exact_identifier | 5 | 1.000 | 1.000 | 0 |
| project_isolation | 5 | 1.000 | 1.000 | 0 |
| 语义类合计 | 20 | 0.600 | **0.700** | +0.100 |
| 字面类合计 | 10 | 0.900 | **1.000** | +0.100 |

`semantic available 40/40`；字面前缀逐 id 一致（0 violations）；p50 字面 19.07 ms / hybrid 168.47 ms；
进程 peak RSS 740.7 MiB。**语义门槛 MRR@10 0.6792、best@20 0.75 ⇒ 不通过（目标 0.70 / 0.85）。**

### 2.2 截断 256（选型实验的配置）

| 截断 | hybrid 语义 recall@5 | hybrid MRR@10 | hybrid best@20 | semantic-only recall@5 | semantic-only MRR@10 | semantic-only best@20 |
| --- | --- | --- | --- | --- | --- | --- |
| 11k @512 | 0.700 | 0.679 | 0.750 | 0.600 | 0.595 | 0.750 |
| 11k @256 | 0.675 | 0.667 | 0.750 | 0.625 | 0.625 | 0.750 |
| 2k @512 | — | — | — | 0.725 | 0.650 | 0.900 |
| 2k @256（选型报告） | — | — | — | 0.667 | **0.746** | 0.900 |

- 截断是**调参**，不是门槛失败的原因：两种截断在 11k 上都过不了 MRR/best@20。
- 512 在现网略好（paraphrase 0.4 vs 0.2，hybrid MRR +0.012）；256 在 2k 选型上 MRR 更高。
  默认暂保留 256（与 B2 设计记录的选型配置一致），把 512 记为**待调参**，不静默改设计。

### 2.3 为什么"选型 0.746"没有外推

同一批 case、同一个模型，2k → 11k 后 semantic-only MRR 0.746 → 0.595、best@20 0.9 → 0.75。
候选从 2,048 条涨到 11,116 条（B0 之后又导入了 DSH 五轨语料），近邻密度上升，排名被推后。
**B2 的门槛必须在生产语料上判**，不能用选型快照结项——这就是 B0 报告里"必须报绝对值"那条纪律的第二次应验。

## 3. 本轮修掉的生产侧缺陷（不是实验脚手架）

| 缺陷 | 症状 | 修法 | 回归 |
| --- | --- | --- | --- |
| 编码批没有 padding | 任意两条不同长度文本同批 ⇒ `RuntimeError: Could not create tensor` | `tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")` | `test_varying_length_texts_encode_in_one_batch`（有模型时跑，否则 skip） |
| 池化是纯 Python 双循环 | 11k 索引构建不可用（小时级） | numpy mean-pool + L2，与选型脚本一致 | 同上；构建 11k 从不可用降到 3m24s（256）/11m23s（512） |
| 无分批 | 一次编码 11k 条，内存与 padding 都会爆炸 | 32 条/批 | `encode_passages` 逐批 |
| generation 漏截断 | 256/512 两个索引 generation 相同 | `compute_generation(..., max_tokens)` + manifest 字段 | `test_truncation_is_part_of_the_generation` 等 3 例 |
| 截断硬编码 512 | 与选型报告（256）不一致，无人知道 | `LOS_MEMORY_SEMANTIC_MAX_TOKENS`（默认 256） | 构建脚本把 max_tokens 写进 manifest |

## 4. 判定与下一步

**B2 状态：未通过（红），且扩探针后更差。** 40 例上 hybrid 有增量（改写 +0.4、中文短词 +0.2、
语义总体 +0.1，字面不退化），但 21 例改写探针上绝对 recall@5 只有 **0.190**（见 §6），
离 0.8 的改写门槛很远；MRR/best@20 也不达标。**不能用"比 FTS 高 10pp"的 OR 条款把它读成通过**——
FTS 对改写本来就是 0，+19pp 只是从 0 到 0.19。

下一步按边际收益排：

1. ~~扩改写探针到 ≥20 例~~ **已做（见 §6）：21 例，hybrid recall@5 0.190、MRR 0.095、best@20 0.381。**
   扩探针没有救回 B2，反而把 5 例时的 0.4 打回 0.19。
2. **融合策略**：当前不变式是"字面结果原序、语义只填空位"；语义类 MRR 被这个结构封顶。
   可选：同意语义在同分/无字面时重排、或对 top-k 做 cross-encoder 重排（模型更大，需另测）。
3. **截断与文本构造**：512 略好，值得在扩探针后 A/B；不要现在改默认。
4. **换更大模型**（e5-base / bge-m3）：成本与时延另测，不能只在 2k 上比。
5. **B6 不启动**：读切换需要 B2 绿；当前只在字面路径上有证据（B0 的 0.771 是 2.8k 语料）。

## 5. 21 例改写探针（2026-11-29 追加）

原 5 例改写在现网 11k 上是 2/5（0.4），但 5 例每格 20pp，B2 报告 §7 明确要求扩到 ≥20 再判。
本轮写了 **21 例**人工改写探针（私有文件 `~/.local/share/los-memory-shadow/eval/paraphrase-probes.jsonl`，
不进仓库；只出现 case id 与聚合值），规则：

- 每条 query 是某条 active 记录的口语改写；
- 查询**不是**期望记录正文的子串；
- 字面检索 top-20 **不命中**期望记录（否则测的是 FTS，不是语义）；
- 期望 id 全部 active。

校验器：`python3 scripts/validate_paraphrase_probes.py` → `cases=21 valid=21 problems=0`。

| 索引 | 改写 recall@5 | MRR@10 | best@20 |
| --- | --- | --- | --- |
| 11k @256 | **0.190**（4/21） | 0.095 | 0.381 |
| 11k @512 | 0.095（2/21） | 0.101 | 0.286 |

**结论**：
- 5 例时的 0.4 是**乐观值**（且不可判）；21 例把绝对改写召回拉到 **0.19**，即使把探针写作风格
  的偏差算进去，也离 0.8 很远。e5-small 在当前 11k 语料上**不能承担改写召回**。
- 命中的 4 条（p06 构建观测、p07 执行状态、p08 跨域吞吐、p16 SSH 别名）都是"标题即概念"的记录；
  失败的 p02（浏览器打开 OS）、p03（批量商品无 SKU 图）、p13（菜谱表单必填）都是人类能直接想到的
  具体改写 —— 不是刻意刁难。
- 512 比 256 更差（0.095 vs 0.190），与 40 例上的小幅优势相反；**截断不是主要矛盾**，
  探针规模/语料规模才是。

## 6. 对照：换更大模型（e5-base，2026-11-29）

"改写不行就换大模型"是本轮要证的第一个反例。同一批 21 例探针、同一 11k 语料、
同一编码规则（title×2 + body[:1200]、256 token），只把 e5-small 换成
`multilingual-e5-base`（int8，278 MB，dim 768，sha256 `df7a9a29…fac94`）：

| 模型 | 21 例改写 recall@5 | MRR@10 | best@20 | 40 例 hybrid 语义 recall@5 | 40 例 MRR/best@20 |
| --- | --- | --- | --- | --- | --- |
| e5-small（118 MB，384） | **0.190** | **0.095** | **0.381** | 0.675 | 0.667 / 0.75 |
| e5-base（278 MB，768） | 0.048 | 0.053 | 0.190 | 0.675 | 0.667 / 0.70 |

- **更大的 e5 没有变好，改写探针上反而更差**（1/21 vs 4/21）；40 例上语义 recall 持平、
  best@20 更低、字面 recall 从 1.0 掉到 0.9（混合路径没有改写完成）。
- 索引构建也从 3m24 涨到 **8m12**。所以"参数翻倍"既不是质量杠杆，也不是免费。
- 这不是"e5-base 实现有问题"：同一编码器、同一 padding/池化/分批修复、同一探针；
  换模型是唯一变量。它说明当前瓶颈不是模型容量，而是**检索形态/语料形态**
  （长中文日志、标题即概念、抽象问句），需要的是重排、查询扩展或不同的文本构造，
  不是再下载 e5-large/bge-m3。
- 未测：e5-large / bge-m3 / cross-encoder 重排；在拿到"重排/查询扩展有效"的证据之前，
  不建议再为参数量付费。

## 7. 不能证明什么

- 5 个改写 case 每格 20pp，"改写 0.4" 与 "0.2" 的差异不足以下结论；只能说明量级方向。
- 2k 快照是从 `records.jsonl` 重建的，不是原始的 2,676 条快照；2k 数字只用于对照，不用于结项。
- RSS 读数跨运行有波动（740.7 / 835.8 MiB），单次峰值不足以单独触发/排除 800 MiB 重判线；
  以扩探针后的稳定测量为准。
- 没有做中文分词、BM25、cross-encoder 或查询扩展；这些是候选，不是已验证的改进。
