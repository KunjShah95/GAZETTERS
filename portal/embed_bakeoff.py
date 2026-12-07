#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mini embedding bake-off on a sampled gazette subset.

Embeds a sample of gazettes (the source documents of the lexical eval queries
plus random distractors) and the query texts, then scores the dense ranking:
recall@10, MRR@10, no-hit, and latency. The random baseline (10 / sample size)
is printed so a model that learned nothing is obvious.

This is the CPU-sized version of the bake-off described in
docs/RAG_ARCHITECTURE_REVIEW.md; the full 44k/500k run belongs on the VPS.

    py -m portal.embed_bakeoff --model sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
    py -m portal.embed_bakeoff --model google/embeddinggemma-300m --docs 400 --json out.json

Models come from fastembed's ONNX catalogue (no torch needed).
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import time
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import numpy as np

HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / "gazettes.db"
DEFAULT_SET = HERE / "eval_queries.json"
MAX_DOC_CHARS = 2000
K = 10

_GUJARATI = __import__("re").compile(r"[\u0A80-\u0AFF]")
_LATIN = __import__("re").compile(r"[A-Za-z]")


def script_of(text: str) -> str:
    gu = bool(_GUJARATI.search(text))
    la = bool(_LATIN.search(text))
    return "mixed" if gu and la else "gujarati" if gu else "latin" if la else "other"


def load_sample(db_path: Path, query_set: Dict, distractors: int, seed: int) -> List[Tuple[str, str]]:
    import sqlite3

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    lexical = [q for q in query_set["queries"] if q["kind"] == "lexical"]
    sources = {q["source_uid"] for q in lexical}
    placeholders = ",".join("?" for _ in sources)
    rows = {
        r[0]: r[1]
        for r in conn.execute(
            f"SELECT uid, body FROM gazettes WHERE uid IN ({placeholders})", list(sources)
        )
    }
    rng = random.Random(seed)
    ids = [r[0] for r in conn.execute("SELECT uid FROM gazettes WHERE LENGTH(body) >= 400")]
    rng.shuffle(ids)
    extra = [uid for uid in ids if uid not in rows][:distractors]
    ph2 = ",".join("?" for _ in extra)
    rows.update({r[0]: r[1] for r in conn.execute(f"SELECT uid, body FROM gazettes WHERE uid IN ({ph2})", extra)})
    conn.close()
    return [(uid, (body or "")[:MAX_DOC_CHARS]) for uid, body in rows.items() if body]


def embed(model_name: str, texts: Sequence[str], batch: int = 16) -> Tuple[np.ndarray, float]:
    from fastembed import TextEmbedding

    model = TextEmbedding(model_name=model_name)
    started = time.perf_counter()
    vectors = np.array(list(model.embed(texts, batch_size=batch)), dtype=np.float32)
    elapsed = time.perf_counter() - started
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.maximum(norms, 1e-12), elapsed


def score(doc_uids: List[str], doc_vecs: np.ndarray, query_set: Dict, query_vecs: np.ndarray) -> Dict:
    lexical = [q for q in query_set["queries"] if q["kind"] == "lexical"]
    index = {uid: i for i, uid in enumerate(doc_uids)}
    rows = []
    for q, vec in zip(lexical, query_vecs):
        if q["source_uid"] not in index:
            continue
        sims = doc_vecs @ vec
        order = np.argsort(-sims)
        rank = int(np.where(order == index[q["source_uid"]])[0][0]) + 1
        rows.append({"id": q["id"], "script": script_of(q["query"]), "rank": rank})

    def summarize(subset: List[Dict]) -> Dict:
        if not subset:
            return {}
        return {
            "queries": len(subset),
            "recall@10": round(sum(r["rank"] <= K for r in subset) / len(subset), 4),
            "mrr@10": round(statistics.mean(1.0 / r["rank"] if r["rank"] <= K else 0.0 for r in subset), 4),
            "no_hit": round(sum(r["rank"] > K for r in subset) / len(subset), 4),
            "median_rank": statistics.median(r["rank"] for r in subset),
        }

    return {
        "documents": len(doc_uids),
        "random_recall@10": round(min(1.0, K / len(doc_uids)), 6) if doc_uids else 0,
        "overall": summarize(rows),
        "by_script": {s: summarize([r for r in rows if r["script"] == s]) for s in ("gujarati", "latin", "mixed")},
        "ranks": rows,
    }


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.add_argument("--set", default=str(DEFAULT_SET))
    p.add_argument("--model", default="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
    p.add_argument("--docs", type=int, default=300, help="random distractor documents")
    p.add_argument("--seed", type=int, default=20261207)
    p.add_argument("--batch", type=int, default=16)
    p.add_argument("--json", help="write the report as JSON")
    args = p.parse_args(argv)

    query_set = json.loads(Path(args.set).read_text(encoding="utf-8"))
    sample = load_sample(Path(args.db), query_set, args.docs, args.seed)
    doc_uids = [uid for uid, _ in sample]
    doc_texts = [text for _, text in sample]
    lexical = [q for q in query_set["queries"] if q["kind"] == "lexical"]
    query_texts = [q["query"] for q in lexical]

    doc_vecs, doc_seconds = embed(args.model, doc_texts, args.batch)
    query_vecs, query_seconds = embed(args.model, query_texts, args.batch)
    report = {
        "model": args.model,
        "db": args.db,
        "embed_seconds": {"documents": round(doc_seconds, 2), "queries": round(query_seconds, 2)},
        "docs_per_second": round(len(doc_texts) / doc_seconds, 1) if doc_seconds else 0,
        **score(doc_uids, doc_vecs, query_set, query_vecs),
    }

    print(f"embedding bake-off · {args.model}")
    print(f"  sample: {len(doc_texts)} docs, {len(query_texts)} lexical queries")
    print(f"  embed: {report['docs_per_second']} docs/s ({report['embed_seconds']})")
    print(f"  random recall@10 baseline: {report['random_recall@10']}")
    for name, s in [("overall", report["overall"]), *report["by_script"].items()]:
        if s:
            print(f"  {name:9} n={s['queries']:3}  recall@10 {s['recall@10']:.3f}  mrr@10 {s['mrr@10']:.3f}  no-hit {s['no_hit']:.3f}  median rank {s['median_rank']}")

    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  wrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
