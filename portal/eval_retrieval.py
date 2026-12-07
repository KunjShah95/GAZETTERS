#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Retrieval simulation for the gazette RAG stack.

Scores the retrieval stages the portal actually has against a deterministic
query set built from the corpus:

  filter   metadata SQL only (department + year)
  fts      BM25 over the full-text index (the portal's gazettes_fts)
  hybrid   metadata filter, then BM25 inside the filtered set

Metrics: recall@k, MRR@10, nDCG@10 and latency. Query families:

  lexical  a distinctive span copied out of one gazette -> that gazette is the
           only relevant document (tests raw retrieval)
  faceted  a topic word + department + year -> every gazette in that
           department/year whose text contains the topic (tests multi-relevant
           retrieval, where ordinary RAG queries land)

The set is generated once and stored in eval_queries.json, so runs stay
comparable as the index grows from 2k to 44k and beyond.

    py -m portal.eval_retrieval --build          # (re)generate the query set
    py -m portal.eval_retrieval                  # run every retriever
    py -m portal.eval_retrieval --json out.json  # machine-readable report
    py -m portal.eval_retrieval --db portal/gazettes_prev.db

Read-only: the database is opened with mode=ro.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import sqlite3
import statistics
import sys
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / "gazettes.db"
DEFAULT_SET = HERE / "eval_queries.json"

# Same weights the portal uses (app.py): issue, docid, dept, press, type, part, body.
BM25_WEIGHTS = "12.0, 8.0, 6.0, 4.0, 3.0, 3.0, 1.0"
TOP_N = 50
K_VALUES = (5, 10, 25)

# Words that actually appear in land/administration gazettes, used for faceted queries.
TOPIC_TERMS = (
    "land acquisition",
    "reservation",
    "survey",
    "revenue",
    "compensation",
    "notification",
    "gujarat",
    "municipality",
    "village",
    "district",
)

SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
TOKEN_RE = re.compile(r"[^\s,;:()\[\]{}\"'`]+", re.UNICODE)


# --------------------------------------------------------------------- db
def connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# ------------------------------------------------------------------- fts
def fts_tokens(text: str, max_tokens: int = 14) -> List[str]:
    out: List[str] = []
    for raw in TOKEN_RE.findall(text):
        tok = raw.strip(".-/|")
        if len(tok) >= 2 and not tok.isdigit():
            out.append(tok)
    return out[:max_tokens]


def fts_expr(tokens: Sequence[str], op: str = " OR ") -> str:
    quoted = []
    for tok in tokens:
        safe = tok.replace('"', "")
        if safe:
            quoted.append(f'"{safe}"')
    return op.join(quoted)


# --------------------------------------------------------------- query set
def build_query_set(conn: sqlite3.Connection, n_lexical: int, n_faceted: int, seed: int) -> Dict:
    rng = random.Random(seed)
    ids = [r[0] for r in conn.execute("SELECT id FROM gazettes WHERE LENGTH(body) >= 800")]
    rng.shuffle(ids)

    queries: List[Dict] = []
    used = 0
    for row_id in ids:
        if used >= n_lexical:
            break
        row = conn.execute(
            "SELECT id, uid, body FROM gazettes WHERE id = ?", (row_id,)
        ).fetchone()
        if not row:
            continue
        sentences = [s.strip() for s in SENT_SPLIT.split(row["body"]) if 120 <= len(s.strip()) <= 600]
        if not sentences:
            continue
        sentence = rng.choice(sentences)
        tokens = fts_tokens(sentence)
        if len(tokens) < 6:
            continue
        queries.append(
            {
                "id": f"lex-{used:03d}",
                "kind": "lexical",
                "query": " ".join(tokens),
                "expected": [row["uid"]],
                "source_uid": row["uid"],
            }
        )
        used += 1

    used = 0
    for row_id in ids:
        if used >= n_faceted:
            break
        row = conn.execute(
            "SELECT id, uid, department, year, body FROM gazettes WHERE id = ?", (row_id,)
        ).fetchone()
        if not row or not row["department"] or not row["year"]:
            continue
        body = row["body"].lower()
        topics = [t for t in TOPIC_TERMS if t in body]
        if not topics:
            continue
        topic = rng.choice(topics)
        like = f"%{topic}%"
        expected_count = conn.execute(
            "SELECT COUNT(*) FROM gazettes WHERE department = ? AND year = ? AND LOWER(body) LIKE ?",
            (row["department"], row["year"], like),
        ).fetchone()[0]
        if not (2 <= expected_count <= 20000):
            continue
        queries.append(
            {
                "id": f"fac-{used:03d}",
                "kind": "faceted",
                "query": f"{topic} {row['department']} {row['year']}",
                "topic": topic,
                "filters": {"department": row["department"], "year": row["year"]},
                # Relevant docs are recomputed from this rule at run time, so the
                # set is exact and the JSON stays small even when thousands match.
                "expected_rule": {"topic": topic, "department": row["department"], "year": row["year"]},
                "expected_count": expected_count,
                "source_uid": row["uid"],
            }
        )
        used += 1

    return {
        "_about": "Deterministic retrieval-evaluation queries generated from the gazette corpus. Rebuild with: py -m portal.eval_retrieval --build",
        "seed": seed,
        "queries": queries,
    }


# -------------------------------------------------------------- retrievers
def _rows_to_uids(rows: Iterable[sqlite3.Row]) -> List[str]:
    return [r["uid"] for r in rows]


def retriever_filter(conn: sqlite3.Connection) -> Callable[[Dict], List[str]]:
    def run(q: Dict) -> List[str]:
        f = q.get("filters") or {}
        rows = conn.execute(
            "SELECT uid FROM gazettes WHERE department = ? AND year = ? "
            "ORDER BY published_date DESC, id DESC LIMIT ?",
            (f.get("department"), f.get("year"), TOP_N),
        )
        return _rows_to_uids(rows)

    return run


def query_expr(q: Dict) -> str:
    """Body-scoped FTS expression: a faceted query's topic is a required phrase;
    a lexical query's copied span is an OR of its tokens (BM25 ranks the overlap).
    Scoping to the body keeps metadata columns from faking a content match."""
    topic = q.get("topic")
    if topic:
        return f'body : "{topic}"'
    return f'body : ({fts_expr(fts_tokens(q["query"]))})'


def expected_uids(conn: sqlite3.Connection, q: Dict) -> List[str]:
    """Ground truth: stored for lexical queries, recomputed for faceted ones."""
    if q.get("expected"):
        return q["expected"]
    rule = q.get("expected_rule")
    if not rule:
        return []
    return [
        r[0]
        for r in conn.execute(
            "SELECT uid FROM gazettes WHERE department = ? AND year = ? AND LOWER(body) LIKE ?",
            (rule["department"], rule["year"], f"%{rule['topic']}%"),
        )
    ]


def retriever_fts(conn: sqlite3.Connection) -> Callable[[Dict], List[str]]:
    def run(q: Dict) -> List[str]:
        expr = query_expr(q)
        if not expr:
            return []
        rows = conn.execute(
            "SELECT g.uid FROM gazettes g JOIN gazettes_fts f ON f.rowid = g.id "
            f"WHERE gazettes_fts MATCH ? ORDER BY bm25(gazettes_fts, {BM25_WEIGHTS}) LIMIT ?",
            (expr, TOP_N),
        )
        return _rows_to_uids(rows)

    return run


def retriever_hybrid(conn: sqlite3.Connection) -> Callable[[Dict], List[str]]:
    def run(q: Dict) -> List[str]:
        expr = query_expr(q)
        if not expr:
            return []
        f = q.get("filters") or {}
        rows = conn.execute(
            "SELECT g.uid FROM gazettes g JOIN gazettes_fts fts ON fts.rowid = g.id "
            "WHERE gazettes_fts MATCH ? AND g.department = ? AND g.year = ? "
            f"ORDER BY bm25(gazettes_fts, {BM25_WEIGHTS}) LIMIT ?",
            (expr, f.get("department"), f.get("year"), TOP_N),
        )
        return _rows_to_uids(rows)

    return run


def _rrf(rankings: Sequence[Sequence[str]], k: int = 60) -> List[str]:
    """Reciprocal-rank fusion; same formula as portal/rag.py, no dependency needed here."""
    scores: Dict[str, float] = {}
    for ranking in rankings:
        for rank, doc in enumerate(ranking, 1):
            scores[doc] = scores.get(doc, 0.0) + 1.0 / (k + rank)
    return [doc for doc, _ in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))]


def retriever_rrf(conn: sqlite3.Connection) -> Callable[[Dict], List[str]]:
    """Post-hoc fusion of the BM25 and filter rankings (vs `hybrid`'s SQL-first filter)."""
    fts = retriever_fts(conn)
    filt = retriever_filter(conn)

    def run(q: Dict) -> List[str]:
        rankings = []
        if q.get("filters"):
            rankings.append(filt(q))
        rankings.append(fts(q))
        return _rrf(rankings)[:TOP_N]

    return run


RETRIEVERS = {
    "filter": retriever_filter,
    "fts": retriever_fts,
    "hybrid": retriever_hybrid,
    "rrf": retriever_rrf,
}

# ---------------------------------------------------------------- scripts
_GUJARATI = re.compile(r"[\u0A80-\u0AFF]")
_LATIN = re.compile(r"[A-Za-z]")


def script_of(text: str) -> str:
    """Coarse script slice: the embedding/tokenizer behaves very differently per script."""
    gu = bool(_GUJARATI.search(text))
    la = bool(_LATIN.search(text))
    if gu and la:
        return "mixed"
    if gu:
        return "gujarati"
    if la:
        return "latin"
    return "other"



# ---------------------------------------------------------------- metrics
def recall_at(ranked: Sequence[str], relevant: set, k: int) -> float:
    if not relevant:
        return 0.0
    hits = sum(1 for uid in ranked[:k] if uid in relevant)
    return hits / len(relevant)


def recall_capped_at(ranked: Sequence[str], relevant: set, k: int) -> float:
    """Recall normalised by the best a top-k list can do (for large relevant sets)."""
    if not relevant:
        return 0.0
    hits = sum(1 for uid in ranked[:k] if uid in relevant)
    return hits / min(len(relevant), k)


def precision_at(ranked: Sequence[str], relevant: set, k: int) -> float:
    if not ranked:
        return 0.0
    return sum(1 for uid in ranked[:k] if uid in relevant) / min(k, len(ranked))


def mrr_at(ranked: Sequence[str], relevant: set, k: int) -> float:
    for i, uid in enumerate(ranked[:k], 1):
        if uid in relevant:
            return 1.0 / i
    return 0.0


def ndcg_at(ranked: Sequence[str], relevant: set, k: int) -> float:
    dcg = 0.0
    for i, uid in enumerate(ranked[:k], 1):
        if uid in relevant:
            dcg += 1.0 / math.log2(i + 1)
    ideal = sum(1.0 / math.log2(i + 1) for i in range(1, min(len(relevant), k) + 1))
    return dcg / ideal if ideal else 0.0


# ------------------------------------------------------------------ main
def score(conn: sqlite3.Connection, queries: List[Dict]) -> Dict:
    """Run every applicable retriever over `queries` and average its metrics."""
    report: Dict = {}
    for name, factory in RETRIEVERS.items():
        run = factory(conn)
        needs_filters = name in ("filter", "hybrid")
        applicable = [q for q in queries if not needs_filters or (q.get("filters") or {})]
        per: Dict[str, List[float]] = {f"recall@{k}": [] for k in K_VALUES}
        per["recall_capped@10"] = []
        per["precision@10"] = []
        per["mrr@10"] = []
        per["ndcg@10"] = []
        latencies: List[float] = []
        buckets = {"ok": 0, "late": 0, "miss": 0, "no_result": 0}
        for q in applicable:
            relevant = set(expected_uids(conn, q))
            started = time.perf_counter()
            ranked = run(q)
            latencies.append((time.perf_counter() - started) * 1000)
            first = next((i for i, uid in enumerate(ranked, 1) if uid in relevant), None)
            if not ranked:
                buckets["no_result"] += 1
            elif first is None:
                buckets["miss"] += 1
            elif first <= 10:
                buckets["ok"] += 1
            else:
                buckets["late"] += 1
            for k in K_VALUES:
                per[f"recall@{k}"].append(recall_at(ranked, relevant, k))
            per["recall_capped@10"].append(recall_capped_at(ranked, relevant, 10))
            per["precision@10"].append(precision_at(ranked, relevant, 10))
            per["mrr@10"].append(mrr_at(ranked, relevant, 10))
            per["ndcg@10"].append(ndcg_at(ranked, relevant, 10))
        summary = {key: round(statistics.mean(v), 4) for key, v in per.items() if v}
        summary["queries"] = len(applicable)
        summary["failures"] = buckets
        summary["no_hit"] = round((buckets["miss"] + buckets["no_result"]) / len(applicable), 4) if applicable else 0
        summary["p50_ms"] = round(statistics.median(latencies), 2) if latencies else 0
        summary["p95_ms"] = (
            round(sorted(latencies)[max(0, int(len(latencies) * 0.95) - 1)], 2) if latencies else 0
        )
        report[name] = summary
    return report


def evaluate(conn: sqlite3.Connection, query_set: Dict, slices: bool = False) -> Dict:
    queries = query_set["queries"]
    report: Dict = {"queries": len(queries), "retrievers": score(conn, queries), "by_kind": {}}
    for kind in ("lexical", "faceted"):
        subset = [q for q in queries if q["kind"] == kind]
        if subset:
            report["by_kind"][kind] = score(conn, subset)
    if slices:
        # Only lexical queries: their text is the whole signal, so a per-script
        # comparison is fair (faceted queries are dominated by the filters).
        report["by_script"] = {}
        lexical = [q for q in queries if q["kind"] == "lexical"]
        for script in ("gujarati", "latin", "mixed", "other"):
            subset = [q for q in lexical if script_of(q["query"]) == script]
            if subset:
                report["by_script"][script] = score(conn, subset)
    return report


def limit_pair_test(conn: sqlite3.Connection, n: int, seed: int) -> Dict:
    """LIMIT-style capacity probe: can one query return BOTH sampled documents?

    Two gazettes are sampled, a query is built from a span of each, and both are
    expected in the top-k. A single-vector retriever that saturates its
    dimension fails this long before it fails ordinary recall
    (arXiv:2508.21038). Run against fts here; the vector retriever runs the same
    probe when the embedding index lands.
    """
    rng = random.Random(seed)
    ids = [r[0] for r in conn.execute("SELECT id FROM gazettes WHERE LENGTH(body) >= 800")]
    rng.shuffle(ids)
    ks = (10, 50)
    got = {k: 0 for k in ks}
    total = 0
    for i in range(0, len(ids) - 1, 2):
        if total >= n:
            break
        rows = []
        for row_id in (ids[i], ids[i + 1]):
            row = conn.execute("SELECT uid, body FROM gazettes WHERE id = ?", (row_id,)).fetchone()
            if row:
                rows.append(row)
        if len(rows) < 2:
            continue
        tokens: List[str] = []
        for row in rows:
            sentences = [s.strip() for s in SENT_SPLIT.split(row["body"]) if 120 <= len(s.strip()) <= 600]
            if sentences:
                tokens.extend(fts_tokens(rng.choice(sentences), 5))
        if len(tokens) < 6:
            continue
        expr = f'body : ({fts_expr(tokens)})'
        ranked = [
            r[0]
            for r in conn.execute(
                "SELECT g.uid FROM gazettes g JOIN gazettes_fts f ON f.rowid = g.id "
                f"WHERE gazettes_fts MATCH ? ORDER BY bm25(gazettes_fts, {BM25_WEIGHTS}) LIMIT 50",
                (expr,),
            )
        ]
        expected = {rows[0]["uid"], rows[1]["uid"]}
        for k in ks:
            if expected <= set(ranked[:k]):
                got[k] += 1
        total += 1
    return {"pairs": total, **{f"both_in_top{k}": round(got[k] / total, 4) if total else 0 for k in ks}}


COLS = ("recall@10", "recall_capped@10", "precision@10", "mrr@10", "ndcg@10", "no_hit", "p50_ms", "p95_ms")


def print_report(report: Dict) -> None:
    def table(title: str, retrievers: Dict) -> None:
        print(f"\n{title}")
        print(f"  {'retriever':8} {'queries':>7} " + " ".join(f"{k:>16}" for k in COLS))
        for name, s in retrievers.items():
            print(
                f"  {name:8} {s.get('queries', 0):>7} "
                + " ".join(f"{s.get(k, 0):>16}" for k in COLS)
            )

    print(f"Retrieval simulation over {report['queries']} queries")
    table("overall", report["retrievers"])
    for kind, retrievers in report.get("by_kind", {}).items():
        table(kind, retrievers)
    for script, retrievers in report.get("by_script", {}).items():
        table(f"script: {script}", retrievers)
    if report.get("limit_test"):
        lt = report["limit_test"]
        print(f"\ncapacity probe (both sampled documents retrieved), {lt['pairs']} pairs")
        for key, value in lt.items():
            if key != "pairs":
                print(f"  {key:>15}: {value}")


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.add_argument("--set", default=str(DEFAULT_SET), help="query set JSON")
    p.add_argument("--build", action="store_true", help="(re)generate the query set from the corpus")
    p.add_argument("--lexical", type=int, default=80, help="lexical queries when building")
    p.add_argument("--faceted", type=int, default=40, help="faceted queries when building")
    p.add_argument("--seed", type=int, default=20261207)
    p.add_argument("--slices", action="store_true", help="also report per script (Gujarati/Latin/mixed)")
    p.add_argument("--limit-test", type=int, default=0, metavar="N", help="run the LIMIT capacity probe on N document pairs")
    p.add_argument("--json", help="write the full report as JSON")
    return p.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    db = Path(args.db)
    if not db.is_file():
        print(f"database not found: {db}", file=sys.stderr)
        return 2
    conn = connect(db)
    set_path = Path(args.set)
    try:
        if args.build or not set_path.is_file():
            query_set = build_query_set(conn, args.lexical, args.faceted, args.seed)
            set_path.write_text(json.dumps(query_set, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"wrote {len(query_set['queries'])} queries -> {set_path}")
        else:
            query_set = json.loads(set_path.read_text(encoding="utf-8"))
        report = evaluate(conn, query_set, slices=args.slices)
        report["db"] = str(db)
        report["db_rows"] = conn.execute("SELECT COUNT(*) FROM gazettes").fetchone()[0]
        report["db_with_text"] = conn.execute("SELECT COUNT(*) FROM gazettes WHERE LENGTH(body) > 0").fetchone()[0]
        if args.limit_test:
            report["limit_test"] = limit_pair_test(conn, args.limit_test, args.seed)
        print_report(report)
        if args.json:
            Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\nwrote {args.json}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
