#!/usr/bin/env python3
"""B2 step 2 evaluation: lexical vs hybrid (FTS first, semantic fills) on the frozen cases.

Why this exists: the model-selection spike measured *embeddings alone*; the B2 design
says the missing proof is the **fusion** — the semantic path must fill what literal
search misses without degrading literal queries. `memory_tool.semantic.search_hybrid`
implements that rule structurally (lexical results keep their order; semantic only
fills remaining slots), so this script checks it on the same 40 cases and reports the
per-category delta, the semantic MRR/best-rank gate, and whether the literal prefix is
byte-identical.

Exit codes (three-state, like the rest of the repo):
    0  ran; no literal regression and no structural violation
    1  a real defect: literal recall dropped or the hybrid prefix reordered lexical hits
    2  cannot judge: model/deps/index/db/cases missing (never folded into 0 or 1)

Read-only on both the shadow snapshot and the index.
"""
from __future__ import annotations

import argparse
import json
import os
import resource
import sqlite3
import statistics
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from memory_tool import shadow  # noqa: E402
from memory_tool.semantic import (  # noqa: E402
    SemanticUnavailable,
    VectorIndex,
    load_onnx_encoder,
    search_hybrid,
)

EVAL_DIR = Path.home() / ".local/share/los-memory-shadow/eval"
DEFAULT_CASES = EVAL_DIR / "cases.jsonl"
DEFAULT_DB = EVAL_DIR / "snap-live.sqlite3"

SEMANTIC_CATS = {"semantic_paraphrase", "relational_multihop",
                 "cross_tool_continuation", "fact_revision"}
LITERAL_CATS = {"exact_identifier", "chinese_short"}


def expected_ids(case: dict) -> set[str]:
    return {
        str(item.get("source_id"))
        for item in case.get("expected") or []
        if item.get("source_id") and float(item.get("relevance") or 0) >= 2
    }


def recall_at(ids: list[str], expected: set[str], k: int) -> float:
    if not expected:
        return 0.0
    return len(set(ids[:k]) & expected) / len(expected)


def first_rank(ids: list[str], expected: set[str], k: int) -> int | None:
    for index, source_id in enumerate(ids[:k], start=1):
        if source_id in expected:
            return index
    return None


def run(args: argparse.Namespace) -> int:
    cases_path = Path(os.path.expanduser(args.cases))
    db_path = Path(os.path.expanduser(args.db))
    index_path = Path(os.path.expanduser(args.index)) if args.index else None
    model_dir = Path(os.path.expanduser(args.model_dir)) if args.model_dir else None
    if not cases_path.is_file():
        print(f"cannot judge: cases missing {cases_path}", file=sys.stderr)
        return 2
    if not db_path.is_file():
        print(f"cannot judge: shadow snapshot missing {db_path}", file=sys.stderr)
        return 2
    if index_path is None or not index_path.is_file():
        print("cannot judge: semantic index missing (--index)", file=sys.stderr)
        return 2
    if model_dir is None or not model_dir.is_dir():
        print("cannot judge: model dir missing (--model-dir)", file=sys.stderr)
        return 2
    try:
        encoder = load_onnx_encoder(str(model_dir))
        index = VectorIndex.open(str(index_path))
    except SemanticUnavailable as exc:
        print(f"cannot judge: {exc.reason}: {exc}", file=sys.stderr)
        return 2

    cases = [json.loads(line) for line in cases_path.open(encoding="utf-8") if line.strip()]
    if args.category:
        cases = [case for case in cases if case.get("category") in args.category]
    if not cases:
        print("cannot judge: no cases selected", file=sys.stderr)
        return 2

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows: list[dict] = []
    semantic_meta: dict[str, int] = {}
    unavailable_reasons: dict[str, int] = {}
    literal_violations: list[dict] = []
    lexical_ms: list[float] = []
    hybrid_ms: list[float] = []
    try:
        for case in cases:
            query = str(case.get("query") or "")
            project = (case.get("scope") or {}).get("project")
            started = time.perf_counter()
            lexical, _ = shadow.search_detailed(
                conn, query, limit=args.limit, project=project)
            lexical_ms.append((time.perf_counter() - started) * 1000)
            lexical_ids = [item["source_id"] for item in lexical]

            started = time.perf_counter()
            hybrid, meta = search_hybrid(
                conn, query, limit=args.limit, project=project,
                index_path=str(index_path), model_dir=str(model_dir), encoder=encoder,
            )
            hybrid_ms.append((time.perf_counter() - started) * 1000)
            hybrid_ids = [item["source_id"] for item in hybrid]
            sem = (meta or {}).get("semantic") or {}
            if sem.get("available"):
                semantic_meta["available"] = semantic_meta.get("available", 0) + 1
            else:
                reason = str(sem.get("reason") or "unknown")
                unavailable_reasons[reason] = unavailable_reasons.get(reason, 0) + 1
            if hybrid_ids[:len(lexical_ids)] != lexical_ids:
                literal_violations.append({
                    "case": case.get("id"),
                    "lexical": lexical_ids,
                    "hybrid_prefix": hybrid_ids[:len(lexical_ids)],
                })
            expected = expected_ids(case)
            rows.append({
                "id": case.get("id"),
                "category": case.get("category"),
                "expected": len(expected),
                "lexical_ids": lexical_ids,
                "hybrid_ids": hybrid_ids,
                "lexical_recall": recall_at(lexical_ids, expected, 5),
                "hybrid_recall": recall_at(hybrid_ids, expected, 5),
                "lexical_rank": first_rank(lexical_ids, expected, 10),
                "hybrid_rank": first_rank(hybrid_ids, expected, 10),
                "hybrid_best20": first_rank(hybrid_ids, expected, 20) is not None,
                "semantic_filled": sem.get("filled"),
            })
    finally:
        conn.close()

    def aggregate(predicate) -> dict:
        selected = [row for row in rows if predicate(row["category"]) and row["expected"]]
        if not selected:
            return {"cases": 0}
        return {
            "cases": len(selected),
            "expected": sum(row["expected"] for row in selected),
            "lexical_recall@5": round(statistics.mean(row["lexical_recall"] for row in selected), 4),
            "hybrid_recall@5": round(statistics.mean(row["hybrid_recall"] for row in selected), 4),
        }

    categories = {}
    for name in sorted({row["category"] for row in rows if row["category"]}):
        categories[name] = aggregate(lambda cat, name=name: cat == name)
    semantic = aggregate(lambda cat: cat in SEMANTIC_CATS)
    literal = aggregate(lambda cat: cat in LITERAL_CATS)

    semantic_rows = [row for row in rows if row["category"] in SEMANTIC_CATS and row["expected"]]
    ranks = [row["hybrid_rank"] for row in semantic_rows if row["hybrid_rank"]]
    mrr = (sum(1.0 / rank for rank in ranks) / len(semantic_rows)) if semantic_rows else 0.0
    best20 = (sum(1 for row in semantic_rows if row["hybrid_best20"]) / len(semantic_rows)) if semantic_rows else 0.0
    literal_regression = bool(literal.get("cases")) and \
        literal["hybrid_recall@5"] < literal["lexical_recall@5"]

    payload = {
        "ok": True,
        "schema": 1,
        "cases": len(rows),
        "limit": args.limit,
        "db": str(db_path),
        "index": str(index_path),
        "index_generation": index.manifest.get("generation"),
        "model": encoder.name,
        "semantic": {
            "available": semantic_meta.get("available", 0),
            "unavailable": sum(unavailable_reasons.values()),
            "reasons": unavailable_reasons,
        },
        "categories": categories,
        "semantic_overall": semantic,
        "literal_overall": literal,
        "semantic_gate": {
            "mrr@10": round(mrr, 4),
            "best_rank@20": round(best20, 4),
            "mrr_target": 0.7,
            "best20_target": 0.85,
            "passes": mrr >= 0.7 and best20 >= 0.85,
        },
        "literal_no_regression": not literal_regression,
        "structural_prefix_preserved": not literal_violations,
        "violations": literal_violations,
        "latency_ms": {
            "lexical_p50": round(statistics.median(lexical_ms), 2),
            "hybrid_p50": round(statistics.median(hybrid_ms), 2),
        },
        "rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024), 1)
        if sys.platform == "darwin" else round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
        "per_case": [
            {key: row[key] for key in ("id", "category", "expected", "lexical_recall",
                                       "hybrid_recall", "hybrid_rank", "hybrid_best20",
                                       "semantic_filled") if key in row}
            for row in rows
        ],
    }
    text = render(payload)
    if args.out:
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(text)
    if literal_regression or literal_violations:
        return 1
    return 0


def render(payload: dict) -> str:
    lines = [
        f"cases={payload['cases']} limit={payload['limit']} model={payload['model']}",
        f"semantic available={payload['semantic']['available']} "
        f"unavailable={payload['semantic']['unavailable']} {payload['semantic']['reasons']}",
        "",
        f"{'category':<26}{'cases':>6}{'lex@5':>8}{'hyb@5':>8}{'delta':>8}",
    ]
    for name, bucket in payload["categories"].items():
        if not bucket.get("cases"):
            continue
        lines.append(
            f"{name:<26}{bucket['cases']:>6}{bucket['lexical_recall@5']:>8.3f}"
            f"{bucket['hybrid_recall@5']:>8.3f}"
            f"{bucket['hybrid_recall@5'] - bucket['lexical_recall@5']:>+8.3f}"
        )
    gate = payload["semantic_gate"]
    lines += [
        "",
        f"semantic gate: MRR@10={gate['mrr@10']} (target {gate['mrr_target']}) "
        f"best@20={gate['best_rank@20']} (target {gate['best20_target']}) passes={gate['passes']}",
        f"literal no regression={payload['literal_no_regression']} "
        f"prefix preserved={payload['structural_prefix_preserved']}",
        f"latency p50: lexical={payload['latency_ms']['lexical_p50']} ms "
        f"hybrid={payload['latency_ms']['hybrid_p50']} ms; rss={payload['rss_mib']} MiB",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="B2 step 2: lexical vs hybrid evaluation")
    parser.add_argument("--cases", default=str(DEFAULT_CASES))
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--index", help="semantic index sqlite built by scripts/build-semantic-index.py")
    parser.add_argument("--model-dir", help="ONNX model dir (model_quantized.onnx + tokenizer.json)")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--category", action="append", choices=sorted(
        SEMANTIC_CATS | LITERAL_CATS | {"project_isolation", "no_answer"}))
    parser.add_argument("--out")
    parser.add_argument("--json", action="store_true")
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
