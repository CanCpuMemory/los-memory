# B2a rerank / query-expansion / text-construction spike

Read-only experiments for the 21 hand-written paraphrase probes and the frozen
11,116-record snapshot. The probes, the snapshot, and the English translations
are private and live under `~/.local/share/los-memory-shadow/eval`; none of them
belong in this repository.

## What is here

| file | purpose |
| --- | --- |
| `probes.py` | baseline + top-k ceiling, PRF, title fusion, sentence max, CJK bigram IDF, cross-encoder, bilingual cross-encoder |
| `cases40.py` | 40-case hybrid regression: RRF or lexical-fill; semantic `full` or `sentence`; project-scoped candidates |

## Models

The spike uses ONNX models outside the repo:

| role | model | sha256 |
| --- | --- | --- |
| first stage | Xenova `multilingual-e5-small` int8 | `f80102d3…c193` |
| reranker A | Xenova `bge-reranker-base` int8 | `dd98f3e6…3244` |
| reranker B | `jinaai/jina-reranker-v2-base-multilingual` int8 | `c5220cf8…15c3` |

`probes.py` expects `model_quantized.onnx`, `tokenizer.json`, and `config.json`
in each directory. Install `numpy`, `onnxruntime`, and `tokenizers` in a separate
venv; the repo itself keeps zero runtime dependencies.

## Reproduce the headline numbers

```bash
# one-time: build the 256-token index on the frozen snapshot (~3.5 min)
/tmp/b2env/bin/python scripts/build-semantic-index.py \
  --db ~/.local/share/los-memory-shadow/eval/snap-live.sqlite3 \
  --out /tmp/b2index-live-256.sqlite3 --model-dir /tmp/b2models/e5

# baseline, ceiling, PRF, title, sentence, bigram (fast)
/tmp/b2env/bin/python tools/spikes/b2a-rerank/probes.py

# add a cross-encoder rerank of the e5 top-300
/tmp/b2env/bin/python tools/spikes/b2a-rerank/probes.py \
  --reranker /tmp/b2models/reranker

# bilingual union: needs a private translations.json {case_id: english_query}
/tmp/b2env/bin/python tools/spikes/b2a-rerank/probes.py \
  --reranker /tmp/b2models/jina-reranker --translations /tmp/b2a-translations.json

# 40-case contract run (default): literal queries keep lexical-fill;
# semantic queries use RRF.  topk=100, unlike the old 300.
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py \
  --fusion auto --semantic full

# force pure lexical-fill (prefix-preserving diagnostic)
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py \
  --fusion lexical-fill --semantic full

# force RRF everywhere (diagnostic; not the production contract)
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py \
  --fusion rrf --semantic full

# 40-case with the cross-encoder on the semantic branch
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py \
  --fusion auto --reranker /tmp/b2models/jina-reranker
```

## Clean baseline after the evaluation fixes

The first version of these scripts had four evaluation defects: the XLM-R
pad id was hard-coded to 0 (Jina's config says 1), `--topk` defaulted to 300
while the report used 100, the bilingual CE scored only the Chinese query,
and the 40-case semantic path ignored `scope.project`. The scripts now read
`pad_token_id` from `config.json`, default to topk 100, score bilingual CE as
`max(zh, en)`, filter 40-case candidates through `record_facets`, and expose
`--fusion auto|rrf|lexical-fill` / `--semantic full|sentence`; `auto` is the contract default.

Measured after those fixes on the same frozen snapshot and 256-token index:

| 21-case probe | recall@5 | MRR@10 | best@20 |
| --- | --- | --- | --- |
| e5 baseline (unchanged) | 0.1905 | 0.0952 | 0.3810 |

| 40-case run | semantic r@5 | semantic MRR | semantic best@20 | literal r@5 | prefix violations |
| --- | --- | --- | --- | --- | --- |
| auto + full (17 fast / 23 RRF) | 0.675 | 0.700 | 0.75 | 1.0 | 0 |
| auto + Jina CE (semantic branch) | 0.675 | 0.700 | 0.70 | 1.0 | 0 |
| lexical-fill + full | 0.675 | 0.6667 | 0.75 | 1.0 | 0 |
| lexical-fill + sentence | 0.675 | 0.6967 | 0.80 | 0.9 | 0 |
| lexical-fill + Jina CE | 0.675 | 0.7167 | 0.75 | 1.0 | 0 |
| RRF + full | 0.675 | 0.700 | 0.75 | 1.0 | 12 |
| RRF + sentence | 0.700 | 0.705 | 0.80 | 0.9 | 12 |

`auto` is the production contract: `is_literal_query()` routes paths,
extensions, underscored/hex identifiers, digit-bearing tokens, acronyms and
short CJK terms to the lexical-fill fast path; all other queries use RRF. The
rule is query-feature based, not category based, so the eval labels cannot
decide routing. The fast path keeps the lexical prefix byte-identical and uses
only the cheap e5 channel to fill empty slots; it does not run the
cross-encoder. The 17 fast-path cases have zero prefix violations; the 23 RRF
cases may reorder and are reported separately. Forced RRF rows are diagnostics,
not the production contract. On the semantic branch, Jina CE keeps MRR 0.700
but lowers best@20 from 0.75 to 0.70, so CE is not the default. The forced
lexical-fill + CE diagnostic confirms MRR 0.7167 but semantic recall@5 stays
0.675 and best@20 stays 0.75; the 40-case gate remains red (recall@5 and
best@20 below 0.70 / 0.85; paraphrase subclass 0.2).

## What the spike established

- The e5 first stage puts only 8/21 expected records in the top 20; three
  records (p02, p05, p09) are outside the top 1,000. A reranker cannot recover
  candidates that are never retrieved.
- Query-side PRF and title fusion did not improve recall@5. CJK bigram IDF alone
  was worse than e5 (0.143 recall@5).
- Sentence-level max similarity reached 0.238 recall@5, up from 0.190 but far
  from the 0.50 target. The earlier bge cross-encoder number is not quoted here:
  it used the same wrong pad id and has not been recomputed.
- A bilingual (zh + en) candidate union plus the corrected Jina reranker reached
  0.381 recall@5, 0.290 MRR@10 and 0.476 best@20: a real gain, still below 0.50.
  The English queries were manual upper-bound inputs; the offline Argos zh→en
  model was too weak on technical terms to be a deployable substitute.
- The `auto` fast path kept the lexical prefix byte-identical in the 40-case
  check, with literal recall@5 1.0; RRF was confined to the semantic branch.

The full table, case-level ranks, and the reasons the remaining gap is a
reranker/query-rewrite problem rather than a bigger embedding model are in
`docs/reports/2026-12-09-b2a-rerank-query-expansion.md`.
