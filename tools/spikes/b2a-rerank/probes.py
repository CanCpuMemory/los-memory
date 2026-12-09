#!/usr/bin/env python3
"""B2a: paraphrase-probe lab for rerank, query expansion, and text construction.

This is a read-only spike. It loads the private 21-case probe file and the
11,116-record snapshot from ``~/.local/share/los-memory-shadow/eval``; neither
the probes nor the snapshot enter the repository. Every variant is scored with
the same metrics as the B2 report: recall@5, MRR@10, best@20.

Variants:
  baseline       e5 full-record vector, ``query: `` prefix (production text)
  prf            pseudo-relevance feedback: q + alpha * mean(top-N vectors)
  title          full-record score + w * title-only score
  sentence       sentence-level max similarity, weighted with full-record score
  bigram         CJK bigram IDF retrieval (existing cjk_bigrams table)
  ce             cross-encoder rerank of the first-stage e5 top-K
  bilingual-ce   zh + en candidate union, then cross-encoder rerank

The bilingual variant needs a private ``translations.json`` mapping case id to
an English query. It is deliberately not committed: the probes are private.

Model expectations:
  --model-dir     Xenova/multilingual-e5-small ONNX (model_quantized.onnx)
  --reranker      Xenova/bge-reranker-base or jinaai/jina-reranker-v2-base-multilingual

Exit codes: 0 ran, 2 cannot judge (missing model, index, probes, or dependency).
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
from memory_tool.semantic import load_onnx_encoder  # noqa: E402

EVAL = Path.home() / ".local/share/los-memory-shadow/eval"


def load_index(path: Path) -> tuple[list[str], np.ndarray]:
    conn = sqlite3.connect(str(path))
    rows = conn.execute("SELECT source_id, vec FROM vectors").fetchall()
    conn.close()
    ids = [row[0] for row in rows]
    mat = np.vstack([np.frombuffer(row[1], dtype=np.float32) for row in rows])
    return ids, mat


def load_probes(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.open() if line.strip()]


def expected_ids(case: dict) -> set[str]:
    return {str(item["source_id"]) for item in case.get("expected") or []
            if item.get("source_id") and float(item.get("relevance") or 0) >= 2}


def metrics(rankings: list[list[str]], cases: list[dict]) -> dict:
    rows = []
    for ranking, case in zip(rankings, cases):
        exp = expected_ids(case)
        rank = next((i for i, sid in enumerate(ranking, 1) if sid in exp), None)
        rows.append((case["id"], rank))
    n = len(rows)
    return {
        "recall@5": round(sum(1 for _, r in rows if r and r <= 5) / n, 4),
        "mrr@10": round(sum(1.0 / r for _, r in rows if r and r <= 10) / n, 4),
        "best@20": round(sum(1 for _, r in rows if r and r <= 20) / n, 4),
        "ranks": rows,
    }


def top_ids(scores: np.ndarray, ids: list[str], n: int = 200) -> list[str]:
    return [ids[i] for i in np.argsort(-scores)[:n]]


class CrossEncoder:
    def __init__(self, model_dir: str, max_len: int = 256, batch: int = 32):
        import onnxruntime as ort  # noqa: PLC0415
        from tokenizers import Tokenizer  # noqa: PLC0415

        root = Path(model_dir)
        self.tok = Tokenizer.from_file(str(root / "tokenizer.json"))
        self.tok.enable_truncation(max_length=max_len)
        # XLM-R uses pad_token_id=1; BERT uses 0. Read the model config rather
        # than hard-coding [PAD] (which is not in the XLM-R vocabulary).
        config_path = root / "config.json"
        pad_id = 0
        if config_path.is_file():
            pad_id = int(json.loads(config_path.read_text(encoding="utf-8")).get("pad_token_id", 0))
        pad_token = self.tok.id_to_token(pad_id) or "[PAD]"
        self.tok.enable_padding(pad_id=pad_id, pad_token=pad_token)
        self.sess = ort.InferenceSession(str(root / "model_quantized.onnx"),
                                         providers=["CPUExecutionProvider"])
        self.names = {item.name for item in self.sess.get_inputs()}
        self.batch = batch

    def score(self, query: str, passages: list[str]) -> np.ndarray:
        out: list[float] = []
        for start in range(0, len(passages), self.batch):
            chunk = passages[start:start + self.batch]
            enc = self.tok.encode_batch([(query, text) for text in chunk])
            ids = np.array([item.ids for item in enc], dtype=np.int64)
            mask = np.array([item.attention_mask for item in enc], dtype=np.int64)
            feeds = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self.names:
                feeds["token_type_ids"] = np.zeros_like(ids, dtype=np.int64)
            logits = self.sess.run(None, feeds)[0]
            out.extend(float(x) for x in logits[:, 0])
        return np.asarray(out, dtype=np.float32)


def passage_text(conn: sqlite3.Connection, ids: list[str], clean: bool = False) -> dict[str, str]:
    import re

    def strip_prefix(text: str) -> str:
        text = text.strip()
        for _ in range(4):
            text = re.sub(r"^\[[^\]]{0,40}\]\s*", "", text)
        return re.sub(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}\s*", "", text).strip()

    texts = {}
    for sid in ids:
        row = conn.execute("SELECT snapshot FROM records WHERE source_id=?", (sid,)).fetchone()
        snap = json.loads(row[0])
        title = (snap.get("title") or "").strip()
        body = (snap.get("content") or "").strip()[:1200]
        if clean:
            title, body = strip_prefix(title), strip_prefix(body)
        texts[sid] = f"{title}\n{title}\n{body}"
    return texts


def title_vectors(encoder, ids: list[str], cache: Path) -> np.ndarray:
    if cache.exists():
        z = np.load(cache, allow_pickle=True)
        if [str(x) for x in z["ids"]] == ids:
            return z["mat"]
    conn = sqlite3.connect(str(EVAL / "snap-live.sqlite3"))
    titles = []
    for sid in ids:
        row = conn.execute("SELECT snapshot FROM records WHERE source_id=?", (sid,)).fetchone()
        snap = json.loads(row[0])
        titles.append((snap.get("title") or "").strip())
    conn.close()
    mat = np.asarray(encoder.encode_passages(titles), dtype=np.float32)
    np.savez(cache, ids=np.array(ids, dtype=object), mat=mat)
    return mat


def sentence_vectors(encoder, cache: Path) -> tuple[list[str], np.ndarray, np.ndarray]:
    if cache.exists():
        z = np.load(cache, allow_pickle=True)
        return [str(x) for x in z["ids"]], z["offsets"], z["vectors"]
    import re

    conn = sqlite3.connect(str(EVAL / "snap-live.sqlite3"))
    rows = conn.execute(
        "SELECT source_id, snapshot FROM records WHERE space='default' AND active=1 "
        "ORDER BY source_id"
    ).fetchall()
    conn.close()
    ids, sentences, offsets = [], [], [0]
    for sid, snap in rows:
        rec = json.loads(snap)
        title = (rec.get("title") or "").strip()
        parts = [title] if title else []
        for part in re.split(r"(?<=[。！？!?；;\n])", rec.get("content") or ""):
            part = part.strip()
            if 8 <= len(part) <= 300:
                parts.append(part)
        parts = list(dict.fromkeys(parts))[:12]
        if not parts:
            continue
        ids.append(sid)
        sentences.extend(parts)
        offsets.append(len(sentences))
    vectors = np.asarray(encoder.encode_passages(sentences), dtype=np.float32)
    np.savez(cache, ids=np.array(ids, dtype=object), offsets=np.array(offsets),
             vectors=vectors, sentences=np.array(sentences, dtype=object))
    return ids, np.array(offsets), vectors


def bigram_rank(query: str, conn: sqlite3.Connection, total: int,
                doclen: dict[str, int]) -> list[str]:
    chars = [c for c in query if "\u4e00" <= c <= "\u9fff"]
    terms = list(dict.fromkeys(a + b for a, b in zip(chars, chars[1:])))
    if not terms:
        return []
    marks = ",".join("?" for _ in terms)
    df = dict(conn.execute(
        f"SELECT term, COUNT(*) FROM cjk_bigrams WHERE space='default' "
        f"AND term IN ({marks}) GROUP BY term",
        terms,
    ))
    weights = {t: math.log((total - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5) + 1) for t in terms}
    scores: dict[str, float] = {}
    for sid, term in conn.execute(
        f"SELECT source_id, term FROM cjk_bigrams WHERE space='default' "
        f"AND term IN ({marks})", terms
    ):
        scores[sid] = scores.get(sid, 0.0) + weights.get(term, 0.0)
    for sid in scores:
        scores[sid] /= max(doclen.get(sid, 1), 1) ** 0.5
    return [sid for sid, _ in sorted(scores.items(), key=lambda item: -item[1])]


def main() -> int:
    ap = argparse.ArgumentParser(description="B2a paraphrase-probe lab")
    ap.add_argument("--index", default="/tmp/b2index-live-256.sqlite3")
    ap.add_argument("--model-dir", default="/tmp/b2models/e5")
    ap.add_argument("--reranker", default="")
    ap.add_argument("--translations", default="", help="private case-id -> English query JSON")
    ap.add_argument("--probes", default=str(EVAL / "paraphrase-probes.jsonl"))
    ap.add_argument("--title-cache", default="/tmp/b2a_title_vecs.npz")
    ap.add_argument("--sentence-cache", default="/tmp/b2a_sentence_vecs.npz")
    ap.add_argument("--topk", type=int, default=100)
    args = ap.parse_args()

    probes = load_probes(Path(args.probes))
    index_path = Path(args.index)
    if not index_path.is_file():
        print(f"cannot judge: index missing {index_path}", file=sys.stderr)
        return 2
    if not Path(args.model_dir).is_dir():
        print(f"cannot judge: model dir missing {args.model_dir}", file=sys.stderr)
        return 2
    try:
        encoder = load_onnx_encoder(args.model_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"cannot judge: {exc}", file=sys.stderr)
        return 2

    ids, mat = load_index(index_path)
    pos = {sid: i for i, sid in enumerate(ids)}
    queries = [np.asarray(encoder.encode_query(str(p["query"])), dtype=np.float32) for p in probes]
    base_scores = [mat @ q for q in queries]
    baseline = metrics([top_ids(s, ids) for s in base_scores], probes)
    print("baseline", json.dumps(baseline, ensure_ascii=False))

    # Ceiling: where does the expected record sit in the full e5 ranking?
    ranks = []
    for case, scores in zip(probes, base_scores):
        order = np.argsort(-scores)
        target = next(iter(expected_ids(case)))
        ranks.append(int(np.where(order == pos[target])[0][0]) + 1)
    for k in (5, 20, 50, 100, 200, 500, 1000, 2000):
        print(f"ceiling recall@{k}", round(sum(1 for r in ranks if r <= k) / len(ranks), 4))

    for n in (3, 5, 10):
        for alpha in (0.2, 0.4, 0.6):
            rankings = []
            for q, scores in zip(queries, base_scores):
                top = np.argsort(-scores)[:n]
                expanded = np.asarray(q) + alpha * mat[top].mean(axis=0)
                expanded /= max(float(np.linalg.norm(expanded)), 1e-9)
                rankings.append(top_ids(mat @ expanded, ids))
            result = metrics(rankings, probes)
            print(f"prf n={n} alpha={alpha}", json.dumps(result, ensure_ascii=False))

    tmat = title_vectors(encoder, ids, Path(args.title_cache))
    for w in (0.3, 0.5, 1.0):
        rankings = [top_ids(mat @ q + w * (tmat @ q), ids) for q in queries]
        print(f"title w={w}", json.dumps(metrics(rankings, probes), ensure_ascii=False))

    sent_ids, offsets, sent_mat = sentence_vectors(encoder, Path(args.sentence_cache))
    sent_scores = [sent_mat @ q for q in queries]
    for w in (0.3, 0.5, 0.7):
        rankings = []
        for scores, full in zip(sent_scores, base_scores):
            rec = {sid: float(scores[offsets[i]:offsets[i + 1]].max())
                   for i, sid in enumerate(sent_ids)}
            blended = {sid: w * rec.get(sid, -1.0) + (1 - w) * float(full[pos[sid]]) for sid in ids}
            rankings.append(sorted(blended, key=lambda sid: -blended[sid])[:200])
        print(f"sentence w={w}", json.dumps(metrics(rankings, probes), ensure_ascii=False))

    conn = sqlite3.connect(str(EVAL / "snap-live.sqlite3"))
    total = conn.execute("SELECT COUNT(*) FROM records WHERE active=1").fetchone()[0]
    doclen = dict(conn.execute("SELECT source_id, COUNT(*) FROM cjk_bigrams GROUP BY source_id"))
    bigram_rankings = [bigram_rank(str(p["query"]), conn, total, doclen) for p in probes]
    conn.close()
    print("bigram", json.dumps(metrics(bigram_rankings, probes), ensure_ascii=False))

    if not args.reranker:
        return 0
    if not Path(args.reranker).is_dir():
        print(f"cannot judge: reranker missing {args.reranker}", file=sys.stderr)
        return 2
    ce = CrossEncoder(args.reranker, max_len=256)
    conn = sqlite3.connect(str(EVAL / "snap-live.sqlite3"))
    texts = passage_text(conn, ids)
    conn.close()
    for label in ("ce", "bilingual"):
        if label == "bilingual" and not args.translations:
            continue
        en = None
        if label == "bilingual":
            mapping = json.loads(Path(args.translations).read_text(encoding="utf-8"))
            en = [np.asarray(encoder.encode_query(mapping[p["id"]]), dtype=np.float32)
                  for p in probes]
        rankings = []
        for i, p in enumerate(probes):
            cand = [ids[j] for j in np.argsort(-base_scores[i])[:args.topk]]
            if en is not None:
                cand += [ids[j] for j in np.argsort(-(mat @ en[i]))[:args.topk]]
                cand = list(dict.fromkeys(cand))
            zh = ce.score(str(p["query"]), [texts[sid] for sid in cand])
            if en is not None:
                english = ce.score(str(mapping[p["id"]]), [texts[sid] for sid in cand])
                scores = np.maximum(zh, english)
            else:
                scores = zh
            rankings.append([cand[j] for j in np.argsort(-scores)][:20])
        print(label, json.dumps(metrics(rankings, probes), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
