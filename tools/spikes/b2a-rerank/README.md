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

# 40-case regression: RRF over lexical + full-record vectors (default;
# topk=100, unlike the old 300 that made the report irreproducible)
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py \
  --fusion rrf --semantic full

# literal-prefix-preserving variant (the pre-RRF contract)
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py \
  --fusion lexical-fill --semantic full

# sentence-level semantic channel (uses the cache written by probes.py)
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py \
  --fusion rrf --semantic sentence

# 40-case with the cross-encoder filling semantic slots (~20 s/case)
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py \
  --reranker /tmp/b2models/jina-reranker
```

## Clean baseline after the evaluation fixes

The first version of these scripts had four evaluation defects: the XLM-R
pad id was hard-coded to 0 (Jina's config says 1), `--topk` defaulted to 300
while the report used 100, the bilingual CE scored only the Chinese query,
and the 40-case semantic path ignored `scope.project`. The scripts now read
`pad_token_id` from `config.json`, default to topk 100, score bilingual CE as
`max(zh, en)`, filter 40-case candidates through `record_facets`, and expose
`--fusion rrf|lexical-fill` / `--semantic full|sentence`.

Measured after those fixes on the same frozen snapshot and 256-token index:

| 21-case probe | recall@5 | MRR@10 | best@20 |
| --- | --- | --- | --- |
| e5 baseline (unchanged) | 0.1905 | 0.0952 | 0.3810 |

| 40-case run | semantic r@5 | semantic MRR | semantic best@20 | literal r@5 | prefix violations |
| --- | --- | --- | --- | --- | --- |
| lexical-fill + full | 0.675 | 0.6667 | 0.75 | 1.0 | 0 |
| lexical-fill + sentence | 0.675 | 0.6967 | 0.80 | 0.9 | 0 |
| lexical-fill + Jina CE | 0.675 | 0.7167 | 0.75 | 1.0 | 0 |
| RRF + full | 0.675 | 0.700 | 0.75 | 1.0 | 12 |
| RRF + sentence | 0.700 | 0.705 | 0.80 | 0.9 | 12 |

The RRF rows deliberately reorder the lexical top-20, so the 12 prefix
violations are not a bug in the fusion; they are the reason a production
literal fast path (or `lexical-fill`) is still required. RRF still exits 1 if
literal recall drops below lexical. Category movement with RRF+full:
Chinese short 0.8 -> 1.0, relational multihop 0.4 -> 0.5, semantic paraphrase
0.0 -> 0.2. The 40-case Jina CE rerun confirms MRR 0.7167 but semantic recall@5
stays 0.675 and best@20 stays 0.75, so the 40-case gate remains red
(recall@5 and best@20 below 0.70 / 0.85; paraphrase subclass 0.2).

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
- The lexical prefix stayed byte-identical in the 40-case check, and literal
  recall@5 was unchanged at 0.9.

The full table, case-level ranks, and the reasons the remaining gap is a
reranker/query-rewrite problem rather than a bigger embedding model are in
`docs/reports/2026-12-09-b2a-rerank-query-expansion.md`.
