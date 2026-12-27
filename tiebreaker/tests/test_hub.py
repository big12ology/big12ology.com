#!/usr/bin/env python3
"""The front page's hero, through a season and out the other side.

    python3 tests/test_hub.py

It was built for the middle of a football season, and the morning after the
title game it read "Next kickoff: at, no line yet" beside two teams with a 100%
chance of reaching a game already played, for three weeks. Every state a year
puts it in is written out here, because the live data only ever shows one.
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import hub  # noqa: E402

FAIL = []


def check(cond, msg):
    if not cond:
        FAIL.append(msg)


def basketball(d, men=(), women=(), lines=None):
    """A data directory in the shape the basketball build keeps."""
    os.makedirs(os.path.join(d, "women"), exist_ok=True)
    for sub, games in (("", men), ("women", women)):
        with open(os.path.join(d, sub, "games_2027.json"), "w") as f:
            json.dump(list(games), f)
    with open(os.path.join(d, "lines_2027.json"), "w") as f:
        json.dump(lines or {}, f)
    # A sidecar that sorts after the real file and must not be read as one.
    with open(os.path.join(d, "games_2027.meta.json"), "w") as f:
        f.write("{}")


def game(i, start, final=False, **kw):
    return {"id": i, "home": f"Home{i}", "away": f"Away{i}", "start": start,
            "final": final, **kw}


KICK = {"home": "Utah", "away": "BYU", "kickoff": "2026-10-31T19:00:00Z",
        "spread": -3.5}
PAIR = [{"team": "Utah", "p": .9}, {"team": "Texas Tech", "p": .62}]
WON = {"team": "Utah", "over": "Texas Tech", "score": [34, 33],
       "date": "2026-12-04"}

with tempfile.TemporaryDirectory() as d:
    basketball(d)
    t = hub.tokens({"season": 2026, "next": KICK, "ccg": PAIR}, d)
    check("Next kickoff" in t["HUB_NEXT"] and "Utah \u22123.5" in t["HUB_NEXT"],
          "midseason: the next kickoff and its line")
    check("90% and 62% to get there" in t["HUB_RACE"], "midseason: the odds")
    check(">live<" in t["HUB_SEASON_TAG"], "midseason: the season is live")

    sure = [dict(p, p=1.0) for p in PAIR]
    t = hub.tokens({"season": 2026, "next": KICK, "ccg": sure}, d)
    check("both berths clinched" in t["HUB_RACE"] and "100%" not in t["HUB_RACE"],
          "clinched: said as clinched, not as 100% and 100%")

    t = hub.tokens({"season": 2026, "ccg": sure, "champion": WON}, d)
    check("2026 football champion" in t["HUB_RACE"]
          and "34\u201333" in t["HUB_RACE"], "after the final: the champion")
    check("to get there" not in t["HUB_RACE"], "after the final: no odds")
    check(">final<" in t["HUB_SEASON_TAG"], "after the final: the season is over")
    check(t["HUB_NEXT"] == "", "nothing next anywhere: no panel, not a blank one")

    # Football done, basketball on: the hero moves to the next tip.
    basketball(d, men=[
        game(1, "2026-11-10T00:00:00Z"),               # never played, no score
        game(2, "2026-12-22T00:00:00Z", final=True),
        game(3, "2026-12-29T00:30:00Z"),
        game(4, "2026-12-28T00:30:00Z", status="canceled")],
        women=[game(5, "2026-12-30T00:30:00Z")],
        lines={"3": {"spread": -11.6}})
    t = hub.tokens({"season": 2026, "champion": WON}, d)["HUB_NEXT"]
    check("Home3" in t and "Next tip-off, men\u2019s" in t,
          "the next tip is the first after the last result, canceled ones out")
    check("Home3 \u221211.5" in t, "with its line, to the half point")
    check(hub.tokens({"next": KICK}, d)["HUB_NEXT"].count("Next kickoff") == 1,
          "football still comes first while it has a game")

    basketball(d, women=[game(6, "2027-01-02T17:00:00Z", tbd=True)])
    t = hub.tokens({}, d)["HUB_NEXT"]
    check("women\u2019s" in t and "time TBD" in t and 'datetime=""' in t,
          "a TBD tip prints a date and gives the script no instant to count to")

    empty = hub.tokens({}, d)
    check(all("None" not in v for v in empty.values()),
          "an empty hub.json prints blanks, never the word None")

page = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
want = {w.split("}}")[0] for w in page.split("{{")[1:]
        if w.startswith("HUB_")}
check(want <= set(empty), f"tokens nothing fills: {want - set(empty)}")

if FAIL:
    print("\n".join("  FAIL " + m for m in FAIL))
    sys.exit(1)
print("OK: midseason, clinched, champion, basketball and empty")
