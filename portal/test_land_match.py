# -*- coding: utf-8 -*-
"""Run: py -m unittest portal.test_land_match"""

import sqlite3
import unittest

from portal import land_match as lm


def match(body, village=None, village_gu=None, taluka=None, numbers=(), **places):
    needles = lm.build_needles(village, village_gu, taluka, list(numbers), **places)
    return lm.match_document(1, lm.normalize(body), needles)


class Normalize(unittest.TestCase):
    def test_digits_and_marks(self):
        self.assertEqual(lm.normalize("૨૨/૧"), "22/1")
        # vowel sign broken off by PDF extraction still compares equal
        self.assertEqual(lm.normalize("મકરબા").replace(" ", ""), lm.normalize("મકરબ ા").replace(" ", ""))

    def test_distinct_villages_stay_distinct(self):
        self.assertIsNone(lm.needle_regex("ચેખલા").search(lm.normalize("તા. ચીખલી, જિ. નવસારી")))
        self.assertIsNone(lm.needle_regex("જેતાપુર").search(lm.normalize("જેતપુર સબસ્ટેશન")))

    def test_pdf_font_repairs(self):
        acq = lm.needle_regex("સંપાદન")
        for broken in ["જમીન સાંપાદન", "જમીન સુંપાદન", "જમીન સંપાાદન", "કી.મીી."]:
            if "કી" in broken:
                self.assertEqual(lm.normalize(broken), lm.normalize("કી.મી."))
            else:
                self.assertTrue(acq.search(lm.normalize(broken)), broken)

    def test_word_boundary_counts_signs(self):
        self.assertIsNone(lm.needle_regex("સામે").search(lm.normalize("નાસામે")))
        self.assertIsNone(lm.needle_regex("સામે").search(lm.normalize("સામેલ")))
        self.assertTrue(lm.needle_regex("સામે").search(lm.normalize("પાવર સામે,")))

    def test_map_matches_plain(self):
        for s in ["Village:-  Baiyak\n204/P2", "જાહેરનામું  ૨૨/૧ મકરબા", "", "  A  b "]:
            self.assertEqual(lm.normalize_with_map(s)[0], lm.normalize(s))


class Numbers(unittest.TestCase):
    def test_gujarati_record_matches_latin_gazette(self):
        n = lm.number_needle("22/૧")
        self.assertTrue(n.full.search(lm.normalize("block no. 22/1 area")))
        self.assertTrue(n.full.search(lm.normalize("બ્લોક નં. ૨૨/૧")))
        self.assertTrue(n.full.search(lm.normalize("22 - 1")))

    def test_separator_required(self):
        n = lm.number_needle("22/1")
        self.assertIsNone(n.full.search("221"))
        self.assertIsNone(n.full.search("122/1"))
        self.assertIsNone(n.full.search("22/11"))

    def test_paiki_and_parent(self):
        n = lm.number_needle("122 પૈકી")
        self.assertTrue(n.full.search(lm.normalize("સર્વે નં. 122 પૈકી")))
        self.assertIsNone(n.base)  # nothing beyond the paiki marker: base == full
        n2 = lm.number_needle("497/2")
        self.assertEqual(n2.base_value, "497")
        self.assertTrue(n2.base.search("survey 497 "))
        self.assertIsNone(n2.base.search("1497"))
        self.assertIn("૪૯૭/૨", n2.variants)

    def test_letters_paiki(self):
        n = lm.number_needle("204/P2")
        self.assertTrue(n.full.search(lm.normalize("204/P2")))
        self.assertTrue(n.full.search(lm.normalize("204 p 2")))


class Tiers(unittest.TestCase):
    SCHEDULE = ("SCHEDULE District:- Vav-Tharad Taluka:- Vav Village:- Baiyak No. Block / Survey No. "
                "Approximate area of the lands required (H.Are.Sq.M.) Public Purpose 01 204/P2 00-09-08 "
                "Land acquisition for canal")

    def test_survey_tier_and_land_reading(self):
        m = match(self.SCHEDULE, village="Baiyak", taluka="Vav", numbers=["204/P2"])
        self.assertEqual(m.tier, "survey")
        self.assertEqual(m.reading.kind, "land")
        self.assertIn("Land acquisition", m.reading.reasons)

    def test_parent_number_near_village(self):
        m = match(self.SCHEDULE, village="Baiyak", taluka="Vav", numbers=["204/9"])
        self.assertEqual(m.tier, "survey")
        self.assertTrue(m.via_parent)

    def test_village_only(self):
        m = match(self.SCHEDULE, village="Baiyak", taluka="Vav", numbers=["999"])
        self.assertEqual(m.tier, "village")

    def test_english_name_needs_taluka(self):
        self.assertIsNone(match("Shri Vav Patel lives here", village="Vav", taluka="Sanand"))

    def test_address_list_reads_as_address(self):
        body = ("761 Patel Rasikbhai 26111 A-205, Hare Krishna Complex, Opp. Dena Bank, South Bopal, "
                "Ahmedabad-380058. 762 Shah")
        m = match(body, village="Bopal", taluka="Ahmedabad")
        self.assertEqual(m.reading.kind, "address")

    def test_gujarati_broken_text(self):
        body = "ડી-૧૨૦૨, સતયદીપ હાઈટસ અપાર્ટમેનટ, ટોરેનટ પાવર સામે, મકરબ ા, અમદાવાદ-૩૮૦૦૫૧."
        m = match(body, village="Makarba", village_gu="મકરબા")
        self.assertIsNotNone(m)
        self.assertEqual(m.reading.kind, "address")


class Places(unittest.TestCase):
    def test_same_name_other_district_is_skipped(self):
        body = "Sakshi Rohit 26112886 At Mota Chekhla, Ta. Talod, Dist. Sabarkantha-383305."
        self.assertIsNone(match(body, village="Chekhla", taluka="Sanand", district="Ahmedabad"))

    def test_gujarati_label_of_other_taluka(self):
        body = "આંબાપાડા, મુ. રૂમલા, તા. ચીખલી, જિ. નવસારી"
        self.assertIsNone(match(body, village_gu="રૂમલા", taluka="Sanand", taluka_gu="સાણંદ"))

    def test_own_taluka_label_kept(self):
        body = "મોજે ચેખલા, તા. સાણંદ, જિ. અમદાવાદ ની જમીન સંપાદન બ્લોક નં. ૨૨/૧"
        m = match(body, village="Chekhla", village_gu="ચેખલા", taluka="Sanand", taluka_gu="સાણંદ",
                  district="Ahmedabad", district_gu="અમદાવાદ", numbers=["22/૧"])
        self.assertEqual(m.tier, "survey")

    def test_label_without_name_is_ignored(self):
        body = "મુ. મકરબા, તા. જિ. અમદાવાદ ની જમીન"
        m = match(body, village_gu="મકરબા", taluka="Vejalpur", taluka_gu="વેજલપુર",
                  district="Ahmedabad", district_gu="અમદાવાદ")
        self.assertIsNotNone(m)

    def test_address_list_never_survey_tier(self):
        body = ("M22/172, Swatantrata Senaninagar, Naranpura, Pragatinagar, Ahmedabad-380013. "
                "140 Zala 141 Shah, Flat 3, Opp. Bank")
        m = match(body, village="Naranpura", taluka="Ahmedabad", numbers=["141"])
        self.assertNotEqual(m.tier, "survey")


class Candidates(unittest.TestCase):
    """The norm_fts pre-filter must find every gazette the regexes would match."""

    BODIES = {
        1: "મોજે વેજલપુરમાં આવેલ જમીન",          # case suffix on the village
        2: "ગામ મકરબ ા, તા. વેજલપુર",            # sign split off by PDF extraction
        3: "Village:- Baiyak Block 204/P2",
        4: "નારણપુરા સોસાયટી",                   # unrelated village
    }

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(
            "CREATE TABLE gazettes_norm (id INTEGER PRIMARY KEY, body TEXT NOT NULL);"
            "CREATE VIRTUAL TABLE norm_fts USING fts5(body, content='gazettes_norm', content_rowid='id',"
            " tokenize='unicode61 remove_diacritics 0');"
        )
        self.conn.executemany("INSERT INTO gazettes_norm VALUES (?, ?)",
                              [(k, lm.normalize(v)) for k, v in self.BODIES.items()])
        self.conn.execute("INSERT INTO norm_fts(norm_fts) VALUES('rebuild')")

    def ids(self, **kw):
        needles = lm.build_needles(kw.get("village"), kw.get("village_gu"), None, [])
        return {i for i, _ in lm.GazetteCorpus("unused").candidates(self.conn, needles)}

    def test_suffix_and_broken_text(self):
        self.assertIn(1, self.ids(village_gu="વેજલપુર"))
        self.assertIn(2, self.ids(village_gu="મકરબા"))
        self.assertIn(3, self.ids(village="Baiyak"))

    def test_other_villages_not_candidates(self):
        self.assertEqual(self.ids(village_gu="મકરબા"), {2})

    def test_quotes_are_safe(self):
        self.assertEqual(self.ids(village='Bai"yak'), set())


class NeighbourVillage(unittest.TestCase):
    def test_number_listed_under_another_village_is_not_a_survey_hit(self):
        body = lm.normalize("નગર રચના યોજના મોજે: છારોડી ના રે.સ.નં. ૪૨૭ પૈકી, ૪૩૨ પૈકી. "
                            "મોજે: દોદર ના રે.સ.નં./બ્લોક નંબર નીચે મુજબ છે. ૨૫૮.")
        needles = lm.build_needles("Chharodi", "છારોડી", "Sanand", ["258"])
        m = lm.match_document(1, body, needles)
        self.assertNotEqual(m.tier if m else None, "survey")
        own = lm.match_document(1, body, lm.build_needles("Chharodi", "છારોડી", "Sanand", ["432"]))
        self.assertEqual(own.tier, "survey")


class SchemeNames(unittest.TestCase):
    def test_village_as_tp_scheme_name_anchors_no_survey_hit(self):
        body = lm.normalize("નગર રચના યોજના નં. | ૧૨ | ૧૪૪ (કલાણા) | ૨૪.૦૬.૨૦૨૦ | ૨૮ | ૧૪૫ (કલાણા-શિયાવાડા)")
        m = lm.match_document(1, body, lm.build_needles("Kalana", "કલાણા", "Sanand", ["28"]))
        self.assertIsNotNone(m)
        self.assertNotEqual(m.tier, "survey")

    def test_plain_village_mention_still_works(self):
        body = lm.normalize("મોજે કલાણા ના બ્લોક નં. ૨૮ ની જમીન સંપાદન")
        m = lm.match_document(1, body, lm.build_needles("Kalana", "કલાણા", "Sanand", ["28"]))
        self.assertEqual(m.tier, "survey")


class SchemeIds(unittest.TestCase):
    def test_tp_fp_values_have_no_parent_number(self):
        for raw in ("26TP_FP-225", "TP26FP221", "TP 26 FP 221"):
            self.assertIsNone(lm.number_needle(raw).base, raw)
        for raw, base in (("1060P", "1060"), ("204/P2", "204"), ("528/A", "528")):
            self.assertEqual(lm.number_needle(raw).base_value, base, raw)


class Snippet(unittest.TestCase):
    def test_highlight_in_original_script(self):
        original = "જાહેરનામું: ગામ મકરબા બ્લોક નં. ૨૨/૧ ની જમીન"
        norm = lm.normalize(original)
        n = lm.number_needle("22/1")
        pos = n.full.search(norm)
        snip = lm.snippet_from(original, norm, pos.start(), pos.end() - pos.start(),
                               [n.full, lm.needle_regex("મકરબા")])
        self.assertIn("[[૨૨/૧]]", snip)
        self.assertIn("[[મકરબા]]", snip)

    def test_kth_occurrence(self):
        original = "22/1 first. " + "x " * 400 + "ગામ મકરબા ૨૨/૧ second"
        norm = lm.normalize(original)
        n = lm.number_needle("22/1")
        second = list(n.full.finditer(norm))[1]
        snip = lm.snippet_from(original, norm, second.start(), second.end() - second.start(), [n.full])
        self.assertIn("[[૨૨/૧]] second", snip)

    def test_wider_radius_for_ai_excerpt(self):
        original = "aaaa " * 2000 + "ગામ મકરબા ૨૨/૧ " + "bbbb " * 2000
        norm = lm.normalize(original)
        n = lm.number_needle("22/1")
        pos = n.full.search(norm)
        short = lm.snippet_from(original, norm, pos.start(), pos.end() - pos.start(), [n.full])
        wide = lm.snippet_from(original, norm, pos.start(), pos.end() - pos.start(), [n.full], radius=2500)
        self.assertIn("[[૨૨/૧]]", wide)
        self.assertGreater(len(wide), 4 * len(short))
        self.assertLess(len(wide), 2 * (2500 + 120) + 100)


if __name__ == "__main__":
    unittest.main()
