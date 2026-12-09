#!/usr/bin/env python3
"""40-case regression check for the sentence-max fill variant.

The point is the contract, not the score: lexical results keep their exact order,
and the semantic channel only fills the remaining slots. The output reports the
literal categories separately so a semantic change cannot hide a literal drop.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import sqlite3
import statistics
import sys
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
from memory_tool import shadow  # noqa: E402
from memory_tool.semantic import load_onnx_encoder  # noqa: E402
from probes import CrossEncoder, load_index, passage_text  # noqa: E402

EVAL = Path.home() / ".local/share/los-memory-shadow/eval"
SEM = {"semantic_paraphrase", "relational_multihop", "cross_tool_continuation", "fact_revision"}
LIT = {"exact_identifier", "chinese_short"}


def expected_ids(case):
    return {str(x["source_id"]) for x in case.get("expected") or []
            if x.get("source_id") and float(x.get("relevance") or 0) >= 2}


def recall(ids, exp, k=5):
    return len(set(ids[:k]) & exp) / len(exp) if exp else 0.0


def rank(ids, exp, k):
    return next((i for i, sid in enumerate(ids[:k], 1) if sid in exp), None)


def rrf(lists, k=60, limit=20):
    """Reciprocal Rank Fusion (Cormack et al., SIGIR 2009)."""
    scores = defaultdict(float)
    for ranked in lists:
        for rank, sid in enumerate(ranked, 1):
            scores[sid] += 1.0 / (k + rank)
    return [sid for sid, _ in sorted(scores.items(), key=lambda item: -item[1])[:limit]]


def main() -> int:
    ap = argparse.ArgumentParser(description="B2a 40-case hybrid regression")
    ap.add_argument("--db", default=str(EVAL / "snap-live.sqlite3"))
    ap.add_argument("--cases", default=str(EVAL / "cases.jsonl"))
    ap.add_argument("--model-dir", default="/tmp/b2models/e5")
    ap.add_argument("--sentence-cache", default="/tmp/b2a_sentence_vecs.npz")
    ap.add_argument("--index", default="/tmp/b2index-live-256.sqlite3")
    ap.add_argument("--reranker", default="",
                    help="optional cross-encoder; default is sentence max")
    ap.add_argument("--topk", type=int, default=100)
    ap.add_argument("--fusion", choices=("rrf", "lexical-fill"), default="rrf")
    ap.add_argument("--semantic", choices=("full", "sentence"), default="full")
    ap.add_argument("--limit", type=int, default=0, help="first N cases only (smoke test)")
    args = ap.parse_args()

    cases_path = Path(args.cases)
    if not cases_path.is_file():
        print(f"cannot judge: cases missing {cases_path}", file=sys.stderr)
        return 2
    cases = [json.loads(line) for line in cases_path.open() if line.strip()]
    if args.limit:
        cases = cases[:args.limit]
    encoder = load_onnx_encoder(args.model_dir)
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    ce = None
    offsets = vectors = None
    ids_all = mat_all = None
    if args.semantic == "full" or args.reranker:
        ids_all, mat_all = load_index(Path(args.index))
    if args.reranker:
        texts = passage_text(conn, ids_all)
        ce = CrossEncoder(args.reranker, max_len=256)
    elif args.semantic == "sentence":
        cache = Path(args.sentence_cache)
        if not cache.is_file():
            print(f"cannot judge: sentence cache missing {cache}; run probes.py first",
                  file=sys.stderr)
            return 2
        z = np.load(cache, allow_pickle=True)
        ids_all = [str(x) for x in z["ids"]]
        offsets = z["offsets"]
        vectors = z["vectors"]
    rows = []
    for case in cases:
        query = str(case.get("query") or "")
        scope = case.get("scope") or {}
        project = scope.get("project")
        space = str(scope.get("space") or "default")
        lexical, _ = shadow.search_detailed(conn, query, limit=50, project=project)
        lex_ids = [x["source_id"] for x in lexical]
        allowed = None
        if project:
            allowed = {row["source_id"] for row in conn.execute(
                "SELECT source_id FROM record_facets WHERE space=? AND project=?",
                (space, project))}
        qv = np.asarray(encoder.encode_query(query), dtype=np.float32)
        if args.reranker:
            ranked = [(sid, float(mat_all[i] @ qv)) for i, sid in enumerate(ids_all)
                      if allowed is None or sid in allowed]
            candidates = [sid for sid, _ in sorted(ranked, key=lambda x: -x[1])[:args.topk]]
            scores = ce.score(query, [texts[sid] for sid in candidates])
            sem_ids = [candidates[i] for i in np.argsort(-scores)][:50]
        elif args.semantic == "full":
            ranked = [(sid, float(mat_all[i] @ qv)) for i, sid in enumerate(ids_all)
                      if allowed is None or sid in allowed]
            sem_ids = [sid for sid, _ in sorted(ranked, key=lambda x: -x[1])[:50]]
        else:
            scores = vectors @ qv
            rec = {sid: float(scores[offsets[i]:offsets[i + 1]].max())
                   for i, sid in enumerate(ids_all)
                   if allowed is None or sid in allowed}
            sem_ids = [sid for sid in sorted(rec, key=lambda s: -rec[s])[:50]]
        if args.fusion == "rrf":
            hybrid = rrf([lex_ids, sem_ids], limit=20)
        else:
            hybrid = list(lex_ids)
            seen = set(hybrid)
            for sid in sem_ids:
                if len(hybrid) >= 20:
                    break
                if sid not in seen:
                    hybrid.append(sid)
                    seen.add(sid)
        exp = expected_ids(case)
        rows.append({
            "id": case["id"], "category": case["category"], "expected": len(exp),
            "lex_ids": lex_ids, "hy_ids": hybrid,
            "lex_r5": recall(lex_ids, exp), "hy_r5": recall(hybrid, exp),
            "hy_rank": rank(hybrid, exp, 10), "hy_b20": rank(hybrid, exp, 20) is not None,
        })

    conn.close()

    def agg(pred):
        selected = [r for r in rows if pred(r["category"]) and r["expected"]]
        if not selected:
            return {"cases": 0}
        return {"cases": len(selected),
                "lex_r5": round(statistics.mean(r["lex_r5"] for r in selected), 4),
                "hy_r5": round(statistics.mean(r["hy_r5"] for r in selected), 4)}

    cats = {c: agg(lambda x, c=c: x == c) for c in sorted({r["category"] for r in rows})}
    sem = [r for r in rows if r["category"] in SEM and r["expected"]]
    mrr = sum(1 / r["hy_rank"] for r in sem if r["hy_rank"]) / len(sem) if sem else 0.0
    b20 = sum(1 for r in sem if r["hy_b20"]) / len(sem) if sem else 0.0
    lit = agg(lambda c: c in LIT)
    violations = [r["id"] for r in rows
                  if r["hy_ids"][:min(len(r["lex_ids"]), 20)] != r["lex_ids"][:min(len(r["lex_ids"]), 20)]]
    print(json.dumps({
        "categories": cats,
        "fusion": args.fusion,
        "semantic": args.semantic,
        "semantic_r5": agg(lambda c: c in SEM).get("hy_r5", 0.0),
        "semantic_mrr": round(mrr, 4),
        "semantic_best20": round(b20, 4),
        "literal": lit,
        "literal_regression": lit["hy_r5"] < lit["lex_r5"],
        "prefix_violations": violations,
    }, ensure_ascii=False, indent=2))
    if args.fusion == "rrf":
        # RRF intentionally reorders the lexical prefix; the literal recall
        # floor still has to hold.  Prefix identity is a separate production
        # contract (literal fast path), not an RRF invariant.
        return 0 if lit["hy_r5"] >= lit["lex_r5"] else 1
    return 0 if not violations and lit["hy_r5"] >= lit["lex_r5"] else 1


if __name__ == "__main__":
    sys.exit(main())
