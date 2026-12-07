#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for the RAG retrieval core: py -m unittest portal.test_rag"""
import sqlite3
import unittest

from portal import rag


def mini_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE gazettes (
            id INTEGER PRIMARY KEY, uid TEXT, docid TEXT, issue_no TEXT,
            department TEXT, press TEXT, gazette_type TEXT, gazette_part TEXT,
            published_date TEXT, year INTEGER, body TEXT
        );
        CREATE VIRTUAL TABLE gazettes_fts USING fts5(
            issue_no, docid, department, press, gazette_type, gazette_part, body,
            content='gazettes', content_rowid='id'
        );
        """
    )
    rows = [
        ("u1", "Revenue", "I", "2024-04-18", 2024, "Land acquisition notice for village Sanand survey 432."),
        ("u2", "Revenue", "II", "2024-05-01", 2024, "Electricity transmission line, no land acquisition."),
        ("u3", "Panchayat", "I", "2023-01-09", 2023, "Land acquisition for a road in Chharodi."),
    ]
    for uid, dept, part, date, year, body in rows:
        conn.execute(
            "INSERT INTO gazettes(uid, docid, issue_no, department, press, gazette_type, gazette_part, published_date, year, body) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (uid, uid, "7", dept, "Press", "Regular", part, date, year, body),
        )
    conn.execute("INSERT INTO gazettes_fts(gazettes_fts) VALUES('rebuild')")
    conn.commit()
    return conn


class ChunkingTest(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(rag.chunk_pages(""), [])
        self.assertEqual(rag.chunk_pages("   \f  "), [])

    def test_short_is_one_chunk(self):
        chunks = rag.chunk_pages("A short notice.")
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].page, 1)
        self.assertEqual(chunks[0].seq, 0)

    def test_pages_never_cross(self):
        chunks = rag.chunk_pages("page one text\fpage two text")
        self.assertEqual([c.page for c in chunks], [1, 2])

    def test_long_text_respects_limit_and_overlaps(self):
        text = " ".join(f"Sentence number {i} about land acquisition." for i in range(200))
        chunks = rag.chunk_pages(text, max_chars=400, overlap_chars=60)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c.text), 400)
        # overlap: the tail of one chunk appears at the start of the next
        self.assertIn(chunks[0].text[-30:].split()[-3], chunks[1].text)

    def test_giant_sentence_is_hard_split(self):
        chunks = rag.chunk_pages("x" * 1000, max_chars=300, overlap_chars=0)
        self.assertTrue(all(len(c.text) <= 300 for c in chunks))
        self.assertEqual(sum(len(c.text) for c in chunks), 1000)


class FusionTest(unittest.TestCase):
    def test_agreement_wins(self):
        fused = rag.rrf_fuse([["a", "b", "c"], ["b", "a", "d"]])
        self.assertEqual([doc for doc, _ in fused[:2]], ["a", "b"])

    def test_deterministic_ties(self):
        self.assertEqual(rag.rrf_fuse([["b"], ["a"]]), rag.rrf_fuse([["a"], ["b"]]))

    def test_weights(self):
        fused = dict(rag.rrf_fuse([["a"], ["b"]], weights=[2.0, 1.0]))
        self.assertGreater(fused["a"], fused["b"])

    def test_weight_length_mismatch(self):
        with self.assertRaises(ValueError):
            rag.rrf_fuse([["a"]], weights=[1.0, 2.0])


class MatchExprTest(unittest.TestCase):
    def test_quotes_and_operators_are_stripped(self):
        expr = rag.fts_match_expr('land "acquisition" OR * NEAR(x)')
        # every term is quoted and prefixed; no bare FTS operator survives
        self.assertNotIn(" OR ", expr)
        self.assertNotIn("NEAR(", expr)
        self.assertIn('"land"*', expr)
        self.assertIn('"acquisition"*', expr)

    def test_empty(self):
        self.assertEqual(rag.fts_match_expr(""), "")


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.db = mini_db()

    def test_text_query(self):
        hits = rag.search(self.db, "Sanand survey 432")
        self.assertEqual([h.uid for h in hits], ["u1"])
        self.assertIn("[[Sanand]]", hits[0].snippet or "")

    def test_common_term_matches_all(self):
        hits = rag.search(self.db, "acquisition")
        self.assertEqual({h.uid for h in hits}, {"u1", "u2", "u3"})

    def test_filter_narrows(self):
        hits = rag.search(self.db, "acquisition", year=2023)
        self.assertEqual([h.uid for h in hits], ["u3"])

    def test_filter_only(self):
        hits = rag.search(self.db, "", department="Revenue")
        self.assertEqual([h.uid for h in hits], ["u2", "u1"])  # newest first

    def test_no_query_no_filter(self):
        self.assertEqual(rag.search(self.db, ""), [])

    def test_limit(self):
        self.assertEqual(len(rag.search(self.db, "land", limit=1)), 1)

    def test_uid_scope(self):
        self.assertEqual([h.uid for h in rag.search(self.db, "land", uids=["u3"])], ["u3"])
        self.assertEqual(rag.search(self.db, "land", uids=[]), [])
        # scope + metadata filter, newest first when there is no query text
        self.assertEqual([h.uid for h in rag.search(self.db, "", uids=["u1", "u2"], year=2024)], ["u2", "u1"])
        # a uid outside the filter is dropped, not an error
        self.assertEqual([h.uid for h in rag.search(self.db, "", uids=["u1", "u3"], year=2023)], ["u3"])


if __name__ == "__main__":
    unittest.main()
