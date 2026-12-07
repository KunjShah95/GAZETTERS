#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Retrieval core for the RAG layer (pure where possible, SQLite for the rest).

This is the production seam described in docs/RAG_PRODUCTION_PLAN.md:

  chunk_pages()   page-aware chunking, so every citation can be uid#page
  rrf_fuse()      reciprocal-rank fusion of BM25 and dense rankings
  search()        filtered BM25 + filter ranking, fused, with snippets

A dense retriever plugs into rrf_fuse() unchanged when the vector index lands
(pgvector/Qdrant); nothing here assumes SQLite beyond search().

Tests: py -m unittest portal.test_rag
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# Same bm25 column weights as app.py: issue, docid, dept, press, type, part, body.
BM25_WEIGHTS = "12.0, 8.0, 6.0, 4.0, 3.0, 3.0, 1.0"
FTS_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)

PAGE_BREAK = "\f"
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n{2,}")


@dataclass(frozen=True)
class Chunk:
    page: int
    seq: int
    text: str


def _hard_split(text: str, max_chars: int) -> List[str]:
    return [text[i : i + max_chars] for i in range(0, len(text), max_chars)]


def chunk_pages(text: str, max_chars: int = 3200, overlap_chars: int = 320) -> List[Chunk]:
    """Split extracted text into page-aware chunks.

    Page boundaries come from the form feed PyMuPDF writes between pages; a
    chunk never crosses one, so Chunk.page is always exact. Chunks are packed
    on sentence boundaries up to max_chars, with the tail of the previous
    chunk repeated as overlap so a sentence split across chunks stays findable.
    """
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    if not text or not text.strip():
        return []
    overlap_chars = max(0, min(overlap_chars, max_chars // 2))

    out: List[Chunk] = []
    seq = 0
    for page_no, page in enumerate(text.split(PAGE_BREAK), 1):
        page = page.strip()
        if not page:
            continue
        pieces: List[str] = []
        for part in _SENT_SPLIT.split(page):
            part = part.strip()
            if not part:
                continue
            pieces.extend(_hard_split(part, max_chars) if len(part) > max_chars else [part])

        current = ""
        for piece in pieces:
            candidate = f"{current} {piece}".strip() if current else piece
            if current and len(candidate) > max_chars:
                out.append(Chunk(page=page_no, seq=seq, text=current))
                seq += 1
                tail = current[-overlap_chars:] if overlap_chars else ""
                # Keep the max_chars guarantee: drop the overlap when it would
                # push the next chunk over the limit.
                current = f"{tail} {piece}".strip() if len(tail) + 1 + len(piece) <= max_chars else piece
            else:
                current = candidate
        if current:
            out.append(Chunk(page=page_no, seq=seq, text=current))
            seq += 1
    return out


def rrf_fuse(rankings: Sequence[Sequence[str]], k: int = 60, weights: Optional[Sequence[float]] = None) -> List[Tuple[str, float]]:
    """Reciprocal-rank fusion: merge rankings whose scores are not comparable.

    score(d) = sum over rankings of weight / (k + rank(d)), rank starting at 1.
    Returns (id, score) sorted best first, ties broken by id for determinism.
    """
    if weights is None:
        weights = [1.0] * len(rankings)
    if len(weights) != len(rankings):
        raise ValueError("weights must match rankings")
    scores: Dict[str, float] = {}
    for ranking, weight in zip(rankings, weights):
        for rank, doc in enumerate(ranking, 1):
            scores[doc] = scores.get(doc, 0.0) + weight / (k + rank)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


def fts_match_expr(query: str, max_tokens: int = 12) -> str:
    """Safe FTS5 prefix query (AND of quoted prefixes), same shape as app.py."""
    tokens = [t for t in FTS_TOKEN_RE.findall(query or "") if len(t) > 1][:max_tokens]
    return " AND ".join(f'"{t}"*' for t in tokens)


def _where(filters: Dict[str, object]) -> Tuple[str, List[object]]:
    clauses: List[str] = []
    params: List[object] = []
    for column, value in filters.items():
        if value is None or value == "":
            continue
        clauses.append(f"g.{column} = ?")
        params.append(value)
    return (" AND ".join(clauses), params)


@dataclass
class Hit:
    uid: str
    score: float
    snippet: Optional[str] = None
    ranks: Optional[Dict[str, int]] = None


def search(
    conn: sqlite3.Connection,
    query: str = "",
    *,
    department: Optional[str] = None,
    year: Optional[int] = None,
    gazette_part: Optional[str] = None,
    gazette_type: Optional[str] = None,
    uids: Optional[Sequence[str]] = None,
    limit: int = 10,
    pool: int = 50,
) -> List[Hit]:
    """Filtered BM25 + filter-only ranking, fused with RRF.

    The filter ranking is what keeps recall sane when the query text is weak;
    BM25 is what orders inside the filtered set. Both lists are capped at
    `pool` before fusion so one retriever cannot flood the result.

    `uids` scopes retrieval to the gazettes already matched to a land record,
    so RAG runs over the evidence set instead of the whole corpus.
    """
    filters = {"department": department, "year": year, "gazette_part": gazette_part, "gazette_type": gazette_type}
    where_sql, where_params = _where(filters)
    if uids is not None:
        scope = list(dict.fromkeys(uids))
        if not scope:
            return []
        clause = f"g.uid IN ({','.join('?' for _ in scope)})"
        where_sql = f"{where_sql} AND {clause}" if where_sql else clause
        where_params = [*where_params, *scope]
    rankings: List[List[str]] = []
    snippets: Dict[str, str] = {}

    expr = fts_match_expr(query)
    if expr:
        sql = (
            "SELECT g.uid, snippet(gazettes_fts, 6, '[[', ']]', '…', 32) AS snippet "
            "FROM gazettes g JOIN gazettes_fts f ON f.rowid = g.id "
            "WHERE gazettes_fts MATCH ?"
        )
        params: List[object] = [expr]
        if where_sql:
            sql += f" AND {where_sql}"
            params.extend(where_params)
        sql += f" ORDER BY bm25(gazettes_fts, {BM25_WEIGHTS}) LIMIT ?"
        params.append(pool)
        rows = conn.execute(sql, params).fetchall()
        rankings.append([r["uid"] for r in rows])
        snippets.update({r["uid"]: r["snippet"] for r in rows})

    if where_sql:
        rows = conn.execute(
            f"SELECT g.uid FROM gazettes g WHERE {where_sql} "
            "ORDER BY g.published_date DESC, g.id DESC LIMIT ?",
            [*where_params, pool],
        ).fetchall()
        rankings.append([r["uid"] for r in rows])

    fused = rrf_fuse(rankings)[:limit]
    return [Hit(uid=uid, score=score, snippet=snippets.get(uid)) for uid, score in fused]
