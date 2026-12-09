# B2a rerank / query-expansion / text-construction spike

Read-only experiments for the 21 hand-written paraphrase probes and the frozen
11,116-record snapshot. The probes, the snapshot, and the English translations
are private and live under `~/.local/share/los-memory-shadow/eval`; none of them
belong in this repository.

## What is here

| file | purpose |
| --- | --- |
| `probes.py` | baseline + top-k ceiling, PRF, title fusion, sentence max, CJK bigram IDF, cross-encoder, bilingual cross-encoder |
| `cases40.py` | 40-case hybrid regression: lexical order preserved, semantic fill only |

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

# 40-case regression (fast; uses the sentence cache written by probes.py)
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py

# 40-case with the cross-encoder filling semantic slots (~20 s/case)
/tmp/b2env/bin/python tools/spikes/b2a-rerank/cases40.py \
  --reranker /tmp/b2models/jina-reranker
```

## What the spike established

- The e5 first stage puts only 8/21 expected records in the top 20; three
  records (p02, p05, p09) are outside the top 1,000. A reranker cannot recover
  candidates that are never retrieved.
- Query-side PRF and title fusion did not improve recall@5. CJK bigram IDF alone
  was worse than e5 (0.143 recall@5).
- Sentence-level max similarity and a bge cross-encoder both reached 0.238
  recall@5, up from 0.190 but far from the 0.50 target.
- A bilingual (zh + en) candidate union plus the Jina reranker reached 0.381
  recall@5 and 0.210 MRR@10: a real gain, still below 0.50. The English queries
  were manual upper-bound inputs; the offline Argos zh→en model was too weak on
  technical terms to be a deployable substitute.
- The lexical prefix stayed byte-identical in the 40-case check, and literal
  recall@5 was unchanged at 0.9.

The full table, case-level ranks, and the reasons the remaining gap is a
reranker/query-rewrite problem rather than a bigger embedding model are in
`docs/reports/2026-12-09-b2a-rerank-query-expansion.md`.
