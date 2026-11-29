#!/usr/bin/env python3
"""Validate a paraphrase-probe file before it is used to judge B2.

A paraphrase probe is only honest if:
  * its expected ids exist and are active in the snapshot,
  * the query is not a literal substring of the expected record (otherwise it is a
    literal case in disguise),
  * literal search (`shadow.search_detailed`) does not already return the expected
    record in its top-K (otherwise the case measures FTS, not semantics),
  * ids/query are well formed and unique.

Exit codes: 0 all valid / 1 at least one invalid case / 2 cannot judge (missing
file, snapshot or invalid JSON).
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from memory_tool import shadow  # noqa: E402

EVAL_DIR = Path.home() / ".local/share/los-memory-shadow/eval"


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate paraphrase probes")
    parser.add_argument("--cases", default=str(EVAL_DIR / "paraphrase-probes.jsonl"))
    parser.add_argument("--db", default=str(EVAL_DIR / "snap-live.sqlite3"))
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    cases_path = Path(os.path.expanduser(args.cases))
    db_path = Path(os.path.expanduser(args.db))
    if not cases_path.is_file():
        print(f"cannot judge: cases missing {cases_path}", file=sys.stderr)
        return 2
    if not db_path.is_file():
        print(f"cannot judge: snapshot missing {db_path}", file=sys.stderr)
        return 2
    try:
        cases = [json.loads(line) for line in cases_path.open(encoding="utf-8") if line.strip()]
    except json.JSONDecodeError as exc:
        print(f"cannot judge: cases are not JSONL: {exc}", file=sys.stderr)
        return 2
    if not cases:
        print("cannot judge: no cases", file=sys.stderr)
        return 2

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    problems: list[dict] = []
    seen_queries: set[str] = set()
    for case in cases:
        case_id = str(case.get("id") or "")
        query = str(case.get("query") or "")
        expected = [str(item.get("source_id")) for item in case.get("expected") or []
                    if item.get("source_id")]
        if case.get("category") != "semantic_paraphrase":
            problems.append({"id": case_id, "why": "category_not_semantic_paraphrase"})
            continue
        if not 1 <= len(query) <= 500:
            problems.append({"id": case_id, "why": "query_length"})
            continue
        if query in seen_queries:
            problems.append({"id": case_id, "why": "duplicate_query"})
            continue
        seen_queries.add(query)
        if not expected:
            problems.append({"id": case_id, "why": "no_expected"})
            continue
        rows = conn.execute(
            "SELECT source_id, snapshot FROM records WHERE active=1 AND source_id IN (%s)"
            % ",".join("?" for _ in expected), tuple(expected)
        ).fetchall()
        if len(rows) != len(set(expected)):
            problems.append({"id": case_id, "why": "expected_inactive_or_missing"})
            continue
        texts = []
        for row in rows:
            snap = json.loads(row["snapshot"])
            texts.append(f"{snap.get('title') or ''} {snap.get('content') or ''}".casefold())
        if any(query.casefold() in text for text in texts):
            problems.append({"id": case_id, "why": "query_is_literal_substring"})
            continue
        lexical, _ = shadow.search_detailed(conn, query, limit=args.limit)
        lexical_ids = {item["source_id"] for item in lexical}
        hit = lexical_ids & set(expected)
        if hit:
            problems.append({"id": case_id, "why": "literal_top_k_hit", "ids": sorted(hit)})
    conn.close()
    print(f"cases={len(cases)} valid={len(cases) - len(problems)} problems={len(problems)}")
    for problem in problems:
        print("  FAIL", json.dumps(problem, ensure_ascii=False))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
