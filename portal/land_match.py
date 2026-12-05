# -*- coding: utf-8 -*-
"""Land-record -> gazette matching, robust to script and to broken PDF text.

Why not only FTS5: text extracted from Gujarati gazette PDFs often breaks the
vowel signs off their consonants ("[[મકરબ]]ા", "જાહેરનામું" stored as
"જાહે રનામું"), so an exact token match misses most mentions. Here every text
(and every needle) is reduced to the same *normal form* first:

  * Gujarati digits -> Latin digits ("૨૨/૧" == "22/1"), ASCII lower-cased
  * signs split off by a space are rejoined, doubled signs collapsed,
    virama/nukta dropped, ી/િ and ૂ/ુ treated alike
  * the spurious vowel this PDF font puts before an anusvara is dropped
    ("સાંપાદન"/"સુંપાદન" -> "સંપાદન": 2,200+ occurrences vs 33 correct ones)
  * whitespace runs collapsed

Vowel signs are otherwise KEPT: stripping them all made distinct villages
equal (ચેખલા "Chekhla" vs ચીખલી "Chikhli", જેતાપુર vs જેતપુર).

build_db.py stores every body in that normal form with its own FTS index; a
match asks the index for gazettes naming the village, then checks only those
with the exact rules below (memory stays flat as the index grows).

Each matching gazette also gets a *relevance* reading of what the text around
the hit is about: land vocabulary (acquisition, survey/block no., hectare,
notification, TP scheme, 7/12 ...) in English and Gujarati raises it, address
vocabulary (flat, society, opp., pin codes ...) lowers it. That separates a
land-acquisition schedule naming the village from a voter/member list that
merely has someone living there.

No FastAPI here; `GazetteCorpus` reads the normalised bodies build_db.py stores.
"""

from __future__ import annotations

import re
import sqlite3
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

# ---------------------------------------------------------------- normal form

_MARK_CHARS = "\u0A81-\u0A83\u0ABC\u0ABE-\u0ACD\u0AE2\u0AE3\u200c\u200d"
_MARKS_RE = re.compile(f"[{_MARK_CHARS}]")
_LATIN_TO_GU = str.maketrans("0123456789", "૦૧૨૩૪૫૬૭૮૯")
_GU_TO_LATIN = str.maketrans("૦૧૨૩૪૫૬૭૮૯", "0123456789")
# 1:1 char mapping: Gujarati digits -> Latin, ASCII upper -> lower, and the
# vowel-length pairs PDF text (and spelling) mixes up: ી->િ, ૂ->ુ, ઁ->ં.
_TRANSLATE = str.maketrans({
    **{g: l for g, l in zip("૦૧૨૩૪૫૬૭૮૯", "0123456789")},
    **{u: u.lower() for u in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"},
    "\u0AC0": "\u0ABF", "\u0AC2": "\u0AC1", "\u0A81": "\u0A82",
})
# Deletion / collapse steps, applied in this order by both normalize() and
# normalize_with_map(). Each either deletes its match or keeps its first char.
_STEPS: list[tuple[re.Pattern, bool]] = [
    (re.compile("[\u0ABC\u0ACD\u200c\u200d]"), False),        # nukta, virama, ZWJ/ZWNJ
    (re.compile(rf"\s+(?=[{_MARK_CHARS}])"), False),            # sign split off by a space
    (re.compile("[\u0ABE\u0AC1](?=\u0A82)"), False),            # "સાંપાદન"/"સુંપાદન" -> "સંપાદન"
    (re.compile(rf"([{_MARK_CHARS}])\1+"), True),               # doubled sign "કી.મીી"
    (re.compile(r"\s+"), True),                                 # whitespace runs
]
_WS_RE = re.compile(r"\s")
_SPACE_RE = re.compile(r"\s+")

# Needle patterns start with a lookbehind, which stops `re` from using its fast
# literal scan, so a big gazette was scanned char by char (~12 ms per pattern).
# Each needle records the literal every match must start with; scans find that
# with str.find (C speed) and only then try the pattern there.
# Weak keys: entries go away with their patterns, so per-request needles do not pile up.
_ANCHORS: "weakref.WeakKeyDictionary[re.Pattern, str]" = weakref.WeakKeyDictionary()


def _anchored(pattern: re.Pattern, literal: str) -> re.Pattern:
    if literal:
        _ANCHORS[pattern] = literal
    return pattern


def _finditer(pattern: re.Pattern, text: str):
    """Same matches as pattern.finditer(text), much faster for anchored needles."""
    literal = _ANCHORS.get(pattern)
    if not literal:
        yield from pattern.finditer(text)
        return
    start = 0
    while True:
        i = text.find(literal, start)
        if i < 0:
            return
        m = pattern.match(text, i)  # lookbehind still sees text before i
        if m:
            yield m
            start = max(m.end(), i + 1)
        else:
            start = i + 1


def fast_search(pattern: re.Pattern, text: str):
    return next(_finditer(pattern, text), None)


def _is_mark(ch: str) -> bool:
    return bool(_MARKS_RE.match(ch))


def normalize(text: str) -> str:
    """The comparison form of any text (see module docstring)."""
    text = (text or "").translate(_TRANSLATE)
    for pattern, keep_first in _STEPS:
        text = pattern.sub((lambda m: m.group()[0]) if keep_first else "", text)
    return _WS_RE.sub(" ", text)


def normalize_with_map(text: str) -> tuple[str, list[int]]:
    """`normalize`, plus for each output char the index of its source char.

    Runs the very same steps, carrying an offset list along. Only used on
    small windows (snippets).
    """
    s = (text or "").translate(_TRANSLATE)
    offs = list(range(len(s)))
    for pattern, keep_first in _STEPS:
        out_s: list[str] = []
        out_o: list[int] = []
        last = 0
        for m in pattern.finditer(s):
            start, end = m.span()
            keep = start + 1 if keep_first else start
            out_s.append(s[last:keep])
            out_o.extend(offs[last:keep])
            last = end
        out_s.append(s[last:])
        out_o.extend(offs[last:])
        s, offs = "".join(out_s), out_o
    return _WS_RE.sub(" ", s), offs


def to_gujarati_digits(text: str) -> str:
    return (text or "").translate(_LATIN_TO_GU)


# ---------------------------------------------------------------- needles

# A word char: letter/digit in any script, or a Gujarati sign inside a word.
_WORD = rf"[\w{_MARK_CHARS}]"


def _letters(norm: str) -> int:
    return len(_MARKS_RE.sub("", norm.replace(" ", "")))


def needle_regex(phrase: str, prefix_ok: Optional[bool] = None) -> Optional[re.Pattern]:
    """Regex for a word/phrase in normal form.

    Left side always needs a word boundary. Short words (< 4 letters, signs
    not counted) also need one on the right, or "સામે" would hit "સામેલ";
    longer ones may carry a case suffix ("મકરબામાં"), so they are prefix matches.
    """
    norm = normalize(phrase).strip()
    if not norm:
        return None
    parts = [re.escape(p) for p in norm.split(" ") if p]
    body = r"\s?".join(parts)  # "t.p. scheme" also matches "t.p.scheme"
    if prefix_ok is None:
        prefix_ok = _letters(norm) >= 4
    right = "" if prefix_ok else f"(?!{_WORD})"
    return _anchored(re.compile(f"(?<!{_WORD}){body}{right}"), norm.split(" ")[0])


_PAIKI_TOKENS = {normalize("પૈકી"), "paiki", "paikee", "pk"}
_NUM_TOKEN_RE = re.compile(r"[0-9]+|[a-z]+|[઀-૿]+")


@dataclass
class NumberNeedle:
    raw: str
    full: Optional[re.Pattern]
    base: Optional[re.Pattern]
    base_value: Optional[str]
    variants: list[str] = field(default_factory=list)


_SCHEME_RE = re.compile(r"(?i)(?<![a-z])[tfor]\.?\s?p(?![a-z])")


def number_needle(raw: str) -> Optional[NumberNeedle]:
    """Patterns for one block/survey number as written in a land record.

    "22/૧"     -> full 22/1 (any of / - . between, either digit script); base 22
    "122 પૈકી" -> full "122 પૈકી"; base 122
    "204/P2"   -> full 204/p2 (also "204 p 2"); base 204
    A separator is required between two digit groups so "22/1" never matches
    "221". The base (parent survey) only counts near the village.
    """
    norm = normalize(raw).strip()
    tokens = _NUM_TOKEN_RE.findall(norm)
    if not tokens or not any(t.isdigit() for t in tokens):
        return None
    pieces: list[str] = []
    for i, tok in enumerate(tokens):
        if i:
            both_digits = tok.isdigit() and tokens[i - 1].isdigit()
            pieces.append(r"\s*[/\-.]\s*" if both_digits else r"[\s/\-.]*")
        pieces.append(re.escape(tok))
    full = _anchored(re.compile(r"(?<![0-9])" + "".join(pieces) + r"(?![0-9])"), tokens[0])
    first_digits = next(t for t in tokens if t.isdigit())
    meaningful = [t for t in tokens if t not in _PAIKI_TOKENS]
    has_more = len(meaningful) > 1
    base = None
    # TP/FP-style values ("26TP_FP-225", "TP26FP221") are town-planning plot
    # ids: their leading number is the scheme, not a parent survey number.
    scheme_id = bool(_SCHEME_RE.search(raw)) or not tokens[0].isdigit()
    if has_more and len(first_digits) >= 2 and not scheme_id:
        base = _anchored(re.compile(rf"(?<![0-9/]){re.escape(first_digits)}(?![0-9])"), first_digits)
    latin = raw.translate(_GU_TO_LATIN).strip()
    variants = list(dict.fromkeys([raw.strip(), latin, to_gujarati_digits(latin)]))
    if base:
        variants += [first_digits, to_gujarati_digits(first_digits)]
    return NumberNeedle(raw=raw.strip(), full=full, base=base, base_value=first_digits if base else None,
                        variants=list(dict.fromkeys(v for v in variants if v)))


# ---------------------------------------------------------------- meaning

# (label shown to users, phrases in English and Gujarati)
LAND_CONCEPTS: list[tuple[str, list[str]]] = [
    ("Land acquisition", ["acquisition", "acquire", "સંપાદન"]),
    ("Survey / block no.", ["survey no", "survey number", "block no", "block number", "r.s.no", "s.no",
                            "સર્વે", "બ્લોક", "સ.નં", "રે.સ.નં", "સર્વે નંબર", "બ્લોક નંબર"]),
    ("Area (hectare / sq.m)", ["hectare", "h.are", "hec", "sq.m", "sq. mt", "sq.mtr", "હેક્ટર", "હેકટર",
                               "ચો.મી", "ચો.મી.", "ક્ષેત્રફળ"]),
    ("Land", ["land", "lands", "જમીન"]),
    ("Notification", ["notification", "notified", "જાહેરનામું", "જાહેરનામા"]),
    ("Town planning", ["town planning", "t.p. scheme", "tp scheme", "નગર રચના", "ટી.પી"]),
    ("Non-agricultural use", ["non agricultural", "non-agricultural", "બિનખેતી"]),
    ("Revenue record", ["7/12", "8-a", "khata", "khatedar", "revenue", "mamlatdar", "collector",
                        "ખાતા નંબર", "ખાતેદાર", "મહેસૂલ", "મામલતદાર", "કલેક્ટર"]),
    ("Public purpose", ["public purpose", "જાહેર હેતુ"]),
    ("Part of survey (paiki)", ["paiki", "પૈકી"]),
]

ADDRESS_CONCEPTS: list[tuple[str, list[str]]] = [
    ("Flat / apartment", ["flat", "apartment", "apt", "ફ્લેટ", "ફલેટ", "એપાર્ટમેન્ટ"]),
    ("Society / complex", ["society", "complex", "tower", "heights", "સોસાયટી", "કોમ્પ્લેક્સ", "હાઈટસ"]),
    ("Landmark", ["opp", "nr", "near", "b/h", "behind", "સામે", "પાછળ", "પાસે"]),
    ("Bank / branch", ["bank", "branch", "બેંક"]),
    ("Personal list", ["mobile", "voter", "member", "s/o", "d/o", "w/o"]),
]
_PIN_RE = re.compile(r"(?<![0-9])3[6-9][0-9]{4}(?![0-9])")  # Gujarat pin codes


def _compile(concepts: list[tuple[str, list[str]]]) -> list[tuple[str, list[tuple[str, re.Pattern]]]]:
    """Per concept, (leading literal, pattern) for each phrase. Reading a window
    tests the literal with a plain substring check first, so the regexes (whose
    lookbehind makes them slow to scan) only run where they can match."""
    out = []
    for label, phrases in concepts:
        pats = [p for p in (needle_regex(ph) for ph in phrases) if p]
        out.append((label, [(_ANCHORS.get(p, ""), p) for p in pats]))
    return out


def _concepts_in(window: str, compiled) -> list[str]:
    found = []
    for label, pats in compiled:
        for literal, pat in pats:
            if (not literal or literal in window) and fast_search(pat, window):
                found.append(label)
                break
    return found


_LAND = _compile(LAND_CONCEPTS)
_ADDRESS = _compile(ADDRESS_CONCEPTS)


@dataclass
class Reading:
    relevance: float  # 0..1
    kind: str  # "land" | "mention" | "address"
    reasons: list[str]
    land_hits: int
    address_hits: int


def read_context(window: str) -> Reading:
    """What a stretch of normalised text around a hit is about."""
    land = _concepts_in(window, _LAND)
    addr = _concepts_in(window, _ADDRESS)
    if len(_PIN_RE.findall(window)) >= 1:
        addr.append("Pin code")
    score = (len(land) - 0.75 * len(addr)) / 4.0
    relevance = round(max(0.0, min(1.0, score)), 2)
    if len(land) >= 2 and len(land) > len(addr):
        kind = "land"
    elif len(addr) >= 2 and len(addr) >= len(land):
        kind = "address"
    else:
        kind = "mention"
    return Reading(relevance, kind, land, len(land), len(addr))


# ---------------------------------------------------------------- matching

SURVEY_WINDOW_BEFORE = 200    # number may sit a little above the village name
SURVEY_WINDOW_AFTER = 1500    # schedules: "Village: X" heading, then rows
BASE_WINDOW = 600             # parent survey no. must be closer
CONTEXT_RADIUS = 400          # text read around a hit for relevance
SNIPPET_RADIUS = 220

TIER_ORDER = ("survey", "document", "village")


@dataclass
class DocMatch:
    doc_id: int
    tier: str
    anchor: int               # position in the normalised body
    anchor_len: int
    matched_numbers: list[str]
    via_parent: bool          # only the parent survey number matched
    reading: Reading
    distance: Optional[int]   # chars between village and number (survey tier)


def _fts_prefix_phrase(norm_text: str) -> str:
    """An FTS5 phrase whose last token is a prefix ("વેજલપુર" also finds
    "વેજલપુરમાં"). Query and index use the same tokenizer on the same normal
    form, so this finds a superset of what the regexes then confirm."""
    return '"' + norm_text.replace('"', '""') + '" *'


class GazetteCorpus:
    """Normalised gazette bodies, read from disk per query.

    build_db.py stores every body in normal form (`gazettes_norm`) with an FTS
    index (`norm_fts`). A query asks that index for gazettes containing the
    village name, then the caller runs the exact matching on just those, so
    memory use does not grow with the index size.
    """

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)

    def candidates(self, conn: sqlite3.Connection, needles: "Needles") -> Iterable[tuple[int, str]]:
        has_norm = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'norm_fts'"
        ).fetchone() is not None
        if not has_norm:
            # Index built before gazettes_norm existed: normalise on the fly (slow).
            for doc_id, body in conn.execute("SELECT id, body FROM gazettes WHERE LENGTH(body) > 0"):
                yield doc_id, normalize(body)
            return
        if not needles.precheck:
            return
        match = " OR ".join(_fts_prefix_phrase(k) for k in needles.precheck)
        yield from conn.execute(
            "SELECT n.id, n.body FROM norm_fts f JOIN gazettes_norm n ON n.id = f.rowid "
            "WHERE norm_fts MATCH ?",
            (match,),
        )


def _positions(pattern: re.Pattern, text: str, limit: int = 400) -> list[tuple[int, int]]:
    out = []
    for m in _finditer(pattern, text):
        out.append((m.start(), m.end() - m.start()))
        if len(out) >= limit:
            break
    return out


# "Ta. Talod", "તા. સાણંદ", "Dist. Sabarkantha", "જિ. નવસારી" right after a
# village name say WHICH village it is. Same-named villages are common.
_TALUKA_MARKERS = ["ta", "tal", "tq", "taluka", "તા", "તાલુકો", "તાલુકા", "તાલુકાના"]
_DISTRICT_MARKERS = ["dist", "dt", "district", "જિ", "જી", "જિલ્લો", "જિલ્લા", "જિલ્લાના"]
_ALL_MARKERS = {normalize(m) for m in _TALUKA_MARKERS + _DISTRICT_MARKERS}


def _marker_regex(markers: list[str]) -> re.Pattern:
    alts = "|".join(sorted({re.escape(normalize(m)) for m in markers}, key=len, reverse=True))
    return re.compile(rf"(?<!{_WORD})(?:{alts})(?!{_WORD})\s?[.:\-]*\s?({_WORD}+)")


_TALUKA_RE = _marker_regex(_TALUKA_MARKERS)
_DISTRICT_RE = _marker_regex(_DISTRICT_MARKERS)
PLACE_LOOKAHEAD = 90  # chars after a village name searched for "Ta./Dist." labels


def _letters_only(text: str) -> str:
    return _MARKS_RE.sub("", normalize(text)).replace(" ", "")


@dataclass
class Needles:
    village_pats: list[re.Pattern]       # Gujarati name(s)
    english: Optional[re.Pattern]
    precheck: list[str]                  # plain substrings; a body needs one of them
    taluka_pat: Optional[re.Pattern]
    taluka_names: list[str]              # letters-only forms, English + Gujarati
    district_names: list[str]
    numbers: list[NumberNeedle]


def _names_agree(word: str, names: list[str]) -> bool:
    """A labelled place word vs our place: first 3 letters (signs ignored), so
    spelling variants (Daskroi/Dascroi) and abbreviations still agree."""
    w = _MARKS_RE.sub("", word)
    return any(w[:3] == n[:3] for n in names if n)


def _wrong_place(body: str, vend: int, needles: Needles) -> bool:
    """True when the text right after a village mention labels another taluka/district."""
    after = body[vend: vend + PLACE_LOOKAHEAD]
    for regex, names in ((_TALUKA_RE, needles.taluka_names), (_DISTRICT_RE, needles.district_names)):
        if not names:
            continue
        m = regex.search(after)
        if not m:
            continue
        word = m.group(1)
        if word in _ALL_MARKERS:  # "તા. જિ. અમદાવાદ": taluka label with no name
            continue
        if not _names_agree(word, names):
            return True
    return False


# "મોજે: દોદર", "ગામ દોદર", "Village:- Dodar" — a village label inside a list.
_VILLAGE_LABEL_RE = re.compile(r"(?:મોજે|મૌજે|મોજા|ગામ|village|vill\.|mouje|mauje)\s*[:\-–.]*\s*", re.IGNORECASE)


_SCHEME_OPEN_RE = re.compile(r"(?:[0-9]+(?:\s*/\s*[a-z઀-૿]{1,3})?|ટીપી|t\.?p\.?|યોજના)\s*\(\s*[^()]{0,40}$", re.IGNORECASE)


def _scheme_name_mention(body: str, vpos: int, vlen: int) -> bool:
    """True for a village written as a TP scheme's name: inside brackets that
    directly follow a scheme number — "૧૪૪ (કલાણા)", "૨૩૬ (લીલાપુર-ઓગણજ)",
    "TP 18 (Kudasan-Randesan)"."""
    before = body[max(0, vpos - 60):vpos]
    after = body[vpos + vlen:vpos + vlen + 60]
    return bool(_SCHEME_OPEN_RE.search(before)) and ")" in after and "(" not in after.split(")")[0]


def _foreign_village_between(body: str, lo: int, hi: int, needles: "Needles") -> bool:
    """True when a village label naming ANOTHER village sits between our
    village mention and the number: in "મોજે છારોડી ... ૪૩૨ પૈકી. મોજે: દોદર ...
    ૨૫૮" the 258 belongs to Dodar, not Chharodi."""
    for m in _VILLAGE_LABEL_RE.finditer(body, lo, hi):
        following = body[m.end():m.end() + 60]
        if not following.strip():
            continue
        ours = any(p.match(following) for p in needles.village_pats) or (
            needles.english is not None and needles.english.match(following))
        if not ours:
            return True
    return False


def match_document(doc_id: int, body: str, needles: Needles) -> Optional[DocMatch]:
    if needles.precheck and not any(k in body for k in needles.precheck):
        return None
    villages: list[tuple[int, int]] = []
    for pat in needles.village_pats:
        villages += _positions(pat, body)
    english_hits = _positions(needles.english, body) if needles.english is not None else []
    english_only = bool(english_hits) and not villages
    villages += english_hits
    villages = [v for v in villages if not _wrong_place(body, v[0] + v[1], needles)]
    if not villages:
        return None
    villages.sort()

    cache: dict[int, Reading] = {}

    def context(pos: int) -> Reading:
        # Hits a few chars apart read the same text; bucket them.
        key = pos // 100
        if key not in cache:
            centre = key * 100 + 50
            cache[key] = read_context(body[max(0, centre - CONTEXT_RADIUS): centre + CONTEXT_RADIUS])
        return cache[key]

    # survey tier: a number close to a village mention, in text that does not
    # read as a personal address list (where "141" is a house or serial no.)
    best: Optional[DocMatch] = None
    # "૧૪૪ (કલાણા)" names TP scheme 144, it does not list land in Kalana:
    # nearby numbers there are scheme/serial nos., so it anchors no survey hit.
    survey_villages = [v for v in villages if not _scheme_name_mention(body, v[0], v[1])]
    for needle in needles.numbers:
        for kind, pat, before, after in (
            ("full", needle.full, SURVEY_WINDOW_BEFORE, SURVEY_WINDOW_AFTER),
            ("base", needle.base, BASE_WINDOW // 3, BASE_WINDOW),
        ):
            if pat is None:
                continue
            for npos, nlen in _positions(pat, body):
                for vpos, _vlen in survey_villages:
                    delta = npos - vpos
                    if -before <= delta <= after:
                        lo, hi = (vpos, npos) if delta >= 0 else (npos, vpos)
                        if _foreign_village_between(body, lo, hi, needles):
                            continue  # the number is listed under another village
                        reading = context(npos)
                        if reading.kind == "address":
                            continue
                        cand = DocMatch(doc_id, "survey", npos, nlen,
                                        [needle.raw if kind == "full" else needle.base_value or needle.raw],
                                        kind == "base", reading, abs(delta))
                        if best is None or _better(cand, best):
                            best = cand
    if best is not None:
        return best

    # document tier: village + full number anywhere in the gazette
    found = [n.raw for n in needles.numbers if n.full is not None and fast_search(n.full, body)]
    if found:
        # Read the village mention with the most land vocabulary around it.
        vpos, vlen = max(villages[:50], key=lambda v: context(v[0]).relevance)
        return DocMatch(doc_id, "document", vpos, vlen, found, False, context(vpos), None)

    # village tier. A short English name alone is also a common surname or
    # address word, so it needs the taluka in the same gazette.
    if english_only and needles.taluka_pat is not None and not fast_search(needles.taluka_pat, body):
        return None
    vpos, vlen = max(villages[:50], key=lambda v: context(v[0]).relevance)
    return DocMatch(doc_id, "village", vpos, vlen, [], False, context(vpos), None)


def _better(a: DocMatch, b: DocMatch) -> bool:
    """Prefer an exact number over a parent number, then land meaning, then closeness."""
    ka = (not a.via_parent, a.reading.relevance, -(a.distance or 0))
    kb = (not b.via_parent, b.reading.relevance, -(b.distance or 0))
    return ka > kb


_DROPPED = "[\u0ABC\u0ACD\u200c\u200d]*"  # nukta, virama, ZWNJ, ZWJ
# normalised sign -> the original signs it may have come from (see _TRANSLATE)
_SIGN_SOURCES = {"િ": "િી", "ુ": "ુૂ", "ં": "ંઁ"}
_ANUSVARA = "ં"


def _loose_pattern(norm_text: str) -> re.Pattern:
    """Regex over ORIGINAL text that matches whatever normalises to norm_text:
    either digit script, any case, a sign split off by spaces or doubled, the
    dropped virama/nukta, and the spurious vowel before an anusvara."""
    parts = []
    for ch in norm_text:
        if ch == " ":
            parts.append(r"\s+")
            continue
        if _is_mark(ch):
            cls = "[" + re.escape(_SIGN_SOURCES.get(ch, ch)) + "]"
            spurious = r"(?:\s*[ાુ])?" if ch == _ANUSVARA else ""
            parts.append(spurious + r"(?:\s*" + cls + ")+" + _DROPPED)
            continue
        if ch.isdigit() and ch.isascii():
            alt = "[" + ch + ch.translate(_LATIN_TO_GU) + "]"
        elif "a" <= ch <= "z":
            alt = "[" + ch + ch.upper() + "]"
        else:
            alt = re.escape(ch)
        parts.append(alt + _DROPPED)
    return re.compile("".join(parts))


def snippet_from(original: str, norm_body: str, anchor: int, anchor_len: int,
                 highlights: list[re.Pattern], radius: Optional[int] = None) -> str:
    """Cut the original (un-normalised) text around a normalised position.

    Normalising only deletes or merges chars, so we find the hit's k-th
    occurrence in the original with a script/mark-tolerant pattern rather than
    mapping the whole document, then map just the small window around it.
    """
    hit = norm_body[anchor:anchor + anchor_len]
    o_pos = None
    if hit.strip():
        k = norm_body.count(hit, 0, anchor)
        for i, m in enumerate(_loose_pattern(hit).finditer(original)):
            o_pos = m.start()
            if i >= k:
                break
    if o_pos is None:
        o_pos = min(anchor, len(original))
    # original text carries extra marks/spaces; a wider radius gives an excerpt
    radius = (radius or SNIPPET_RADIUS) + 120
    o_start = max(0, o_pos - radius)
    o_end = min(len(original), o_pos + anchor_len + radius)
    window = original[o_start:o_end]
    norm, offsets = normalize_with_map(window)
    if not offsets:
        return ""
    marks: list[tuple[int, int]] = []
    for pat in highlights:
        for m in pat.finditer(norm):
            marks.append((m.start(), m.end()))
    marks.sort()
    merged: list[tuple[int, int]] = []
    for s_, e_ in marks:
        if merged and s_ <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e_))
        else:
            merged.append((s_, e_))

    def orig_end(i_n: int) -> int:
        # include any vowel signs that follow the last kept char
        j = offsets[i_n - 1] + 1
        while j < len(window) and _is_mark(window[j]):
            j += 1
        return j

    pieces: list[str] = []
    cursor = 0
    for s_, e_ in merged:
        a, b = offsets[s_], orig_end(e_)
        pieces.append(window[cursor:a])
        pieces.append("[[" + window[a:b] + "]]")
        cursor = b
    pieces.append(window[cursor:])
    text = _SPACE_RE.sub(" ", "".join(pieces)).strip()
    return ("…" if o_start > 0 else "") + text + ("…" if o_end < len(original) else "")


def build_needles(village: Optional[str], village_gu: Optional[str], taluka: Optional[str],
                  numbers: list[str], taluka_gu: Optional[str] = None,
                  district: Optional[str] = None, district_gu: Optional[str] = None) -> Needles:
    village_pats = [p for p in (needle_regex(village_gu) if village_gu else None,) if p]
    english = needle_regex(village, prefix_ok=False) if village else None
    precheck = [k for k in (normalize(village_gu or "").strip(), normalize(village or "").strip()) if k]
    taluka_pat = needle_regex(taluka, prefix_ok=False) if taluka else None
    return Needles(
        village_pats=village_pats,
        english=english,
        precheck=precheck,
        taluka_pat=taluka_pat,
        taluka_names=[n for n in (_letters_only(taluka or ""), _letters_only(taluka_gu or "")) if n],
        district_names=[n for n in (_letters_only(district or ""), _letters_only(district_gu or "")) if n],
        numbers=[n for n in (number_needle(x) for x in numbers) if n],
    )
