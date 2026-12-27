#!/usr/bin/env python3
"""What the site says once the championship game has been played.

    python3 tests/test_title_game.py

Most of these pages were written during a season and stopped at who reaches
the game. After it was played the Brief never named a winner, the matchup card
still said "projected" over a finished game, and the feed re-announced both
clinches an hour after the final. Read off 2025, which is complete and will
stay so.
"""
import email.utils
import os
import sys
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import build  # noqa: E402
import feed  # noqa: E402
from test_clinch import load  # noqa: E402

FAIL = []


def check(cond, msg):
    if not cond:
        FAIL.append(msg)


games = load()
systems = build.load_ratings(2026)["systems"]
overrides = build.rules.load_overrides()
final = build.title_game(games)
check(final and final["ccg"], "2025 has a played title game")
won, lost, by = build.title_result(final)
check(won == "Texas Tech" and lost == "BYU", f"2025: {won} over {lost}")

before = [dict(g, completed=False, home_points=None, away_points=None)
          if g.get("ccg") else g for g in games]
check(build.title_game(before) is None, "an unplayed title game is not a result")

after_html = build.build_brief(2025, games, overrides, systems, {}, "")
check("Texas Tech won the Big 12" in after_html and by in after_html,
      "the Brief names the champion and the score")
check("leads the standings" not in after_html,
      "nobody leads a race that is over")
check("won the Big 12" not in build.build_brief(
    2025, before, overrides, systems, {}, ""),
      "and names nobody the day before")

items = ET.fromstring(feed.build_feed(games, 2025, systems)).findall(
    "./channel/item")
kick = build.datetime.datetime.fromisoformat(
    final["start"].replace("Z", "+00:00"))
clinched = [i for i in items if i.findtext("guid").startswith("clinched-")]
check(len(clinched) == 2, f"two berths clinched, the feed has {len(clinched)}")
for i in clinched:
    check(email.utils.parsedate_to_datetime(i.findtext("pubDate")) < kick,
          f"{i.findtext('title')} is dated after the game it is a berth in")
for i in items:
    check(": 0%" not in i.findtext("description") and
          " 0%" not in i.findtext("description"),
          f"{i.findtext('title')} lists a leader with no chance")

if FAIL:
    print("\n".join("  FAIL " + m for m in FAIL))
    sys.exit(1)
print("OK: the Brief, the champion and the feed after the final")
