#!/usr/bin/env python3
"""Fill the front page's {{HUB_*}} tokens.

    tools/hub.py dist/index.html dist/season/hub.json basketball/data

index.html is hand-written; the facts on it are not. Football's come from
hub.json (tiebreaker/build.py, write_hub), basketball's from the schedules
the basketball build keeps. Called by tools/assemble.sh.

THE HERO HAS TO SURVIVE THE END OF A SEASON. Both of its panels used to be
markup in the page with a token per team, which can only say what it was
written to say: from the title game on 2026-12-04 until it was found three
weeks later the front page read "Next kickoff: at, no line yet" and gave two
teams a 100% chance of reaching a game already played. So each panel is
written whole here, and one with nothing true to say is left out.

Nothing reads the clock. "The next game" is the first with no result, which
is what keeps two assembles a minute apart byte-identical.
"""
import datetime
import glob
import html
import json
import os
import re
import sys
from zoneinfo import ZoneInfo

e = html.escape
EASTERN = ZoneInfo("America/New_York")


def millions(n):
    return f"{n / 1_000_000:.1f}M" if n else ""


def line(g):
    """The home number, written the way the pick'em writes it: U+2212, and
    the favorite named, because "-7" alone means nothing at a glance."""
    sp = g.get("spread")
    if sp is None:
        return "no line yet"
    if sp == 0:
        return "pick'em"
    return f"{g['home'] if sp < 0 else g['away']} \u2212{abs(sp):g}"


def when(iso, tbd=False):
    """A readable Eastern instant, for before the script runs and instead of
    it. The page rewrites this to the reader's own zone on load; until then
    it says ET, because a time without a zone is a bug. A TBD game carries a
    placeholder hour, so only its date is printed."""
    try:
        t = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return ""
    t = t.astimezone(EASTERN)
    if tbd:
        return t.strftime("%a, %b %-d") + " \u00b7 time TBD"
    return t.strftime("%a, %b %-d, %-I:%M %p ET")


def next_tip(data):
    """The next Big 12 basketball game, men's or women's, or None.

    Next means after the last one with a result, not merely the first
    without: a canceled November game never gets a score, and would otherwise
    be the front page's next game until March."""
    found = []
    for order, (sub, label, href) in enumerate((
            ("", "men\u2019s", "/basketball/schedule.html"),
            ("women", "women\u2019s", "/womens-basketball/schedule.html"))):
        seasons = [p for p in glob.glob(os.path.join(data, sub, "games_*.json"))
                   if re.search(r"games_\d{4}\.json$", p)]
        if not seasons:
            continue
        path = max(seasons)
        games = [g for g in json.load(open(path, encoding="utf-8"))
                 if g.get("start")]
        last = max((g["start"] for g in games if g["final"]), default="")
        ahead = [g for g in games if not g["final"] and g["start"] >= last
                 and g.get("status") not in ("canceled", "cancelled",
                                             "postponed")]
        if not ahead:
            continue
        g = min(ahead, key=lambda x: (x["start"], str(x["id"])))
        try:
            rec = json.load(open(path.replace("games_", "lines_"),
                                 encoding="utf-8")).get(str(g["id"])) or {}
        except (OSError, ValueError):
            rec = {}
        sp = rec.get("spread")
        found.append((g["start"], order, {
            "home": g["home"], "away": g["away"], "kickoff": g["start"],
            "tbd": g.get("tbd"), "neutral": g.get("neutral"),
            "spread": round(float(sp) * 2) / 2 if sp is not None else None,
            "label": f"Next tip-off, {label}", "href": href}))
    return min(found, key=lambda x: x[:2])[2] if found else None


def next_panel(g):
    if not g:
        return ""
    # No datetime on a TBD game, so the page's script has no instant to
    # localize or count down to: the hour behind it is a placeholder.
    iso = "" if g.get("tbd") else g["kickoff"]
    return (f'<a class=readout href="{g.get("href", "/schedule/")}">\n'
            f'      <span class=rolabel>{e(g.get("label", "Next kickoff"))}</span>\n'
            f'      <span class=romain>{e(g["away"])} '
            f'<i>{"vs" if g.get("neutral") else "at"}</i> {e(g["home"])}</span>\n'
            f'      <span class=rosub><b>{e(line(g))}</b> \u00b7\n'
            f'        <time id=nk datetime="{e(iso)}">'
            f'{e(when(g["kickoff"], g.get("tbd")))}</time>'
            f'<span id=nkin class=rocd aria-hidden=true></span></span>\n'
            f'    </a>')


def race_panel(hub):
    won, ccg = hub.get("champion"), hub.get("ccg") or []
    if won:
        label = f"{hub.get('season')} football champion"
        main = e(won["team"])
        sub = (f"<b>{won['score'][0]}\u2013{won['score'][1]}</b> over "
               f"{e(won['over'])} in the title game")
    elif len(ccg) >= 2:
        a, b = ccg[:2]
        sure = a["p"] >= 1 and b["p"] >= 1
        label = "The title game" if sure else "Projected title game"
        main = f"{e(a['team'])} <i>vs</i> {e(b['team'])}"
        sub = ("both berths clinched" if sure else
               f"{round(a['p'] * 100)}% and {round(b['p'] * 100)}% to get there")
    else:
        return ""
    return (f'<a class=readout href="/season/">\n'
            f'      <span class=rolabel>{label}</span>\n'
            f'      <span class=romain>{main}</span>\n'
            f'      <span class=rosub>{sub}</span>\n    </a>')


def tokens(hub, data):
    counts = hub.get("counts") or {}
    att = hub.get("attendance") or {}
    spot = hub.get("spotlight")
    spot_week = (f" in week {spot['week']}"
                 if spot and spot.get("week") is not None else "")
    return {
        "HUB_NEXT": next_panel(hub.get("next") or next_tip(data)),
        "HUB_RACE": race_panel(hub),
        "HUB_SEASON_TAG": ('<span class="tag soon">final</span>'
                           if hub.get("champion") else
                           '<span class="tag live">live</span>'),
        # The week's biggest conference game, as ONE LINE, or nothing at all.
        #
        # It used to be the line plus spot["html"] — the fork, both branches, four
        # percentages and their arrows — plus a note saying where the arrows were
        # measured from and whose opinion they are. All of that is right, and all
        # of it is about 200px of card: on a phone it is the entire bottom row of
        # a front page whose one job is to show all four sections at once. The
        # fork is on /season/ where it has the room. This is the sentence that
        # makes somebody go there.
        #
        # Nothing at all, rather than a heading over a blank: before the season
        # and once every conference game is played there is no next game to point
        # at, and a heading followed by nothing is worse than a card that simply
        # does not have the line.
        #
        # IT SAYS WHICH WEEK, because it is not necessarily this one. The game
        # comes from build.py's next_conf_week_ids — the next week with unplayed
        # CONFERENCE games — and in August that is a month out: this read
        # "Biggest swing this week" over a September 12 kickoff while the season
        # had not started. It stays wrong into the season, too, because the
        # opening weeks are non-conference and the first conference game is week
        # 2. Naming the week is what /season/'s own card does ("Games that
        # matter · week 2"), and the two now agree.
        "HUB_SPOTLIGHT": (
            f"<p class=live-line>Biggest swing{spot_week}: "
            f"<b>{e(spot['away'])}</b> at <b>{e(spot['home'])}</b> &middot; "
            f"{e(spot['when'])} &middot; {spot['total']} points of a title-game "
            f"berth change hands</p>"
            if spot else ""),
        "HUB_SEASON": str(hub.get("season") or ""),
        "HUB_TEAMS": str(counts.get("teams") or ""),
        "HUB_GAMES": str(counts.get("games") or ""),
        "HUB_ATT_SEASONS": str(att.get("seasons") or ""),
        "HUB_ATT_GAMES": f"{att['games']:,}" if att.get("games") else "",
        "HUB_ATT_FANS": millions(att.get("fans")),
    }


def main():
    page, hub, data = sys.argv[1:4]
    s = open(page, encoding="utf-8").read()
    for k, v in tokens(json.load(open(hub, encoding="utf-8")), data).items():
        s = s.replace("{{" + k + "}}", v)
    with open(page, "w", encoding="utf-8") as f:
        f.write(s)


if __name__ == "__main__":
    main()
