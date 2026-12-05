#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Accuracy of the land matcher on hand-checked record/gazette pairs.

    py -m portal.eval_land_match            (from the project root)
    py -m portal.eval_land_match --strict   (exit 1 on any wrong case: for CI)

Unit tests prove the rules work; this measures how often they are right on
real gazettes. Cases live in portal/eval_cases.json — add one whenever staff
confirm or reject a match. Cases whose gazette is not in the local index are
skipped (the index differs between machines).
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

from portal import land_match as lm

HERE = Path(__file__).resolve().parent


def main(argv: list[str]) -> int:
    cases = json.loads((HERE / "eval_cases.json").read_text(encoding="utf-8"))["cases"]
    db = sqlite3.connect(HERE / "gazettes.db")
    tp = fp = fn = tn = skipped = 0
    for c in cases:
        row = db.execute(
            "SELECT n.body FROM gazettes g JOIN gazettes_norm n ON n.id = g.id WHERE g.uid = ?", (c["uid"],)
        ).fetchone()
        if not row:
            skipped += 1
            print(f"  skip  {c['id']}: gazette not in this index")
            continue
        needles = lm.build_needles(c["village"], c.get("village_gu"), c.get("taluka"), c["numbers"],
                                   taluka_gu=c.get("taluka_gu"), district=c.get("district"),
                                   district_gu=c.get("district_gu"))
        m = lm.match_document(0, row[0], needles)
        got = bool(m and m.tier == "survey")
        want = bool(c["survey_hit"])
        tp += got and want
        fp += got and not want
        fn += want and not got
        tn += not got and not want
        mark = "ok  " if got == want else "WRONG"
        print(f"  {mark} {c['id']}: expected {'survey hit' if want else 'no survey hit'}, "
              f"got {m.tier if m else 'no match'}")
    judged = tp + fp + fn + tn
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    print(f"\n{judged} judged, {skipped} skipped | correct {tp + tn}/{judged} | "
          f"survey-hit precision {precision:.0%}, recall {recall:.0%} | false hits {fp}, missed {fn}")
    return 1 if "--strict" in argv and (fp or fn) else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
