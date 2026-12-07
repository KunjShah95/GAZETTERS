#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Postgres retrieval for the RAG layer (mirror of portal/rag.py).

Filtered lexical ranking (ts_rank_cd over the generated tsvector) fused with the
filter ranking via RRF, plus an optional dense ranking when the pgvector column
is populated. The SQL is parameterised; no query text is ever interpolated.

    DATABASE_URL=postgresql://... py -m portal.pg_search --query "land acquisition" --department Revenue --limit 5

Requires migrations/postgres/001_gazettes.sql (and 002 for dense).
"""
from __future__ import annotations

import argparse
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from portal.rag import rrf_fuse

FILTERS = {"department": "g.department", "year": "g.year", "gazette_part": "g.gazette_part", "gazette_type": "g.gazette_type"}


@dataclass
class Hit:
    uid: str
    score: float
    snippet: Optional[str] = None
    ranks: Dict[str, int] = field(default_factory=dict)


def connect(dsn: Optional[str] = None):
    import psycopg

    return psycopg.connect(dsn or os.environ["DATABASE_URL"])


def _where(filters: Dict[str, object]) -> tuple[str, List[object]]:
    clauses: List[str] = []
    params: List[object] = []
    for key, value in filters.items():
        if value is None or value == "":
            continue
        clauses.append(f"{FILTERS[key]} = %s")
        params.append(value)
    return (" AND ".join(clauses), params)


def search(
    conn,
    query: str = "",
    *,
    department: Optional[str] = None,
    year: Optional[int] = None,
    gazette_part: Optional[str] = None,
    gazette_type: Optional[str] = None,
    limit: int = 10,
    pool: int = 50,
) -> List[Hit]:
    where_sql, where_params = _where(
        {"department": department, "year": year, "gazette_part": gazette_part, "gazette_type": gazette_type}
    )
    rankings: List[List[str]] = []
    snippets: Dict[str, str] = {}

    if query.strip():
        sql = (
            "SELECT g.uid, "
            "ts_headline('simple', g.body, websearch_to_tsquery('simple', %s), "
            "'MaxWords=32, MinWords=12, StartSel=[[, StopSel=]]') AS snippet "
            "FROM gazettes g WHERE g.tsv @@ websearch_to_tsquery('simple', %s)"
        )
        params: List[object] = [query, query]
        if where_sql:
            sql += f" AND {where_sql}"
            params.extend(where_params)
        sql += " ORDER BY ts_rank_cd(g.tsv, websearch_to_tsquery('simple', %s)) DESC LIMIT %s"
        params.extend([query, pool])
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        rankings.append([r[0] for r in rows])
        snippets.update({r[0]: r[1] for r in rows})

    if where_sql:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT g.uid FROM gazettes g WHERE {where_sql} "
                "ORDER BY g.published_date DESC NULLS LAST, g.id DESC LIMIT %s",
                [*where_params, pool],
            )
            rankings.append([r[0] for r in cur.fetchall()])

    fused = rrf_fuse(rankings)[:limit]
    return [Hit(uid=uid, score=score, snippet=snippets.get(uid)) for uid, score in fused]


def vector_search(conn, query_vec: Sequence[float], *, filters: Dict[str, object] | None = None, limit: int = 50) -> List[Hit]:
    """Dense ranking over chunks. Requires 002_pgvector.sql and populated rows."""
    where_sql, where_params = _where(filters or {})
    sql = (
        "SELECT g.uid, MIN(c.embedding <=> %s::vector) AS distance "
        "FROM chunks c JOIN gazettes g ON g.id = c.gazette_id "
        "WHERE c.embedding IS NOT NULL"
    )
    params: List[object] = [list(query_vec)]
    if where_sql:
        sql += f" AND {where_sql}"
        params.extend(where_params)
    sql += " GROUP BY g.uid ORDER BY distance ASC LIMIT %s"
    params.append(limit)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return [Hit(uid=r[0], score=float(r[1])) for r in cur.fetchall()]


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn", default=os.environ.get("DATABASE_URL", ""))
    p.add_argument("--query", default="")
    p.add_argument("--department")
    p.add_argument("--year", type=int)
    p.add_argument("--part")
    p.add_argument("--type")
    p.add_argument("--limit", type=int, default=5)
    args = p.parse_args(argv)
    if not args.dsn:
        print("DATABASE_URL is not set (or pass --dsn)")
        return 2
    with connect(args.dsn) as conn:
        hits = search(
            conn, args.query, department=args.department, year=args.year,
            gazette_part=args.part, gazette_type=args.type, limit=args.limit,
        )
    for h in hits:
        print(f"{h.score:.6f}  {h.uid}  {(h.snippet or '')[:100]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
