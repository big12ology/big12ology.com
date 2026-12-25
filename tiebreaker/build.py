#!/usr/bin/env python3
"""Build the Big 12 tiebreaker site.

    python3 build.py            # current season, uses committed data
    python3 build.py 2024       # specific season
    python3 build.py --fetch    # refetch this season's results (one call)
    python3 build.py --fetch --refresh   # ratings, lines, media too (+6 calls)
    python3 build.py --fetch --refresh-lines   # just the market (+1 call)

Writes site/index.html — fully self-contained, no external requests.
"""
import datetime
import html
import hashlib
import json
import os
import re
import shutil
import sys
import zoneinfo

import feed as feed_mod
import facts as facts_mod
import fetch as fetcher
import pickem as pickem_mod

# The pick'em is finished enough to look at and not finished enough to ship:
# the Worker behind /api/* does not exist yet, so every page of it renders an
# error, and privacy.html still promises "no accounts, no cookies". Until both
# are true this section is built only when asked for.
#
#     B12_PICKEM=1 python3 build.py     # with it
#     python3 build.py                  # without, which is what CI does
#
# Off means all of it: no header link, no pages in dist/, no sitemap, and no
# consensus band on the schedule cards — that last one fetches /api/consensus
# on every schedule page view, which would be a request to a 404. Nothing is
# deleted; the flag is the only thing between here and live.
PICKEM_ENABLED = os.environ.get("B12_PICKEM") == "1"
import scorecard as scorecard_mod
import weather as weather_mod
import rotation as rotation_mod
import empire as empire_mod
import swap as swap_mod
import engine
import rules_lite as rules

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(HERE, "site")
# What every page inlines into its <head>: two stylesheets and three script
# tags that must run before first paint. Kept as files rather than as string
# constants in here. Not tidiness — it is the one change that removes a whole
# class of silent bug, and it deduplicates the three that were pasted into
# three templates. See inline() below.
INLINE_DIR = os.path.join(HERE, "inline")

def inline(name):
    """A head fragment read from inline/, to be embedded verbatim in a page.

    THIS IS WHY THEY ARE NOT IN THIS FILE. build.py writes markup three ways
    — .format() templates, f-strings, and constants interpolated into an
    f-string as a value — and the three disagree about braces. In the first
    two a literal brace is written "{{"; in the third it must be single,
    because nothing ever collapses it. CSS and minified JS are almost nothing
    but braces, so a block that moves between the two conventions ships as
    "{{ ... }}", which no browser parses. The page looks built and the
    styling, or the script, is simply absent.

    Text that arrives as a *value* is never re-scanned by either mechanism,
    so a file has no convention at all and cannot be moved into the wrong
    one. tools/verify-dist.py still greps the built pages for an uncollapsed
    brace; after this it should never find one.

    The three script tags were also pasted into three templates apiece, which
    is how a pre-paint bootstrap gets fixed in two places out of three.

    Read at import, not per page: 185 pages inline the same bytes.
    """
    with open(os.path.join(INLINE_DIR, name)) as f:
        text = f.read()
    # Drop only the newline the file ends with, so a block that deliberately
    # ends in blank lines still round-trips byte for byte.
    return text[:-1] if text.endswith("\n") else text

# The schedule section is a sibling of /season/ (this directory's pages,
# published there since 2026-10-20; /tiebreaker/ redirects to it at
# Cloudflare) on the domain, so its pages reach shared assets through
# ../season/.
SCHEDULE_SITE = os.path.join(HERE, "site_schedule")
# The pools — two season-long games under one roof at /pools/, generated here
# like the schedule. It is the one section whose body is not in the file: the
# shells are static and every number in them arrives from /api/* at runtime,
# because a slate, a lock countdown and a leaderboard are per-viewer and
# per-second. Everything around that body — chrome, nav, footer,
# cache-busting — is the same as everywhere.
#
#   /pools/                the two games, and what they are
#   /pools/pickem/         every game, against the spread
#   /pools/survivor/       one team a week, no repeats
#   /pools/account.html    ONE account for both, so it sits at the top
#
# Pages one level down reach shared assets through ../../season/, which is
# what POOLS_UP is for.
POOLS_SITE = os.path.join(HERE, "site_pools")
PICKEM_SITE = os.path.join(POOLS_SITE, "pickem")
SURVIVOR_SITE = os.path.join(POOLS_SITE, "survivor")
# The Kansas City bracket challenge, basketball's alone (worker/src/bracket.js).
BRACKET_SITE = os.path.join(POOLS_SITE, "bracket")
# The sections under /pools/. They share the account chip, and none of them
# has a year archive — year_href() would emit 2025/ and 2024/ links to
# directories that do not exist, on every page.
POOL_SECTIONS = ("pools", "pickem", "survivor", "bracket")

# Enter the survivor pool by this week to be on its leaderboard. The Worker is
# the authority — worker/src/scoring.js RANKED_ENTRY_BY enforces it — and this
# copy exists only so the rules page can state the number. If they ever
# disagree, the rules page is the one that is lying.
SURVIVOR_RANKED_BY = 6

POOLS_UP = "../"          # from /pools/x/ back up to /pools/

# The day the pools open. Only the teaser at /pools/ reads it — nothing gates
# on it, because the gate is which pages assemble.sh publishes, and that is a
# decision a person makes rather than a clock. It is a date and not a
# datetime for the same reason the site never prints a deadline without a
# timezone: "Wednesday" is a promise anyone can keep, and 9am somewhere is
# not.
# The day the pools section opens. Every date the teaser prints is derived
# from this, and pages.yml gates B12_PICKEM on the same day, so moving the
# launch is this line and the one in that workflow — not a hunt through copy.
POOLS_OPEN = datetime.date(2026, 8, 20)

# team -> logo file key (assets in site/logos/, sourced from Wikimedia; BYU is png)
TEAM_KEY = {
    "Arizona": "ariz", "Arizona State": "asu", "Baylor": "bay", "BYU": "byu",
    "Cincinnati": "cin", "Colorado": "cu", "Houston": "hou",
    "Iowa State": "isu", "Kansas": "ku", "Kansas State": "ksu",
    "Oklahoma State": "okst", "TCU": "tcu", "Texas Tech": "ttu",
    "UCF": "ucf", "Utah": "utah", "West Virginia": "wvu",
}


def load_teams():
    p = os.path.join(HERE, "data", "teams.json")
    return json.load(open(p)) if os.path.exists(p) else {}


def load_ratings(year):
    """Ratings, regressed here rather than at the point of use.

    In August most systems have not published for the new season yet and
    fetch falls back to last year's finals — three of four did in 2026.
    Regressing once, at load, is what keeps the odds, the what-if
    favorites and the strength-of-schedule card describing the same teams:
    Rule 6, the same quantity presented the same way everywhere."""
    p = os.path.join(HERE, "data", f"ratings_{year}.json")
    raw = json.load(open(p)) if os.path.exists(p) else {"systems": {}}
    raw["systems"] = engine.regress_stale(raw.get("systems", {}), year)
    return raw


def load_lines(year):
    """{game_id: {spread, over_under, ...}}, normalizing three file shapes.

    Files written before the market capture hold a bare spread number, and
    files from before the books were named hold an integer count where
    `books` now holds a list of per-provider entries. Rather than migrate
    them — they would have to be refetched, and the quota is the scarce
    thing here — wrap the old shapes on read, via book_count/book_names
    where the difference matters."""
    p = os.path.join(HERE, "data", f"lines_{year}.json")
    raw = json.load(open(p)) if os.path.exists(p) else {}
    out = {k: (v if isinstance(v, dict) else {"spread": v})
           for k, v in raw.items()}
    # `as_of` is per record and is not backfilled from the meta sidecar.
    #
    # It used to be: the file was overwritten whole, so one fetch stamp was
    # true of every record in it. Merging (fetch.py) ended that. The file
    # now holds captures of several ages at once — this week at a dozen
    # books, a week 11 game CFBD lined in September, a finished game whose
    # line is frozen where it was — and the sidecar says when the last
    # refresh ran, not when any given record was taken. Backfilling it
    # printed "updated Sep 13, 4:30 PM" under a week 1 closing line that
    # had not been touched since August.
    #
    # So records written before per-record stamps carry no time, and
    # book_src leaves the clause off rather than inventing one. Those are
    # finished games whose line is closed, which is the case where a fetch
    # time was telling the reader least.
    return out


def book_count(ln):
    """How many books are behind an averaged line, whichever shape holds it."""
    b = (ln or {}).get("books")
    return len(b) if isinstance(b, list) else (b or 0)


def book_names(ln):
    """The providers behind an averaged line, [] for files that predate
    the names. Sorted for display: the file keeps CFBD's per-game order,
    which differs game to game, and two disclaimers on one page should not
    disagree about what to call the same pair of books."""
    b = (ln or {}).get("books")
    return (sorted(x["provider"] for x in b if x.get("provider"))
            if isinstance(b, list) else [])


def line_asof(ln):
    """'Aug 25, 4:52 AM ET' — when this line was pulled, or None.

    ET rather than venue-local, because it describes the fetch, not a game;
    it is the clock the site's other promises ("live by 5am ET") are
    already made on."""
    iso = (ln or {}).get("as_of")
    if not iso:
        return None
    try:
        d = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    d = d.astimezone(zoneinfo.ZoneInfo("America/New_York"))
    return f"{_MON[d.month - 1][:3]} {d.day}, {d.strftime('%-I:%M %p')} ET"


# Where a record came from, as fetch.py stamps it, and what to call that
# in a sentence. Records written before the merge carry no `source` and are
# all CFBD, which is what the fallback says.
_LINE_SOURCE = "collegefootballdata.com"

# The longest list of book names a disclaimer will spell out. Past this it
# gives the count alone; see book_src.
_BOOKS_NAMED = 4


def book_src(ln):
    """Where a displayed line came from, said once, the same way everywhere.

    'an average of 11 books (Bally Bet, BetMGM, ...) via the-odds-api.com,
    updated Sep 13, 4:52 PM ET' — with the names and the fetch stamp when
    the files carry them, the bare count when they predate them, and just
    the source when there is no line at all. A single named book is not an
    average of anything, so it gets named instead. HTML-escaped here so
    every call site can drop it into text or a quoted attribute as-is.

    The source is per record rather than per site: the file is merged from
    two of them (fetch.py), so this week's game can be eleven books from
    the-odds-api while a week 11 game on the same page is two from CFBD.
    Naming the wrong one is a small lie in the one sentence whose whole job
    is to say where the number came from."""
    n = book_count(ln)
    src = esc((ln or {}).get("source") or _LINE_SOURCE)
    if not n:
        return f"via {src}"
    upd = line_asof(ln)
    tail = f", updated {upd}" if upd else ""
    all_names = book_names(ln)
    if n == 1:
        return (f"{esc(', '.join(all_names)) or 'one book'} via "
                f"{src}{tail}")
    # Named in full while there were two of them, and still named while
    # the list is short enough to read. Past that the names come off
    # entirely rather than being truncated: book_names sorts
    # alphabetically, so the first four of eleven are Bally Bet, BetMGM,
    # BetOnline.ag and BetRivers, which reads like the four that matter
    # and buries DraftKings and FanDuel in "and 7 more". An arbitrary
    # subset presented as a sample is worse than the count alone, and the
    # count is the part that was load-bearing: how many opinions is this
    # number the average of. The full list is in the file.
    names = ", ".join(all_names) if len(all_names) <= _BOOKS_NAMED else ""
    return (f"an average of {n} books"
            + (f" ({esc(names)})" if names else "")
            + f" via {src}{tail}")


def opener_src(ln):
    """How the 'opened' figure is qualified, or "" when it needs no gloss.

    THE OPENING LINE IS NOT THE SAME BOOKS AS THE LINE ABOVE IT, and on
    most games now it is not even an overlapping set. Openers can only come
    from CFBD: the-odds-api reports what a book is posting and has no
    concept of where it opened, so a record sourced from it carries an
    opener handed down from CFBD's one or two books. Measured 2026-09-13,
    13 of 51 games displayed "an average of 8 books" over an opener that
    none of those eight had reported.

    Printed bare, that reads as the same market at an earlier time, which
    is the one thing it is not. So when the opener came from a different
    set than the line, say how many books it was; when the record's own
    books carry it, the count is already right and nothing is added.
    """
    op = (ln or {}).get("spread_open")
    if op is None:
        return ""
    books = (ln or {}).get("books")
    if not isinstance(books, list):
        return ""
    if any(b.get("spread_open") is not None for b in books):
        return ""          # the line's own books opened it; no gloss needed
    # Carried down from CFBD, so the count and the source travel with it:
    # the record's own books can say neither, because none of them opened
    # anything. Records written before those keys existed still say the
    # opener came from somewhere else, which is the part that matters.
    n = (ln or {}).get("spread_open_books")
    src = (ln or {}).get("spread_open_src")
    short = f" · {n} book" + ("" if n == 1 else "s") if n else " · other books"
    # The count is what fits on the line; the source is what a reader
    # actually wants when the count surprises them, and it only has room
    # on hover. Not load-bearing: the visible text is already true without
    # it, which is the test for putting anything in a title.
    if not src:
        return short
    who = f"{n} book" + ("" if n == 1 else "s") if n else "other books"
    return (f"<span title=\"Opening line from {esc(who)} via "
            f"{esc(src)}, not the books above\">{short}</span>")


def book_table(ln, g, teams):
    """Every book behind the average, folded away until asked for.

    The card leads with the average because that is the number the rest of
    the site reasons about: the slate freezes it, the Lab plots against it,
    the race card ranks by it. But an average is a claim about a spread of
    opinions, and until the market carried more than two books there was
    nowhere to see the spread. Eleven books disagreeing by a point is a
    different fact from eleven books agreeing, and both round to the same
    headline.

    A native <details>, like the tie stories and the Lab's weeks, so it
    works with no script, keyboard-opens, and prints open if somebody
    prints the page. Shut by default: the averages are the answer, and
    this is the working.

    Nothing at all for one book, because there is no distribution to show
    and the note already names it. Records that predate the per-book
    capture hold an integer where the list goes, and book_count reads
    those; they get nothing here either."""
    books = (ln or {}).get("books")
    if not isinstance(books, list) or len(books) < 2:
        return ""
    # WHOSE NUMBER THE COLUMN HOLDS, said in the header, and it is the same
    # team the card's headline names. Stored spreads are home-relative, so
    # printing them raw put "Arizona State -5.9" above a column of +6, +5.5,
    # +6.5: those were Kansas's numbers, correct and about the other team.
    # A reader comparing books against the average should not have to
    # negate in their head, and an unlabelled "spread" column gave them no
    # way to know they had to.
    #
    # The favorite, because that is the side a spread is conventionally
    # quoted from and what the headline above already chose. A pick'em has
    # no favorite, so it falls back to the home team and says so.
    spread = (ln or {}).get("spread")
    ref = g["home"] if (spread or 0) < 0 else g["away"]
    if not spread:
        ref = g["home"]
    other = g["away"] if ref == g["home"] else g["home"]
    flip = 1 if ref == g["home"] else -1
    ra = team_abbr(teams, ref)

    def signed(v):
        # `or 0.0` so a flipped zero prints "0" rather than "-0".
        return f"{(v * flip) or 0.0:+g}"

    rows = []
    for b in sorted(books, key=lambda x: (x.get("provider") or "").lower()):
        sp, ou = b.get("spread"), b.get("over_under")
        hm, aw = b.get("home_ml"), b.get("away_ml")
        rm, om = (hm, aw) if ref == g["home"] else (aw, hm)
        # An em space rather than a hyphen for a number a book did not
        # post: BetOnline.ag and LowVig.ag carry spreads and totals but no
        # moneyline, and a dash in a column of signed numbers reads as one.
        ml = (f"{rm:+g}/{om:+g}" if rm is not None and om is not None
              else "&emsp;")
        rows.append(f"<tr><td>{esc(b.get('provider') or '?')}</td>"
                    f"<td>{'' if sp is None else signed(sp)}</td>"
                    f"<td>{'' if ou is None else f'{ou:g}'}</td>"
                    f"<td>{ml}</td></tr>")
    return (f"<details class=bookbox><summary>"
            f"<span>{len(books)} books</span>"
            f"{icon('chev', 'gi bookchev')}</summary>"
            f"<div class=booktabwrap><table class=booktab>"
            # "ML" rather than both names: teams.json carries the sixteen
            # Big 12 abbreviations and nothing else, so all 46 opponents
            # print in full and "BYU/COLORADO STATE ML" pushed the column
            # off a phone. Truncating to make one is what team_abbr refuses
            # to do, because Colorado and Colorado State collide at three
            # letters and at four. The order is the same as the spread
            # column beside it, the title says so, and no name is invented.
            f"<thead><tr><th>book</th><th>{esc(ra)} spread</th>"
            f"<th>total</th>"
            f"<th title=\"{esc(ref)} / {esc(other)} moneyline\">ML</th>"
            f"</tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div></details>")


# Ours last, deliberately. The four before it are published systems this
# site quotes; the fifth is arithmetic it does itself, and putting it at the
# end keeps the borrowed opinions in the order readers already know them.
MODEL_ORDER = ["SP+", "FPI", "Elo", "SRS", "Big12ology"]
# The four rating systems averaged, and the name the Lab shows for it. Kept
# as a constant because it is both a key in `favorites` and a label on three
# controls. Named rather than described because the list it sits in reads as
# a matchup — the nerds against Vegas — and because the optgroup directly
# beneath it says "In the blend" and lists the four, so the mechanic is still
# on screen for anyone who wants it.
BLEND = "The Nerds"


def model_year(name, systems):
    """The season a rating system's numbers actually come from. Preseason
    that is usually last season: the new year's ratings do not publish until
    late August, and fetch.py falls back a year rather than showing nothing."""
    return ((systems or {}).get(name) or {}).get("year")


def model_label(name, systems):
    """A system's name carries the season behind it — "SP+ (2025)", the same
    way the what-if picker has always labeled them. A bare "SP+" beside a
    2026 schedule reads as a 2026 number, and in August it is not one."""
    y = model_year(name, systems)
    return f"{name} ({y})" if y else name


def market_favorites(games):
    """The market as a model: whoever the spread makes the favorite.

    The Lab was offering four ratings and no line, which is the one opinion
    the site treats as the benchmark everywhere else — the model card scores
    itself against it, the scorecard calls it Vegas, and a reader picking
    winners had no way to say "just take the chalk". The lines are already on
    disk for the slate and the what-if models; this costs nothing to add.

    A pick'em has no favorite to name and is left out, exactly as the
    handicap's pickable_favourite leaves it out.
    """
    out = {}
    for g in games:
        if g.get("ccg") or g["completed"]:
            continue
        sp = (g.get("line") or {}).get("spread")
        if sp is None or sp == 0:
            continue
        out[str(g["id"])] = {
            "team": g["home"] if sp < 0 else g["away"],
            "margin": round(abs(sp), 1),
        }
    return out


def blend_favorites(favorites, games):
    """The four systems averaged into one, the way the race board averages
    them.

    The Lab ran a single rating at a time while the race card and every
    leverage figure on the site run odds.ensemble_margin — an average across
    all four. So the same team's championship chance was quoted twice, from
    two different models, with nothing saying they were different questions:
    23% on the race board and whatever SP+ alone made of it in the Lab.

    Averaging the per-system point margins is exactly what ensemble_margin
    does, so this reproduces the board rather than approximating it.
    favorites_for has already divided each system by its own per_pt scale and
    dropped the sign in favour of naming a team, so the sign is put back
    before averaging and taken off again after.
    """
    by_id = {str(g["id"]): g for g in games}
    out = {}
    for gid, g in by_id.items():
        signed = []
        for m in favorites.values():
            f = m.get(gid)
            if f:
                signed.append(f["margin"] if f["team"] == g["home"]
                              else -f["margin"])
        if signed:
            d = sum(signed) / len(signed)
            out[gid] = {"team": g["home"] if d >= 0 else g["away"],
                        "margin": round(abs(d), 1)}
    return out


def system_margin(s, g, strict=False):
    """One system's expected home margin for a game, in scoring points, or
    None when it has nothing to say. The system's rating gap, its home-field
    bump, its per_pt scale: one rule, used by the favorites, the forecast
    record and the team pages, so the three cannot disagree about a game.

    NO HOME FIELD AT A NEUTRAL SITE, which is not a refinement but the
    difference between right and wrong. Arizona State vs Kansas at Wembley:
    every system rated Arizona State higher, and four of the five printed
    "Kansas" because a bump nobody had earned was added anyway. The market
    had Arizona State by nearly six. The models agreed with it and the card
    did not.

    An opponent the system does not rate (FCS and lower) gets a floor
    rating well below its worst rated team, unless `strict`: the scorecard
    skips those games, because every model picks them and nobody gets
    credit, and the record it grades from has to skip them the same way.
    """
    r, hfa, per = s["ratings"], s["hfa"], s.get("per_pt", 1.0) or 1.0
    hr, ar = r.get(g["home"]), r.get(g["away"])
    if hr is None and ar is None:
        return None
    if strict and (hr is None or ar is None):
        return None
    floor = min(r.values()) - 10 * per
    if hr is None:
        hr = floor
    if ar is None:
        ar = floor
    return (hr - ar + (0.0 if g.get("neutral_site") else hfa)) / per


def favorites_for(games, systems):
    """{system: {game_id: {team, margin}}} for every unplayed game (conference
    and non-conference). Margin is in scoring points and includes the
    system's home-field bump; see system_margin."""
    out = {}
    for name, s in systems.items():
        m = {}
        for g in games:
            if g.get("ccg") or g["completed"]:
                continue
            d = system_margin(s, g)
            if d is None:
                continue
            m[str(g["id"])] = {
                "team": g["home"] if d >= 0 else g["away"],
                "margin": round(abs(d), 1),
            }
        if m:
            out[name] = m
    return out


# Seasons kept online. The live season sits at the root; finished ones get
# their own directory so their URLs never change once the year is over.
ARCHIVE_YEARS = [2025, 2024]
BASE = ""      # "../" while writing an archived season, so assets resolve
LIVE_YEAR = None

# WHO THE FORK LISTS BESIDES THE TWO PLAYING. odds.leverage keeps any team
# moving half a point, which is the right threshold for a module that cannot
# know who is asking. A box on a page is a different budget: in a live week
# most of the league clears half a point on any game — seven teams did on the
# only game of week 2, none of them by a point and a half — so a floor that
# low fills both columns with teams whose swing rounds to nothing. A point to
# be listed, and three at most, which is what fits beside the two the box is
# actually about.
MOVER_FLOOR = 0.01
MOVER_LIMIT = 3


def asset_v(name, root=None):
    """Cache-bust by content. A browser that has app.js in cache will not ask
    the server whether it changed, so a deploy can silently keep running the
    old file — this makes the URL change whenever the bytes do.

    `root` is for assets that do not live in site/. The pick'em keeps its own
    app.js and styles.css in site_pickem/ while still reaching back to
    ../season/ for the shared ones, so the two cannot be resolved against
    the same directory."""
    p = os.path.join(root or SITE, name)
    try:
        h = hashlib.sha1(open(p, "rb").read()).hexdigest()[:8]
    except OSError:
        return name
    return f"{name}?v={h}"


def _archive_digest(y):
    """Everything that can change what a finished season renders to.

    Deliberately wide. A missed input means a stale page nobody is looking
    for, which is the expensive kind of wrong; an extra input means an
    occasional rebuild that was not needed, which costs nine seconds. So this
    takes all of the Python, the engine, the inlined fragments, every shared
    asset the pages reference by content hash, and the season's own data.
    """
    h = hashlib.sha1()
    paths = []
    paths += [os.path.join(HERE, n) for n in sorted(os.listdir(HERE))
              if n.endswith(".py")]
    for d in ("engine", "inline"):
        p = os.path.join(HERE, d)
        if os.path.isdir(p):
            paths += [os.path.join(p, n) for n in sorted(os.listdir(p))]
    # The pages carry ?v=<hash> for these, so their bytes are in the output.
    paths += [os.path.join(SITE, n) for n in sorted(os.listdir(SITE))
              if n.endswith((".css", ".js"))]
    paths.append(os.path.join(SITE, "logos", "SOURCES.json"))
    paths += [os.path.join(HERE, "data", n)
              for n in (f"games_{y}.json", f"ratings_{y}.json", "teams.json")]
    hist = os.path.join(HERE, "history")
    if os.path.isdir(hist):
        paths += [os.path.join(hist, n) for n in sorted(os.listdir(hist))
                  if str(y) in n or n.endswith((".html", ".css"))]
    for p in paths:
        h.update(os.path.relpath(p, HERE).encode())
        try:
            with open(p, "rb") as f:
                h.update(f.read())
        except OSError:
            h.update(b"\0missing")
    return h.hexdigest()


def rebase(html):
    """Point a prebuilt fragment's assets at the shared copies. The tie
    archive is generated once by gen_history.py with paths relative to the
    site root, so an archived season would look for them inside its own
    directory and find nothing."""
    if not BASE:
        return html
    return (html.replace("src='logos/", f"src='{BASE}logos/")
                .replace('src="logos/', f'src="{BASE}logos/')
                .replace("src=logos/", f"src={BASE}logos/"))


def rebase_from(html, old, new):
    """Repoint asset paths in an already-rendered body from one base to
    another.

    The bodies are built once, with the season's own base, and the schedule
    section then serves the same HTML from a sibling path — so its marks have
    to be walked from `old` to `new` rather than left pointing at a directory
    that does not exist under /schedule/."""
    if old == new:
        return html
    for attr in ("src", "href"):
        for q in ("'", '"', ""):
            html = html.replace(f"{attr}={q}{old}logos/",
                                f"{attr}={q}{new}logos/")
    # The team pages live beside the marks, under the tiebreaker root, and
    # team_name links to them from the same base the marks are drawn from:
    # "team/" in the live season, "<year>/team/" in an archived one. Walk
    # those the same way, or every name on a schedule page points into a
    # team/ directory that /schedule/ does not have.
    for prefix in ("team/", f"{SEASON}/team/"):
        for q in ("'", '"', ""):
            html = html.replace(f"href={q}{old}{prefix}",
                                f"href={q}{new}{prefix}")
    return html


# One footer for every page on the domain: credits, disclaimer, Privacy and
# the address. Nothing else. It had drifted into five variants, each carrying
# whatever links that page happened to have — data.json, standings.csv, RSS,
# GitHub, section nav — and a footer that differs per page stops being chrome
# and starts being content.
#
# Every link here is root-relative or absolute, deliberately: no {BASE}, so the
# same string is correct at every depth and in both sections. The four
# hand-written pages (hub, attendance, privacy, 404) carry this same markup
# with a {{BUILD_STAMP}} token that assemble.sh fills in.
#
# The RSS feed lost its footer link but keeps <link rel=alternate> in the head,
# so readers still discover it.
POLICY_URL = ("https://s3.amazonaws.com/big12sports.com/documents/2025/11/4/"
              "Big_12_Football_2024_Tiebreaker_Policy.pdf")


def footer(asof=""):
    """The stamp is left as a {{BUILD_STAMP}} token for assemble.sh to fill.

    `asof` is for a page whose numbers are older than its build, and goes in
    ahead of the stamp: "ratings last fit October 6". The stamp says when the
    page was made, which on most pages is when its contents changed and on
    The Model is not. The ratings are refitted on Tuesdays and the page is
    rebuilt many times a day, so without this it read "updated" this
    afternoon over numbers from last week.

    Stamping it here instead put two different times on the domain — the
    generated pages said 00:56 and the hand-written ones 00:57, because the
    build and the assemble are separate steps a minute apart. One substitution
    at assemble time is the only way all 37 pages can agree. It also stops the
    committed site/ output from churning on a timestamp every build.

    Two rows, and it takes editing to keep them at two. Every clause here is
    load-bearing — the data license, the policy the whole tracker implements,
    the mark provenance, the non-affiliation — so the length is spent on
    wording rather than on dropping one: "provenance in SOURCES.json" became
    the link alone, "A Big12ology project" went because the domain already
    says so, and the disclaimer stopped saying "conference and team marks"
    when "marks" covers both. Anything added here should buy its line.

    ESPN joined collegefootballdata.com on 2026-09-05, when the Worker's score
    sweep began reading finals off ESPN's scoreboard to shorten the wait
    between a game ending and CFBD carrying it. The attendance section had
    been reading ESPN for crowd figures before that and this line had never
    said so, so the clause was overdue on its own account.

    The four hand-written pages — index.html, privacy.html, 404.html and
    attendance/index.html — carry this footer as literal HTML. Nothing checks
    that they still match, so a change here is four edits, not one.
    """
    # The token must sit in a plain string: inside an f-string, {{ }} would
    # collapse to single braces and assemble.sh would never match it.
    return ('<footer class=b12-footer>Results from '
            '<a href="https://collegefootballdata.com">'
            'collegefootballdata.com</a> and '
            '<a href="https://www.espn.com/college-football/scoreboard">'
            'ESPN</a> · procedure per the '
            f'<a href="{POLICY_URL}">official Big 12 tiebreaker policy</a> · '
            'marks via Wikimedia Commons '
            '(<a href="/season/logos/SOURCES.json">SOURCES.json</a>) · '
            # In a span of its own so assemble.sh's one-footer check can set
            # it aside: this clause is the one thing a page may add, and
            # everything around it still has to match every other page.
            + (f'<span class=b12-asof>{esc(asof)} · </span>' if asof else '') +
            'updated {{BUILD_STAMP}}.<br>'
            'Not affiliated with the Big 12 Conference; marks belong to their '
            'owners, shown for identification only. · '
            '<a href="/privacy">Privacy</a> · '
            '<a href="mailto:dept@big12ology.com">dept@big12ology.com</a>'
            '</footer>')


def year_href(y, page, year):
    """The same page you are on, in season `y`.

    Changing the season should change the data, not the subject: from the
    2026 rotation, 2024 means the 2024 rotation. Every page exists in every
    season directory, so this can name `page` unconditionally.

    Deliberately not BASE. BASE is the *asset* base, and under /schedule/ it
    points back at ../season/ for the shared stylesheet and marks — the
    year pills inherited it and threw you into the tracker's Brief. What is
    wanted is the season base: the live season sits at the section root,
    archived ones one directory below it.
    """
    up = "" if year == LIVE_YEAR else "../"
    return f"{up}{page}" if y == LIVE_YEAR else f"{up}{y}/{page}"


# Where each section is published. The football tracker's pages are written
# to tiebreaker/site/ and served at /season/ since 2026-10-20, when "Season"
# replaced "Tiebreaker" in the masthead; a Cloudflare redirect rule sends
# /tiebreaker/* to /season/*, so old links still land.
SECTION_PATH = {"tiebreaker": "season"}


def section_href(section, year):
    """Another section, same season.

    The sections do not share page names — the tracker has eight pages, the
    schedule three — so this lands on the section's front page rather than
    inventing a counterpart. Keeping the year is the part that matters:
    switching sections from 2024 used to land on the live season.

    Root-relative, like the rest of the masthead, so a local preview stays
    local.
    """
    path = SECTION_PATH.get(section, section)
    return f"/{path}/" if year == LIVE_YEAR else f"/{path}/{year}/"


# Which sport a section belongs to, for the masthead's two rows. Attendance
# and the pools are football's: neither covers another sport yet.
SPORT_OF = {"tiebreaker": "football", "schedule": "football",
            "attendance": "football", "pools": "football", "pickem": "football",
            "survivor": "football", "basketball": "basketball",
            "basketball-schedule": "basketball",
            "basketball-attendance": "basketball",
            "wbasketball": "wbasketball",
            "wbasketball-schedule": "wbasketball",
            "wbasketball-attendance": "wbasketball",
            # Basketball's game; app.js swaps in the women's chrome when the
            # page is in the women's league.
            "bracket": "basketball"}


def topbar(section, year, base="", acct=False):
    """The masthead, one copy for every page that has one: the site and its
    sports, Football, Men's Basketball and Women's Basketball. A sport's own
    sections are not here; they are tabs on the bottom edge of that sport's
    header (section_tabs, drawn by tracker_top), so the order down the page
    reads sport, then section, then page. They used to be a second dark row
    up here, styled like chrome, and readers took the big header and its page
    pills for the whole section and never found Schedule or Attendance. The
    hand-written pages (index, privacy, 404, attendance) carry the same
    markup as literal HTML.

    `acct` reserves the signed-in chip. It is emitted empty and filled by
    pickem/app.js once /api/me answers; leaving the box in the markup keeps
    the row from reflowing when it does, and stops a signed-in reader seeing
    "Sign in" for the length of a request."""
    sport = SPORT_OF.get(section)

    def a(label, href, on):
        return f'<a{" class=on" if on else ""} href="{href}">{label}</a>'

    return (f'<nav class=b12-topbar><a class=b12-brand href="/" '
            f'aria-label="Big12ology home"><picture>'
            f'<source srcset="{base}brand/big12ology-compact-dark.svg" '
            f'media="(prefers-color-scheme: dark)">'
            f'<img src="{base}brand/big12ology-compact-dark.svg" '
            f'alt="Big12ology"></picture></a>'
            # Each sport keeps its own seasons, so a year only carries across
            # within one: from a basketball page, Football is the live season.
            + a("Football", section_href("tiebreaker", year)
                if sport == "football" else "/season/", sport == "football")
            + a("Men\u2019s Basketball", "/basketball/", sport == "basketball")
            + a("Women\u2019s Basketball", "/womens-basketball/",
                sport == "wbasketball")
            + '<span class=b12-right>'
            + ('<span class=b12-acct hidden></span>' if acct else '')
            + '<span class=b12-theme></span></span>'
            '</nav>')


def section_tabs(section, year):
    """A sport's sections, as tabs on the bottom edge of its header: the
    current one underlined, the page pills under the header being that
    section's pages. Empty outside a sport (the hub, privacy)."""
    sport = SPORT_OF.get(section)

    def a(label, href, on):
        return f'<a{" class=on aria-current=page" if on else ""} href="{href}">{label}</a>'

    if sport == "football":
        # Attendance and the pick'em keep no per-year directories (attendance
        # has a season picker on one page, and the pick'em only ever plays
        # the current week), so both are linked flat rather than through
        # section_href, which would invent /pools/2024/. The pools link is
        # always there: /pools/ is a real page whether the section is on or
        # showing its Coming Soon page.
        items = [("Season", section_href("tiebreaker", year),
                  section == "tiebreaker"),
                 ("Schedule", section_href("schedule", year),
                  section == "schedule"),
                 ("Attendance", "/attendance/", section == "attendance"),
                 ("Pools", "/pools/", section in POOL_SECTIONS)]
        label = "Football"
    elif sport in ("basketball", "wbasketball"):
        # The two basketball sections are one design at two addresses.
        root = "/basketball/" if sport == "basketball" else "/womens-basketball/"
        key = "basketball" if sport == "basketball" else "wbasketball"
        items = [("Season", root, section == key),
                 ("Schedule", f"{root}schedule.html",
                  section == f"{key}-schedule"),
                 ("Attendance", f"{root}attendance.html",
                  section == f"{key}-attendance"),
                 # The pools pages are shared; the league picks the sport.
                 ("Pools", "/pools/?league=" + ("mbb" if sport == "basketball"
                                                else "wbb"),
                  section == "bracket")]
        label = ("Men\u2019s basketball" if sport == "basketball"
                 else "Women\u2019s basketball")
    else:
        return ""
    return (f'<nav class=b12-tabs aria-label="{label} sections">'
            + "".join(a(*it) for it in items) + '</nav>')


def load_marks():
    """team -> its entry in logos/SOURCES.json, which is both the registry
    and the provenance record. Conference and non-conference alike: a
    matchup row shows two teams and should not present them two ways."""
    p = os.path.join(SITE, "logos", "SOURCES.json")
    if not os.path.exists(p):
        return {}
    return {e["team"]: e for e in json.load(open(p)) if e.get("team")}


MARKS = load_marks()


def logo_img(team, size=20):
    e = MARKS.get(team)
    if not e:
        return ""
    if e.get("usable") is False:
        # A mark we deliberately do not have. Saying so beats a silent gap,
        # which reads as an oversight, and beats showing something that is
        # not the team's mark. The label carries the reason for screen
        # readers; title carries it for everyone else.
        why = e.get("note") or "no freely-licensed mark is available"
        label = f"No logo for {team} — {why}."
        return (f"<span class='mark nomark' role=img aria-label=\"{esc(label)}\" "
                f"title=\"{esc(label)}\">!</span>")
    ext = (e.get("ext") or ".svg").lstrip(".")
    return (f"<img class=mark src='{BASE}logos/{e['key']}.{ext}' alt='' "
            f"width={size} height={size} loading=lazy>")


def team_color(teams, team, fallback="#888888"):
    c = (teams.get(team) or {}).get("color") or fallback
    return c


# Reaching the championship game is not a win percentage, and coloring it
# with one said something false. Two teams out of sixteen play in it, so the
# BASELINE is 2/16 — 12.5%, not 50%. A team sitting on 12.4% is exactly
# average and was being painted the same deep red as a team on 1%, while
# 30.9% — second in the league and comfortably in the race — looked like a
# failing grade.
#
# So the ramp runs on the ratio to that baseline rather than on the raw
# probability: 1.0x is the neutral yellow and it climbs from there. The hue
# stops are the ones winpct_color already uses, so the two curves still look
# like the same family even though they measure different things.
TEAM_COUNT = 16          # two of sixteen reach the title game
CCG_ANCHORS = [(0.0, 0), (0.35, 12), (0.7, 30), (1.0, 45), (1.6, 72),
               (2.5, 100), (3.5, 128), (5.0, 152), (8.0, 168)]


def ccg_color(p, teams, spots=2):
    """Color for a probability of reaching a `spots`-team game from `teams`."""
    if not teams:
        return winpct_color(p)
    base = spots / float(teams)
    r = (p or 0.0) / base if base else 0.0
    a = CCG_ANCHORS
    h = a[-1][1]
    if r <= a[0][0]:
        h = a[0][1]
    else:
        for i in range(1, len(a)):
            if r <= a[i][0]:
                t = (r - a[i - 1][0]) / (a[i][0] - a[i - 1][0])
                h = a[i - 1][1] + t * (a[i][1] - a[i - 1][1])
                break
    s = 100 - (h / 45) * 35 if h < 45 else 65
    return f"hsl({round(h)} {round(s)}% var(--pctl))"


# Win-percentage color curve — same visual language as the attendance
# tracker's fill gradient, mapped to the 0..1.000 win% domain with the
# resolution concentrated at the top. Kept in sync with winPctColor in
# site/app.js.
WINPCT_ANCHORS = [(0.0, 0), (0.30, 20), (0.45, 45), (0.60, 75),
                  (0.70, 95), (0.80, 118), (0.90, 140), (1.0, 168)]


def winpct_color(p):
    a = WINPCT_ANCHORS
    h = a[-1][1]
    if p <= a[0][0]:
        h = a[0][1]
    else:
        for i in range(1, len(a)):
            if p <= a[i][0]:
                t = (p - a[i - 1][0]) / (a[i][0] - a[i - 1][0])
                h = a[i - 1][1] + t * (a[i][1] - a[i - 1][1])
                break
    s = 100 - (h / 45) * 35 if h < 45 else 65
    return f"hsl({round(h)} {round(s)}% var(--pctl))"


def whole_pct(p):
    """A whole-number percent that never prints as nothing. The fork cells
    and the upset tags round to the digit, and a team at three in ten
    thousand is "<1%", not "0%": the zero is reserved for a proof, and
    these cells carry none. See fmt_prob."""
    if p < 0.005:
        return "&lt;1%"
    if 0.995 < p < 1:
        return "&gt;99%"
    return f"{p * 100:.0f}%"


def fmt_prob(p, out=False):
    """`out` is the proof, not the number. Zero of 40,000 simulated seasons
    is a sample that found no path, and a strict-arithmetic "alive" beside a
    printed 0% is the site contradicting itself (Colorado and West Virginia,
    2026-10-23). The floor says what the sample can say: under the digit
    shown. Only an eliminated team, proven out, prints the zero, and the
    callers that can know that pass it."""
    if out:
        return "0%"
    if p >= 0.9995:
        return "100%"
    if p < 0.001:
        return "&lt;0.1%"
    # One decimal, always. The trailing zero was being stripped, so a column
    # of these read 6.6, 6, 5.6, 5.3 — the digits stopped lining up and 6%
    # looked like a different kind of measurement from 6.6%. Tabular figures
    # only align if every number has the same shape.
    return f"{p * 100:.1f}%"



# The three pages the projected championship matchup belongs on. It used to
# ride the shared top, which put it on the rules explainer, the tie archive,
# the cut line, the ladder and the Lab — pages that are either about how the
# procedure works or about a season other than this one. On those it is a
# headline with no story under it, and it pushed each page's actual subject
# below the fold.
#
# The Brief, The Race and The Standings are the three that are about who is
# playing for the title, which is what the card says.
MATCHCARD_PAGES = {"index.html", "race.html", "standings.html"}


def title_game(games):
    """The championship game once it has been played, or None.

    The season's last game, and the one most of these pages were written
    before: they stop at who reaches it. After it, "projected" and "leads the
    standings" are about a race that has a winner."""
    return next((g for g in games if g.get("ccg") and g["completed"]
                 and rules.has_score(g)), None)


def title_result(g):
    """(winner, loser, "34–33") for a played championship game."""
    w = rules.winner(g)
    loser = g["away"] if w == g["home"] else g["home"]
    hi, lo = sorted((g["home_points"], g["away_points"]), reverse=True)
    return w, loser, f"{hi}&ndash;{lo}"


def matchcard_for(fname, year, ctx):
    """The matchup card, on the pages that are about the matchup.

    Live season only. An archived year's card is a settled fact wearing the
    word "projected", and the season it describes finished months ago; the
    archive pages that want that answer state it in their own prose.
    """
    if year != LIVE_YEAR or fname not in MATCHCARD_PAGES:
        return ""
    return ctx["matchcard"]


def tracker_top(year, active, matchcard="", section="tiebreaker", page="",
                up="", yearpills=True, subnavon=True):
    """The one top: header bar, pill row, matchup card. Styled entirely by
    brand.css (.b12-head/.subnav) — no page may restyle these.

    `page` is the file being built, "" for a section's front page; the year
    pills carry it, so a season switch keeps the view.

    `yearpills` is not decoration. year_href() assumes every section has a
    directory per archived season, and the pick'em has none — there is no 2024
    pick'em and never will be. Left on, every page would carry two links to
    directories that do not exist.

    `subnavon` is the same argument for the row of section pills. The Coming
    Soon page is the only thing at /pickem/ while the section is dark, so its
    four pills would all be links to pages that are not there."""
    meta = SECTIONS[section]
    years = "" if not yearpills else "".join(
        (f"<span class=yron>{y}</span>" if y == year else
         f"<a href='{up}{year_href(y, page, year)}'>{y}</a>")
        for y in [LIVE_YEAR] + ARCHIVE_YEARS)
    blurb = (meta["live"] if year == LIVE_YEAR
             else meta["past"].format(year=year))
    tabs = section_tabs(section, year)
    return f"""<header class="b12-head{' tabbed' if tabs else ''}">
  <div class=hwrap>
    <div>
      <h1>{meta["title"]} <span class=yrpills>{years}</span></h1>
      <p>{blurb}</p>
    </div>
  </div>
  {tabs}
</header>
{subnav(active, section, up) if subnavon else ''}
<main id=main tabindex="-1">
{icon_sprite()}
{matchcard}"""


# Ordered the way someone actually reads the season: the summary, then the
# race, then where everyone stands, then the toys. Every label takes "The" —
# a name that only works without it is a sign the page needs a better name.
# Two sections now, because three of these pages were never about breaking
# ties: the schedule, the draw and the rotation are about the shape of an
# unbalanced sixteen-team season. They live at /schedule/ and reach back to
# ../tiebreaker/ for the shared marks and stylesheet rather than carrying a
# second copy of them.
SECTIONS = {
    "tiebreaker": {
        "title": "Big 12 Football",
        "live": ("Unofficial fan tool. Applies the official Big 12 "
                 "tiebreaking procedures to live results after every game."),
        "past": ("The {year} season as it finished, with the official "
                 "tiebreaking procedures applied to the final results."),
    },
    "schedule": {
        "title": "Big 12 Football Schedule",
        "live": ("Who plays whom, who misses whom, and what the unbalanced "
                 "draw is worth. Nine conference games out of a possible "
                 "fifteen."),
        "past": ("The {year} conference schedule: every result by week, who "
                 "never met, and what the draw was worth."),
    },
    "bracket": {
        "title": "Big 12 Bracket Challenge",
        "live": ("Pick every game in Kansas City before the first tip. A "
                 "round is worth 1, 2, 4, 8 and 16 points a game; a perfect "
                 "bracket is 60."),
        "past": "The {year} bracket challenge.",
    },
    "survivor": {
        "title": "Big 12 Survivor",
        "live": ("One team a week, picked to win outright. Never the same "
                 "team twice. Lose once and your run is over."),
        "past": "The {year} survivor pool.",
    },
    "pools": {
        "title": "Big 12 Pools",
        "live": ("Two season-long games, one account. Pick every game "
                 "against the spread, or pick one team a week and never "
                 "the same team twice."),
        "past": "The {year} pools.",
    },
    "pickem": {
        "title": "Big 12 Pickem",
        "live": ("Pick every Big 12 game against the spread. One line for "
                 "everyone, frozen when the week is published; the whole "
                 "slate locks at the first kickoff."),
        # Never rendered — the pick'em has no archived seasons — but
        # tracker_top reads it unconditionally.
        "past": "The {year} pick'em.",
    },
}

SCHEDULE_PAGES = {"schedule.html", "matrix.html", "draw.html", "rotation.html"}

# The subset that used to answer at /tiebreaker/ and now lives under
# /schedule/. Only these get a redirect left behind: a "moved" page for an
# address that never existed sends a reader somewhere they were not, and
# leaves the next person looking for a move that never happened.
MOVED_TO_SCHEDULE = {"schedule.html", "draw.html", "rotation.html"}

SUBNAV_LINKS = [("brief", "./", "The Brief"),
                ("race", "race.html", "The Race"),
                ("standings", "standings.html", "The Standings"),
                ("tracker", "lab.html", "The Lab"),
                ("teams", "teams.html", "The Teams"),

                ("cutline", "cutline.html", "The Cut Line"),
                ("ladder", "ladder.html", "The Ladder"),
                ("how", "how.html", "The Rules"),
                ("model", "model.html", "The Model"),
                ("empire", "empire.html", "The Empire"),
                ("history", "history.html", "The Archive")]

SCHEDULE_NAV = [("schedule", "./", "The Schedule"),
                ("matrix", "matrix.html", "The Matrix"),
                ("draw", "draw.html", "The Draw"),
                ("rotation", "rotation.html", "The Rotation")]

# The Card is your own picks and The Board is everyone's, which is the only
# distinction a player needs. The account page is deliberately absent: it is
# reached from the chip in the masthead, and a nav slot that says "Account"
# on a page most readers never sign into is a slot wasted.
#
# One row per game, and only that game's own pages in it — the same shape
# every other section has. The first attempt hung each game's tabs off a
# shared two-game switcher, which put "The Pools" in a row directly under the
# "Pools" link in the topbar and mixed two levels of navigation in one strip.
# Crossing from the pick'em to the survivor pool goes through /pools/ in the
# topbar, exactly as crossing from the tiebreaker to the schedule does.
#
# Relative hrefs, like every other nav: each of these is rendered at exactly
# one depth, so "card.html" always means the same file.
# The trailing entry in each is the OTHER GAME, not a tab of this one. Getting
# from the survivor board to the pick'em slate meant going up to /pools/ and
# back down, which is three clicks to move between two things a player is
# playing at the same time. A "~" key marks it: it can never match `active`,
# so it never renders as the current tab, and subnav() gives it its own class.
# The Card is your own picks, The Grid is everyone's, and The Board is the
# standing those picks produced. That is the reading order of the section and
# it is the order of the tabs.
PICKEM_NAV = [("slate", "./", "The Slate"),
              ("card", "card.html", "The Card"),
              ("grid", "grid.html", "The Grid"),
              ("board", "board.html", "The Board"),
              ("rules", "rules.html", "The Rules"),
              ("~cross", "../survivor/", "Survivor \u2192")]

SURVIVOR_NAV = [("survivor", "./", "The Pick"),
                ("svpool", "pool.html", "The Pool"),
                ("svrules", "rules.html", "The Rules"),
                ("~cross", "../pickem/", "Pickem \u2192")]

# The two games, for the pages that sit above both of them at /pools/. The
# hub does not use it — its body is two large cards saying the same thing —
# but the account page does, because it is the one page a player lands on
# from the masthead with no way back into either game.
POOLS_NAV = [("slate", "pickem/", "Pickem"),
             ("survivor", "survivor/", "Survivor"),
             ("bracket", "bracket/", "Bracket")]

# The bracket challenge's two pages, and the way back to the season-long game.
BRACKET_NAV = [("bracket", "./", "The Bracket"),
               ("bkrules", "rules.html", "The Rules"),
               ("~cross", "../pickem/", "Pickem \u2192")]


def nav_for(section):
    return {"schedule": SCHEDULE_NAV,
            "pickem": PICKEM_NAV,
            "survivor": SURVIVOR_NAV,
            "bracket": BRACKET_NAV,
            "pools": POOLS_NAV}.get(section, SUBNAV_LINKS)


def subnav(active, section="tiebreaker", prefix=""):
    """`prefix` lifts the links for pages that sit a directory deeper. The
    hrefs are relative, so from /schedule/game/ a bare "matrix.html" points
    at a file that does not exist — and does it silently."""
    def cls(key):
        # "~" is a hop to a different section rather than a tab of this one.
        if key.startswith("~"):
            return "cross"
        return "on" if key == active else "off"
    links = "".join(
        f"<a href={prefix}{href} class={cls(key)}>{label}</a>"
        for key, href, label in nav_for(section))
    return f"<nav class=subnav>{links}</nav>"


def simulate_week(games, systems, overrides, track, cond_track=None):
    """The baseline run, and two readings of every game it tracks.

    WHAT A RESULT DOES and WHAT IT TEACHES are different numbers, and this
    site needs both. `_lev` asserts each result and runs the season around
    it — the honest answer to "how much does this game matter", and the
    number the Lab has always shown. `_lev_cond` filters the baseline run to
    the seasons the home side won, which folds in the re-rating a result
    would justify — the honest answer to "what will the board say on Sunday".

    Both ride on the sims dict because that is already threaded to every
    caller that wants them, and everything walking it either checks shape or
    skips the underscore keys. Same reason simulate() puts "_n" there.

    `cond_track` widens the SECOND reading without touching the first. The
    causal one costs two runs per game, so it stays on the week ahead; the
    conditional one is a filter over the baseline run and costs nothing per
    game, so the team pages can have it for every game left in the season.
    Recording more outcomes does not move the run: checked, the baseline
    odds are identical to the last decimal with five games tracked or 69.
    """
    sims = engine.simulate(games, systems, overrides,
                           track=cond_track or track)
    if track:
        sims["_lev"] = engine.causal_leverage(
            games, systems, overrides, track)
    if track or cond_track:
        sims["_lev_cond"] = engine.leverage(sims, games)
    return sims


def leverage_of(sims):
    """What the tracked games DO, biggest first."""
    return (sims or {}).get("_lev") or []


def leverage_cond_of(sims):
    """What they would TEACH, keyed by game id. Preview pages only."""
    return {str(e["game"]["id"]): e
            for e in ((sims or {}).get("_lev_cond") or [])}


def next_conf_week_ids(games):
    """Game ids for the next week that still has unplayed conference games."""
    rem = [g for g in games if g["conference_game"] and not g.get("ccg")
           and not g["completed"]]
    if not rem:
        return [], None
    wk = min(g["week"] for g in rem)
    return [g["id"] for g in rem if g["week"] == wk], wk


def fork_block(g, lev, sims, teams, compact=False):
    """THE FORK. Two results, two teams, four numbers — the shape of the
    question a preview is actually asked.

    ONE renderer for both places this appears. The race page's leverage list
    and the game page's race card were describing the same four numbers two
    different ways: a sentence carrying two of them there, this grid here.
    Same data, same design, one function — a reader who learns to read it on
    one page has learned to read it on the other.

    Each cell says what the result MOVES as well as where it lands, because
    a probability with no baseline is a number without a verb: 33% means
    nothing until you know they were on 23%.

    THE REST OF THE LEAGUE IS IN THE SAME BOXES, under a rule. It was a line
    of its own below the fork, which could give a third party its two
    endpoints but not what either one MEANS: 11%/12% is a pair of numbers
    with no verb, and the reader had to hold the column headings in their
    head to work out which was which. Inside the branch it is asking about,
    a team gets the same three things the two playing get — where it lands,
    which way that is, and by how much — and nothing has to be remembered
    from one line to the next. The rule is there because "playing" and
    "watching" are different kinds of fact, not different amounts of one.
    """
    pair = lev.get("pair") or {}
    if len(pair) != 2:
        return ""
    playing = (g["home"], g["away"])
    rest = [m for m in (lev.get("movers") or [])
            if m[0] not in playing and abs(m[1]) >= MOVER_FLOOR][:MOVER_LIMIT]

    def cell(t, p):
        now = (sims.get(t) or {}).get("p_ccg")
        delta = ""
        if now is not None:
            dv = (p - now) * 100
            # ROUNDED, THEN JUDGED. A third of a point is a move to the
            # subtraction and not to a reader, and printing it as "up 0"
            # reads as a bug in the page rather than as a small number. The
            # dash is the honest glyph for it: the result touches this team,
            # but not by anything worth a digit.
            n = round(abs(dv))
            way = "flat" if not n else ("up" if dv > 0 else "down")
            arrow = ("&mdash;" if not n
                     else ("&#9650;" if dv > 0 else "&#9660;"))
            delta = (f"<span class='forkd {way}'>{arrow}"
                     f"{n if n else ''}</span>")
        return (f"<div class=forkcell><span class=forkteam>"
                f"{team_name(t)}</span>"
                f"<b class=forkp>{whole_pct(p)}</b>{delta}</div>")

    cols = []
    for side in playing:
        branch = 0 if side == g["home"] else 1
        cells = [cell(t, pair[t][branch]) for t in playing]
        if rest:
            cells.append("<div class=forkrest>" + "".join(
                cell(t, pw if branch == 0 else pl)
                for t, _d, pw, pl in rest) + "</div>")
        cols.append(
            f"<div class=forkcol style='--fc:{team_color(teams, side)}'>"
            f"<div class=forkhead>If {esc(side)} wins</div>"
            f"{''.join(cells)}</div>")
    cls = "forkgrid compact" if compact else "forkgrid"
    return f"<div class='{cls}'>{''.join(cols)}</div>"


def teach_block(g, lev, cond, teams):
    """THE SECOND STEP, and only a preview page gets it.

    The fork above asserts a result and runs the season around it, so it
    answers what the game DOES. A reader on a preview page is also asking
    something the fork cannot answer: what will this page say on Sunday?
    Those differ, because a win is not only an event, it is evidence. Beat
    Arizona and the model does not merely bank the win — it revises upward
    how good it thinks BYU is, and a better BYU wins more of the eight games
    after it.

    That revision is exactly what leverage() measures and causal_leverage()
    refuses to. So both are computed and both are shown: the fork for the
    result, this for the belief, and the signed number between them for what
    the game teaches, which is a quantity nothing on the site had a name for.

    IT DISAPPEARS WHEN IT IS NOTHING, which is most of the season. The gap
    is a pure function of how unsure the ratings still are: worth four
    points of BYU's swing in week 2 with nothing played, and under one by
    November. A block explaining a difference of zero is a block explaining
    nothing, so a tenth of a point of teaching is no block at all.
    """
    pair = (lev or {}).get("pair") or {}
    cpair = (cond or {}).get("pair") or {}
    if len(pair) != 2 or len(cpair) != 2:
        return ""
    playing = (g["home"], g["away"])
    if max(abs(cpair[t][b] - pair[t][b])
           for t in playing for b in (0, 1)) < 0.01:
        return ""
    cols = []
    for side in playing:
        branch = 0 if side == g["home"] else 1
        cells = []
        for t in playing:
            p = cpair[t][branch]
            dv = (p - pair[t][branch]) * 100
            n = round(abs(dv))
            way = "flat" if not n else ("up" if dv > 0 else "down")
            sign = "&mdash;" if not n else ("+" if dv > 0 else "&minus;")
            cells.append(
                f"<div class=forkcell><span class=forkteam>"
                f"{team_name(t)}</span>"
                f"<b class=forkp>{whole_pct(p)}</b>"
                f"<span class='forkd {way}'>{sign}{n if n else ''}</span>"
                f"</div>")
        cols.append(
            f"<div class=forkcol style='--fc:{team_color(teams, side)}'>"
            f"<div class=forkhead>If {esc(side)} wins</div>"
            f"{''.join(cells)}</div>")
    return (f"<div class=teachlab>And what the result would teach</div>"
            f"<div class='forkgrid teach'>{''.join(cols)}</div>")


def leverage_card(games, sims, teams=None):
    lev = leverage_of(sims)
    if not lev:
        return ""
    wk = lev[0]["game"]["week"]
    rows = []
    for e in lev[:8]:
        g = e["game"]
        date = game_date(g)
        # The same fork the game page draws, at list density. It replaced a
        # sentence that named one team and two of the four numbers, which
        # made every game on this list look like it was about whoever the
        # sentence happened to lead with.
        # The same fork carries the rest of the league, under a rule. On the
        # games at the top of this list those are a footnote; on the ones at
        # the bottom they are the story. A week-11 rewind of 2025 has Houston
        # at UCF moving neither team off zero and moving BYU four and a half
        # points — a row that, without them, prints four numbers that are all
        # zero and no reason it was ranked above nothing.
        mover_txt = fork_block(g, e, sims, teams or {}, compact=True)
        pct = min(e["total"] * 100, 100)
        # Same column treatment as the race card: matchup, bar, number,
        # then the swing note on its own line. Run inline it wrapped through
        # the middle of "biggest swing: BYU +26% if BYU wins".
        rows.append(
            f"<div class=clrow><div class=levmain>"
            f"<span class=levgame>{team_name(g['away'])} "
            f"<span class=dim>{joiner(g)}</span> {team_name(g['home'])}"
            f"</span>"
            f"<span class=levdate>{date}</span>"
            f"<span class=levbar><span class=obar><i style='width:{pct:.0f}%;"
            f"background:{winpct_color(min(e['total'], 1.0))}'></i></span>"
            f"</span>"
            f"<b class=opct>{e['total'] * 100:.0f}</b>"
            f"</div>{mover_txt}</div>")
    return (f"<div class=card id=levcard><h2>Games that matter · week {wk}"
            f"</h2>{''.join(rows)}"
            "<p class=note>Two teams reach the championship game &mdash; "
            "think of that as two berths. The rest of the season is played "
            "out ten thousand times; change who wins one game and different "
            "teams end up in those berths. The number beside each game is "
            "how many points of a berth change hands on it: <b>100 points "
            "is a whole berth</b>, 0 would mean the result decides nothing. "
            "Percentages are how often that team reaches the title game "
            "across those simulated seasons, and the arrow is the move from "
            "where they stand today. Under the rule in each box are the "
            "teams that are not playing but whose own chance that result "
            "moves by a point or more &mdash; same three things, read the "
            "same way. From the same simulations as the race card. "
            "100 = a full berth's worth of probability moves on this "
            "game.</p></div>")


def sos_card(games, systems):
    rem = [g for g in games if g["conference_game"] and not g.get("ccg")
           and not g["completed"]]
    if not rem or not systems:
        return ""
    # ensemble rating per team, normalized to points about the league mean
    teams = sorted({g["home"] for g in rem} | {g["away"] for g in rem})
    ens = {}
    for t in teams:
        vals = []
        for s in systems.values():
            r = s["ratings"].get(t)
            if r is None:
                continue
            per = s.get("per_pt", 1.0) or 1.0
            league = [s["ratings"][x] for x in teams if x in s["ratings"]]
            vals.append((r - sum(league) / len(league)) / per)
        ens[t] = sum(vals) / len(vals) if vals else 0.0
    sched = {t: [] for t in teams}
    for g in rem:
        sched[g["home"]].append(ens[g["away"]])
        sched[g["away"]].append(ens[g["home"]])
    rows = []
    ranked = sorted(teams, key=lambda t: -(sum(sched[t]) / len(sched[t])))
    for i, t in enumerate(ranked):
        avg = sum(sched[t]) / len(sched[t])
        rows.append(
            f"<tr><td>{i + 1}</td><td class=teamcell>{team_name(t)}"
            f"</td><td>{len(sched[t])}</td>"
            f"<td>{avg:+.1f}</td></tr>")
    return ("<div class=card id=soscard><h2>Remaining schedule difficulty"
            "</h2><table><thead><tr><th></th><th>Team</th><th>Left</th>"
            "<th>Avg opp vs league</th></tr></thead><tbody>"
            + "".join(rows) + "</tbody></table>"
            "<p class=note>Average remaining conference opponent strength, "
            "in points above or below the league-average team, from the "
            "same rating ensemble as the odds. Positive = harder road.</p>"
            "</div>")


def forecast_records(year, games):
    """{game_id: pre-kickoff record} for the completed games that have one."""
    out = {}
    for g in games:
        if g["completed"] and not g.get("ccg"):
            rec = forecast_for(year, g)
            if rec:
                out[str(g["id"])] = rec
    return out


def scorecard_card(games, systems, lines=None, year=None):
    # The live season grades from the forecast record: what each system
    # said before the week began, against what happened. A season without
    # records grades on the ratings it has, and says what that costs.
    recs = forecast_records(year, games) if year == LIVE_YEAR else {}
    if recs:
        tal = scorecard_mod.tally_records(games, recs)
        done = [g for g in games if g["completed"] and not g.get("ccg")]
        unrec = len(done) - len(recs)
        note = ("<p class=note>Each system's favorite as it stood before "
                "kickoff, from the week's forecast record, against the "
                "result; Vegas is the market's line in the same record. "
                "Games the system did not rate both sides of are skipped."
                + (f" {unrec} completed game{'s' if unrec != 1 else ''} "
                   f"predate{'s' if unrec == 1 else ''} the records and "
                   f"{'is' if unrec == 1 else 'are'} not counted."
                   if unrec else "")
                + "</p>")
        vlabel = "<b>Vegas</b> <span class=dim>(line before the week)</span>"
    else:
        tal = scorecard_mod.tally(games, systems, lines)
        note = ("<p class=note>Each system's favorites in completed games "
                "involving Big 12 teams (both sides rated; FCS games "
                "skipped). Judged against the market's closing-line "
                "favorites.</p>" + scorecard_caveat(games, systems, tal))
        vlabel = "<b>Vegas</b> <span class=dim>(closing line)</span>"
    played = any(v["w"] + v["l"] > 0 for v in tal.values())
    if not played:
        return ("<div class=card id=modelcard><h2>Model scorecard</h2>"
                "<p class=dim>Which rating system picks Big 12 games best? "
                "The scorecard starts counting with the first kickoff.</p>"
                "</div>")
    rows = []
    for name in sorted(tal, key=lambda n: -(tal[n]["w"] /
                                            max(tal[n]["w"] + tal[n]["l"], 1))):
        v = tal[name]
        tot = v["w"] + v["l"]
        pct = v["w"] / tot if tot else 0
        # Same convention as the what-if picker and the game cards: the name
        # carries the season its ratings came from.
        label = (vlabel if name == "Vegas"
                 else esc(model_label(name, systems) if name in systems
                          else name))
        rows.append(
            f"<tr><td>{label}</td><td>{v['w']}–{v['l']}</td>"
            f"<td style='color:{winpct_color(pct)}'>{pct:.3f}</td></tr>")
    return ("<div class=card id=modelcard><h2>Model scorecard</h2>"
            "<table><thead><tr><th>Model</th><th>Favorites</th><th>Pct</th>"
            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
            + note + "</div>")


def scorecard_caveat(games, systems, tal):
    """Say how badly the comparison is rigged, and in which direction.

    A rating system grading games it was fitted on is not competing with a
    line that was locked before kickoff. On a finished season that is not a
    caveat, it is the whole result — so when a model 'beats' Vegas here, the
    page has to say why before a reader concludes anything."""
    done = [g for g in games if g["completed"] and not g.get("ccg")]
    remaining = [g for g in games if not g["completed"] and not g.get("ccg")]
    beat = [n for n, v in tal.items()
            if n != "Vegas" and "Vegas" in tal and (v["w"] + v["l"])
            and v["w"] / (v["w"] + v["l"])
            > tal["Vegas"]["w"] / max(tal["Vegas"]["w"] + tal["Vegas"]["l"], 1)]
    finished = done and not remaining
    lead = ("<b>These models are not beating the market.</b> " if beat and finished
            else "<b>Read this before comparing the numbers.</b> ")
    if finished:
        body = ("Every rating here is that season's <em>final</em> published "
                "number, fitted on the games it is being graded against — it "
                "knows how they ended. Vegas's number was locked at kickoff, "
                "before any of them were played. A model finishing above the "
                "closing line in this table is measuring hindsight, not skill."
                + (f" ({', '.join(esc(b) for b in sorted(beat))} "
                   f"{'does' if len(beat) == 1 else 'do'} exactly that here.)"
                   if beat else ""))
    else:
        body = ("The models pick with their currently published ratings, "
                "which have already seen the earlier games they are being "
                "graded on; Vegas's number was locked at each kickoff. The "
                "gap flatters the models and grows the further back the "
                "season runs. Respect the house.")
    missing = sorted({"SP+", "FPI", "Elo", "SRS"} - set(systems))
    gap = (f" {', '.join(esc(m) for m in missing)} "
           f"{'is' if len(missing) == 1 else 'are'} absent: no ratings were "
           f"kept for this season." if missing else "")
    return f"<p class=note>{lead}{body}{gap}</p>"


_ABBR = None


def _abbr_catalog():
    """data/abbr.json, read once. {} if it was never fetched."""
    global _ABBR
    if _ABBR is None:
        try:
            with open(os.path.join(HERE, "data", "abbr.json")) as f:
                _ABBR = json.load(f)
        except (OSError, ValueError):
            _ABBR = {}
    return _ABBR


def team_abbr(teams, t):
    """The short label for a team: teams.json, then abbr.json, then the name.

    Never truncate as a fallback — Arizona and Arizona State collide at three
    letters (both ARI) and at four (both ARIZ), which is the bug this
    replaces. A team missing an abbreviation shows its full name, so the gap
    is visible instead of silently ambiguous.

    THE SECOND SOURCE IS FOR THE TEAMS THE FIRST ONE NEVER HAD. teams.json
    stops at the sixteen, because fetch_teams asks CFBD with ?conference=B12,
    so every non-conference opponent fell through to its full name. That is
    safe but inconsistent, and it showed: the book table on a game page quotes
    the spread from the favorite, and a build prints "TTU" on one row and
    "Georgia Tech" on the next. Nine such names in a build of this season.
    data/abbr.json is ESPN's code for all 759 teams and costs no CFBD call.
    See fetch.py --abbr.
    
    teams.json still wins where it has an answer: its sixteen came from CFBD,
    all sixteen agree with ESPN anyway, and a single source of truth for the
    conference is worth keeping even when the two agree. Checked against this
    season: 46 non-conference teams, all 46 have a code, none of those codes
    collides with a Big 12 one.
    """
    return ((teams.get(t) or {}).get("abbr")
            or _abbr_catalog().get(t)
            or t)


def h2h_card(games, teams, stand_rows):
    """Current-season head-to-head grid: every conference meeting, played or
    scheduled, from the row team's perspective. Ordered by current standings
    (alphabetical before any results)."""
    conf = [g for g in games if g["conference_game"] and not g.get("ccg")]
    if not conf:
        return ""
    if stand_rows:
        order = [r["team"] for r in stand_rows]
    else:
        order = sorted({g["home"] for g in conf} | {g["away"] for g in conf})
    meet = {}
    for g in conf:
        meet[frozenset((g["home"], g["away"]))] = g

    head = "".join(
        f"<th title='{esc(t)}'>{team_name(t, text=team_abbr(teams, t), logo=False)}</th>" for t in order)
    body = []
    for a in order:
        cells = []
        for b in order:
            if a == b:
                cells.append("<td class=selfcell aria-hidden=true>&#9587;</td>")
                continue
            g = meet.get(frozenset((a, b)))
            if g is None:
                cells.append("<td class=nomeet>&bull;</td>")
                continue
            date = game_date(g)
            # The same distinction joiner() draws, in one letter. A neutral
            # site has no host, so calling it H for one team and A for the
            # other says something about the crowd that was not true —
            # Kansas hosted Arizona State at Wembley only in the feed's
            # home column.
            where = ("N" if g.get("neutral_site")
                     else "H" if g["home"] == a else "A")
            place = {"N": "neutral site", "H": "home", "A": "away"}[where]
            if g["completed"] and rules.has_score(g):
                mine = g["home_points"] if g["home"] == a else g["away_points"]
                theirs = g["away_points"] if g["home"] == a else g["home_points"]
                won = mine > theirs
                color = winpct_color(1.0 if won else 0.0)
                cells.append(
                    f"<td style='color:{color}' title='{esc(a)} "
                    f"{'def.' if won else 'lost to'} {esc(b)} "
                    f"{mine}–{theirs} ({date}, {place})'>"
                    f"<span class=hatag>{where}</span>"
                    f"{'W' if won else 'L'} {mine}–{theirs}</td>")
            else:
                # Away team first, because that is the order "at" describes:
                # the word names the host, so it can only follow the visitor.
                # This used to read from the row team outwards — "Kansas vs
                # Iowa State" for a home game — which spent "vs" on a home
                # game and left nothing to say about a neutral site. joiner()
                # is the one rule for that word; the cell already says which
                # side of it this row's team is on.
                cells.append(
                    f"<td class=dim title='{esc(g['away'])} {joiner(g)} "
                    f"{esc(g['home'])}, {date}'>"
                    f"<span class=hatag>{where}</span>wk {g['week']}</td>")
        body.append(f"<tr><td class=teamcell>{team_name(a, 14)}"
                    f"</td>{''.join(cells)}</tr>")
    return ("<div class=card id=h2hcard><h2>Head-to-head grid</h2>"
            '<div class="tablescroll scrollbox"><table class=h2h>'
            '<thead><tr><th></th>'
            + head + "</tr></thead><tbody>" + "".join(body)
            + "</tbody></table></div>"
            "<p class=note>Every conference meeting this season, read "
            "across: H marks a home game, A an away game and N a neutral "
            "site, then the row team's result or the scheduled week. A bullet "
            "means the schedule never pairs them — in a nine-game draw "
            "that's more than a third of the grid, which is why the "
            "tiebreakers exist.</p></div>")


def pad_standings(rows, games):
    """The full sixteen-team board, from the engine.

    This used to be a Python copy of engine.js's pad(). Correcting where an
    unplayed 0-0 team sorts meant correcting it in both, and app.js held a
    third copy of the same rule. The engine owns it now, the way it already
    owns the ladder.
    """
    return engine.pad(rows, games)


def display_ranks(rows):
    """{team: rank text} for a padded board. Lives in the engine now; see
    pad_standings above for why."""
    return engine.display_ranks(rows)


def tie_headline(group):
    """"How the three-way tie breaks — Arizona State, BYU and Texas Tech".

    The names used to sit in front of the noun as a compound modifier: "How
    the Arizona State, BYU, Texas Tech tie breaks", which is not a sentence
    anybody says. A comma list cannot modify a noun — it has to be apposed to
    it. Saying how MANY first is also the more useful word, because a
    three-way tie and a two-way tie break by different steps.

    No serial comma, which is what the rest of the site's prose does.
    """
    names = [n for n in group.split("+") if n]
    words = {2: "two", 3: "three", 4: "four", 5: "five",
             6: "six", 7: "seven", 8: "eight"}
    kind = f"{words.get(len(names), len(names))}-way"
    if len(names) < 2:
        joined = esc(names[0]) if names else ""
        return f"How {joined} is placed"
    listed = [esc(n) for n in names]
    joined = (" and ".join(listed) if len(listed) == 2
              else ", ".join(listed[:-1]) + " and " + listed[-1])
    return f"How the {kind} tie breaks &mdash; {joined}"


def official_board(games, overrides, display_rows):
    """Positions the way the conference actually keeps them: on conference
    winning percentage and nothing else, until the regular season is over.
    Teams tied on percentage share a position (T3, T3, T3, then 6th),
    whatever their game counts.

    The tiebreakers run once, when the last conference game has been played,
    and only far enough to name the two championship-game participants. Every
    tie below that is simply a tie. This board used to seat those two every
    week, which in October put a 1-0 team first and a 2-0 team second out of
    five tied at 1.000: a true account of the procedure and a false one of
    the standings, because nobody has invoked the procedure yet. What the
    ladder would say today is the other board's job.

    A team with no conference game is not a footnote under the board, it is
    0-0, and 0-0 is a record like any other. It used to be stacked at the
    bottom under a dash, which is how the fourteen teams that had not played
    ended up below the one that had lost.
    """
    played = [r for r in display_rows if r["conf_w"] + r["conf_l"] > 0]
    if not played:
        return [{"pos": "—", "teams": [r["team"] for r in display_rows],
                 "rec": "0–0", "tied": True}]
    seeds = []
    if not engine.remaining_conf(games):
        ccg = engine.championship(games, overrides)
        seeds = [t for t in ((ccg or {}).get("seed1"),
                             (ccg or {}).get("seed2")) if t]
    by_team = {r["team"]: r for r in display_rows}
    out = []
    for i, t in enumerate(seeds):
        r = by_team[t]
        out.append({"pos": str(i + 1), "teams": [t],
                    "rec": f"{r['conf_w']}–{r['conf_l']}", "tied": False})
    rest = [r for r in display_rows if r["team"] not in seeds]
    # Grouped on PERCENTAGE, which is what the conference sorts on, and not on
    # the record. Keyed on (wins, losses) this put a 1-0 team a position below
    # two 2-0 teams it was tied with at 1.000, in the weeks when byes leave
    # the unbeaten on different game counts. The one record that is not its
    # percentage is 0-0: it is .000 by arithmetic and unplayed in fact, so it
    # keeps a group of its own, above the teams that have lost.
    groups = {}
    for r in rest:
        w, l = r["conf_w"], r["conf_l"]
        key = (w / (w + l), 1) if w + l else (0.0, 0)
        groups.setdefault(key, []).append(r)
    pos = len(seeds) + 1
    for key in sorted(groups, key=lambda k: (-k[0], k[1])):
        # More wins first inside a group and then fewer losses, so 2-0 reads
        # above 1-0 and 0-1 above 0-2. That is how the list is laid out, not
        # a ranking: they share the position.
        by_rec = lambda r: (-r["conf_w"], r["conf_l"])
        grp = sorted(groups[key], key=lambda r: (by_rec(r), r["team"]))
        recs = sorted({(r["conf_w"], r["conf_l"]) for r in grp},
                      key=lambda k: (-k[0], k[1]))
        out.append({"pos": (f"T{pos}" if len(grp) > 1 else str(pos)),
                    "teams": [r["team"] for r in grp],
                    "rec": ", ".join(f"{w}–{l}" for w, l in recs),
                    "tied": len(grp) > 1})
        pos += len(grp)
    return out


# What each step of the ladder is called on the chip a row carries. Short on
# purpose: the chip shares a line with a team name in a half-width card, and
# the panel under it has the room to say the long version.
TB_LABEL = {"a": "head-to-head", "b": "common opponents", "c": "next-highest",
            "d": "opp. record", "e": "total wins", "f": "SportSource",
            "g": "coin toss"}
TB_COUNT = {2: "Two", 3: "Three", 4: "Four", 5: "Five", 6: "Six", 7: "Seven",
            8: "Eight", 9: "Nine", 10: "Ten", 11: "Eleven", 12: "Twelve",
            13: "Thirteen", 14: "Fourteen", 15: "Fifteen", 16: "Sixteen"}


def _tb_split(line):
    """One line of the engine's log as (step letter, what it found, verdict).

    The engine writes "(d) Opponents' combined conference record: ... —
    Baylor seeded." and the dash is the seam: what was measured on the left,
    what came of it on the right."""
    letter = line[1] if line[:1] == "(" and line[2:3] == ")" else None
    text = line[4:] if letter else line
    body, _, tail = text.partition(" — ")
    return letter, body.rstrip("."), tail.strip()


def _tb_values(body, pool):
    """Each tied team's figure at one step, read back out of the sentence the
    engine wrote: {team: (record, value, number)}, or None when the step is
    not a comparison of figures at all (a head-to-head result, a coin toss).

    Read from the prose because the prose is what the engine keeps. The names
    are known, so each is looked for by name with a figure after it, which is
    what stops "Kansas" from matching the front of "Kansas State 3-2"."""
    if ": " not in body:
        return None
    detail = body.rsplit(": ", 1)[1]
    out = {}
    for t in pool:
        m = re.search(r"(?:^|, )" + re.escape(t) + r" (?=[\d#—])([^,]+)",
                      detail)
        if not m:
            return None
        raw = m.group(1).strip()
        rec = re.fullmatch(r"(\d+)-(\d+)(?: \(([\d.]+|—)\))?", raw)
        if rec and rec.group(3):
            num = None if rec.group(3) == "—" else float(rec.group(3))
            out[t] = (f"{rec.group(1)}–{rec.group(2)}", rec.group(3), num)
        elif rec:
            w, l = int(rec.group(1)), int(rec.group(2))
            out[t] = ("", f"{w}–{l}", w / (w + l) if w + l else None)
        elif raw.startswith("#"):
            # A ranking: lower is better, and a bar would say the opposite.
            out[t] = ("", raw, None)
        elif raw == "—":
            out[t] = ("", raw, None)
        else:
            out[t] = ("", raw, float(raw))
    return out


def _tb_failed(body, tail):
    """A step that named nobody, in the engine's own words minus the stage
    direction: "proceed to next step" is the engine talking to itself."""
    text = body + "."
    if tail and not tail.startswith("proceed"):
        text += " " + tail[0].upper() + tail[1:]
    return text


def tie_notes(display_rows):
    """Why each tied team sits where it does on the fully-broken board:
    {team: note}, for every team the ladder had to place.

    The procedure seats ONE team per pass and then starts over with the rest,
    so a five-way tie is four passes and each can end on a different step.
    That is why a note belongs to a row and not to the group: Utah can be
    seated on step (d) and the team under it on step (e).

    A note is everything the row needs, already in words, so the server and
    the replay draw the same thing from it and neither decides anything:

      s      the step that settled this team's place, or "?" where the ladder
             ran out of public data and the position is shared
      l, v   that step's short name, and this team's figure at it
      lead   one sentence on who was still tied when the pass ran
      st     the pass, step by step: [letter, text, 1 if it decided]
      rows   the deciding step's figures: [team, record, value, bar %,
             winner]

    The last team of a broken tie is placed by the pass that seated the team
    above it, so it carries that pass and says so.
    """
    groups = {}
    for r in display_rows:
        if r.get("tie_group"):
            groups.setdefault(r["tie_group"], []).append(r)
    notes = {}
    for members in groups.values():
        first = members[0]
        events = first.get("events") or []
        passes = [[]]
        for line in first.get("log") or []:
            if line.startswith("Restarting procedure"):
                passes.append([])
            elif not line.startswith("UNRESOLVED:"):
                passes[-1].append(line)
        resolved = bool(first.get("resolved"))
        names = [m["team"] for m in members]
        # The log and the board have to be telling the same story before
        # either is quoted next to the other. If they are not, the row goes
        # without a chip, which is a gap and not a wrong answer.
        if (len(passes) != len(events) + (0 if resolved else 1)
                or [e["team"] for e in events] != names[:len(events)]):
            continue
        w, l = first["conf_w"], first["conf_l"]
        pct = f"{w / (w + l):.3f}"

        for i, lines in enumerate(passes):
            pool = names[i:]
            if i == 0:
                lead = (f"{TB_COUNT.get(len(pool), len(pool))} teams are "
                        f"tied at {pct}. The ladder runs until one step puts "
                        f"a single team ahead, and that team takes "
                        f"{ordinal(members[i]['rank'])}.")
            else:
                lead = (f"With the teams above placed, the ladder starts "
                        f"over for the {TB_COUNT.get(len(pool), len(pool)).lower()} "
                        f"still tied at {pct}: {', '.join(pool)}.")
            parsed = [_tb_split(x) for x in lines]
            if i >= len(events):
                # The pass nothing came out of. Every step failed, and what
                # is left needs a rating or a coin only the conference has.
                st = [[a or "", _tb_failed(b, t), 0] for a, b, t in parsed]
                note = {"s": "?", "l": "unbroken", "v": "",
                        "lead": (f"{TB_COUNT.get(len(pool), len(pool))} teams "
                                 f"are tied at {pct} and nothing public "
                                 f"separates them, so they share a position. "
                                 f"The steps that are left are the "
                                 f"conference's SportSource rating and a "
                                 f"coin toss."),
                        "st": st, "rows": []}
                for t in pool:
                    notes[t] = note
                continue

            ev = events[i]
            seat = ordinal(members[i]["rank"])
            st = [[a or "", _tb_failed(b, t), 0] for a, b, t in parsed[:-1]]
            letter, body, _tail = parsed[-1]
            vals = _tb_values(body, pool)
            rows = []
            if vals:
                top = max((v[2] for v in vals.values() if v[2]), default=None)
                order = sorted(pool, key=lambda t: (
                    t != ev["team"], -(vals[t][2] or 0), t))
                rows = [[t, vals[t][0], vals[t][1],
                         # A whole percent, settled here: Python and
                         # JavaScript round a half differently, and the two
                         # of them draw this bar.
                         (max(int(vals[t][2] / top * 100 + 0.5), 2)
                          if top and vals[t][2] is not None else None),
                         1 if t == ev["team"] else 0] for t in order]
                title = body.rsplit(": ", 1)[0]
                st.append([letter, f"{title[0].upper()}{title[1:]}. "
                           f"{ev['team']} comes out ahead and takes {seat}.",
                           1])
            else:
                st.append([letter, f"{body}. {ev['team']} takes {seat}.", 1])
            label = TB_LABEL.get(letter, "")
            if letter == "a" and vals:
                label = "among tied"

            def note_for(t, lead):
                return {"s": letter, "l": label,
                        "v": vals[t][1] if vals else "",
                        "lead": lead, "st": st, "rows": rows}

            notes[ev["team"]] = note_for(ev["team"], lead)
            if resolved and i == len(events) - 1:
                last = members[-1]
                notes[last["team"]] = note_for(last["team"], (
                    f"{last['team']} is {ordinal(last['rank'])} as the last "
                    f"team left in the tie at {pct}. {ev['team']} took "
                    f"{seat} at step ({letter})."))
    return notes


def tie_chip(note):
    """The chip a tied row carries: the step that placed it and its figure
    there. A button, because it opens the pass under the row. Drawn again by
    site/why.js for the replay; the two have to stay the same string."""
    text = esc(note["l"]) + (f" {esc(note['v'])}" if note["v"] else "")
    # The break is what puts it under the name at every width. Left to wrap
    # on its own it sat beside the short names and under the long ones.
    return (f"<br><button class=tbchip type=button aria-expanded=false>"
            f"<b>{esc(note['s'])}</b><span>{text}</span>"
            f"<svg class=tbchev viewBox='0 0 24 24' width=12 height=12 "
            f"aria-hidden=true><path d='M6 9l6 6l6 -6'/></svg></button>")


def tie_panel(note, team):
    """The row under a tied row: the pass that placed it, a step to a line,
    and the deciding step's figures as a small comparison."""
    steps = []
    for letter, text, won in note["st"]:
        cmp_ = ""
        if won and note["rows"]:
            cmp_ = "<div class=tbcmp>" + "".join(
                f"<div class='tbline{' win' if win else ''}"
                f"{' me' if t == team else ''}'><span>{esc(t)}</span>"
                f"<span class=tbnum>{esc(rec)}</span>"
                + ("<span></span>" if bar is None else
                   f"<span class=tbbar><i style='width:{bar}%'></i>"
                   f"</span>")
                + f"<span class=tbnum>{esc(val)}</span></div>"
                for t, rec, val, bar, win in note["rows"]) + "</div>"
        steps.append(f"<li{' class=won' if won else ''}><b>{esc(letter)}</b>"
                     f"<div>{esc(text)}{cmp_}</div></li>")
    return (f"<tr class=tbrow hidden><td></td><td colspan=5><div class=tbbox>"
            f"<p>{esc(note['lead'])}</p>"
            f"<ol class=tbsteps>{''.join(steps)}</ol></div></td></tr>")


def season_frames(games, overrides):
    """One snapshot per conference week: both boards exactly as the engine
    would have drawn them that Sunday morning. Computed here, in Python, so
    the replay can never drift from the rules engine the way a second
    client-side implementation would."""
    weeks = sorted({g["week"] for g in games
                    if g["completed"] and g["conference_game"]
                    and not g.get("ccg") and rules.has_score(g)})
    everyone = sorted(engine.conf_teams(games))
    # The title game is a week past the last conference one, so no frame ever
    # held it, and the page repaints from the last frame on load: Utah went
    # from the 13–0 in the HTML to 12–0 the moment the script ran. The last
    # frame is the season as it stands, title game included.
    title = title_game(games)
    out = []
    for w in weeks:
        final = title if w == weeks[-1] else None
        # Weeks that had not happened yet are unplayed, not missing. Dropping
        # them outright would tell the clinch analysis the season was over.
        sub = []
        for g in games:
            if g["week"] <= w or g is final:
                sub.append(g)
                continue
            later = dict(g)
            later["completed"] = False
            later["home_points"] = None
            later["away_points"] = None
            sub.append(later)
        rows = engine.standings(sub, overrides)
        display = pad_standings(rows, sub)
        seen = {r["team"] for r in display}
        display = display + [{
            "rank": None, "team": t, "conf_w": 0, "conf_l": 0,
            "nonconf_w": 0, "nonconf_l": 0, "overall_w": 0, "overall_l": 0,
            "tie_group": None, "log": None, "events": None, "resolved": True,
        } for t in everyone if t not in seen]
        last = max((g["start"] or "" for g in sub
                    if g["completed"]
                    and (g is final if final else g["week"] == w)),
                   default="")
        cl = engine.clinch_analyze(sub, overrides)["teams"]
        status = {t: cl.get(t, {}).get("status", "alive") for t in everyone}
        left = []
        for b in official_board(sub, overrides, display):
            for i, t in enumerate(b["teams"]):
                r = next(x for x in display if x["team"] == t)
                left.append({"t": t, "p": b["pos"], "w": r["conf_w"],
                             "l": r["conf_l"], "n": len(b["teams"]),
                             "nw": r["nonconf_w"], "nl": r["nonconf_l"],
                             "ow": r["overall_w"], "ol": r["overall_l"],
                             "i": i, "s": status[t]})
        wk_ranks = display_ranks(display)
        wk_notes = tie_notes(display)
        out.append({
            "w": w,
            "label": "the title game" if final else f"Week {w}",
            "date": pretty_date(last, "short") if last else "",
            "left": left,
            # The two records that decide nothing travel with the frame
            # too. Without them the replay repaints both boards with four
            # columns into a table whose head has six, and the two new ones
            # come out blank the moment the page finishes loading.
            # And the note on why a tied team sits where it does, for the
            # same reason: the replay repaints this board on load, so a chip
            # only the server drew would be gone before anyone saw it.
            "right": [dict({"t": r["team"], "p": wk_ranks[r["team"]],
                            "w": r["conf_w"], "l": r["conf_l"],
                            "nw": r["nonconf_w"], "nl": r["nonconf_l"],
                            "ow": r["overall_w"], "ol": r["overall_l"],
                            "s": status[r["team"]]},
                           **({"tb": wk_notes[r["team"]]}
                              if r["team"] in wk_notes else {}))
                      for r in display],
        })
    return out


def bump_svg(frames, teams):
    """How the season moved: every team's position, week by week. Positions
    come from the fully-broken board, the only one that gives each team a
    place of its own — the official board would stack four lines on one row."""
    if len(frames) < 2:
        return ""
    n = len(frames)
    W, H = 940, 470
    m = {"l": 46, "r": 116, "t": 26, "b": 34}
    x = lambda i: m["l"] + (i / (n - 1)) * (W - m["l"] - m["r"])
    y = lambda rank: m["t"] + ((rank - 1) / 15) * (H - m["t"] - m["b"])

    grid = "".join(
        f'<line x1="{m["l"]}" y1="{y(r):.1f}" x2="{W - m["r"]}" '
        f'y2="{y(r):.1f}" class="bgrid"/>' for r in range(1, 17))
    grid += "".join(
        f'<text x="{m["l"] - 12}" y="{y(r) + 4:.1f}" class="btick bnum">{r}</text>'
        for r in range(1, 17))
    grid += "".join(
        f'<text x="{x(i):.1f}" y="{H - 10}" class="btick bwk">{f["w"]}</text>'
        for i, f in enumerate(frames))
    grid += (f'<text x="{m["l"] - 12}" y="{m["t"] - 10}" class="btick bnum">'
             f'Pos</text>')

    order = {r["t"]: i for i, r in enumerate(frames[-1]["right"])}
    lines = []
    for team in sorted(order, key=lambda t: order[t]):
        pts = []
        for i, f in enumerate(frames):
            rank = next((j + 1 for j, r in enumerate(f["right"])
                         if r["t"] == team), None)
            if rank:
                pts.append((x(i), y(rank)))
        if not pts:
            continue
        c = team_color(teams, team)
        path = " ".join(f"{px:.1f},{py:.1f}" for px, py in pts)
        dots = "".join(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="2.6" '
                       f'fill="{c}"/>' for px, py in pts)
        ex, ey = pts[-1]
        k = TEAM_KEY.get(team, "")
        ext = "png" if k == "byu" else "svg"
        lines.append(
            f'<g class="bteam"><title>{esc(team)}</title>'
            f'<polyline points="{path}" fill="none" stroke="{c}" '
            f'stroke-width="2.4" stroke-linejoin="round" '
            f'stroke-linecap="round"/>'
            f"{dots}"
            f'<image href="{BASE}logos/{k}.{ext}" x="{ex + 8:.1f}" '
            f'y="{ey - 8:.1f}" width="16" height="16"/>'
            f'<text x="{ex + 28:.1f}" y="{ey + 4:.1f}" class="blabel" '
            f'fill="{c}">{esc(team)}</text></g>')

    return (f"<div class=card><h2>How the season moved</h2>"
            f'<div class="bumpwrap"><svg class="bump" viewBox="0 0 {W} {H}" '
            f'role="img" aria-label="Conference position by week">'
            f"{grid}{''.join(lines)}</svg></div>"
            f"<p class=note>Position after each week, from the fully-broken "
            f"board — the only one that gives every team a place of its own. "
            f"Hover a line to follow one program. Weeks with no Big 12 games "
            f"are skipped, so the spacing is by conference week, not by "
            f"calendar date.</p></div>")


def status_class(state, pos):
    """How a team's championship standing reads in the board: a team that
    can no longer reach the title game is struck through, one that has
    clinched a berth is bold, and the top seed among them is italic too."""
    if state == "eliminated":
        return " st-out"
    if state == "clinched":
        return " st-in st-top" if pos == "1" else " st-in"
    return ""


_EMPIRE_MAP = {}


def empire_map(games, teams):
    """The sixteen starting territories, computed once a build per set of
    home stadiums. Every season this site builds has the same sixteen and,
    so far, the same buildings, so this is one computation, not three."""
    venues = json.load(open(os.path.join(HERE, "data", "venues.json")))
    stadiums = empire_mod.home_stadiums(games, teams, venues)
    key = tuple(sorted(stadiums.items()))
    if key not in _EMPIRE_MAP:
        _EMPIRE_MAP[key] = empire_mod.territories(stadiums)
    return _EMPIRE_MAP[key]


def _empire_rows(frame, blocks):
    """The holdings table for one frame, as HTML rows. site/empire.js draws
    the same rows for every other week; the two have to agree."""
    out = []
    for i, r in enumerate(empire_mod.standings(frame, blocks), 1):
        held = r["blocks"]
        share = f"{r['area'] * 100:.1f}%"
        if not held:
            lands, cls = "<span class=dim>none, out until it wins</span>", " class=emout"
        else:
            lands = ", ".join(esc(b) for b in held)
            cls = ""
        out.append(
            f"<tr{cls}><td class=posc>{i if held else ''}</td>"
            f"<td class=teamcell>{team_name(r['team'], 20)}</td>"
            f"<td class=emshare><span class=embar><i style='width:"
            f"{r['area'] * 100:.1f}%'></i></span>{share}</td>"
            f"<td class=emlands>{lands}</td></tr>")
    return "".join(out)


def empire_card(year, games, teams):
    """The newest weekly card for this season, as a path under
    /season/, or None when empire_cards.py has not drawn it.

    The name is computed the way empire_cards.py names its files, and the
    file is checked for, so a page never advertises an image that is not
    there: a deploy that ran the build but not the cards keeps the section's
    generic preview rather than a 404."""
    blocks = empire_map(games, set(teams))["blocks"]
    last = empire_mod.replay(games, set(blocks))[-1]
    stem = ("empire-start" if last["week"] is None
            else f"empire-week-{last['week']:02d}")
    rel = f"cards/{year}/{stem}.png"
    return rel if os.path.exists(os.path.join(HERE, rel)) else None


def empire_share(year, games, teams):
    """The box under the map that hands out the weekly images. Same shape
    as the attendance section's: the versioned URL first, because it is the
    one that still shows this week in November."""
    card = empire_card(year, games, teams)
    if not card:
        return ""
    url = f"https://big12ology.com/season/{card}"
    week = card.rsplit("/", 1)[1].replace(".png", "")
    return f"""<div class=card id=empireshare><h2>Share the map</h2>
  <p class=note>An image of the map, drawn after every week of Big 12 games.
  Each week keeps its own address, so a post made now still shows this week
  later in the season.</p>
  <a href="{url}"><img class=emcard src="{BASE}{card}" alt="The Big 12
  Empire map, {year}" width=1200 height=630 loading=lazy></a>
  <dl class=emurls>
  <dt>This week, permanently</dt><dd><code>{url}</code></dd>
  <dt>Whatever week is current</dt>
  <dd><code>https://big12ology.com/season/cards/empire.png</code></dd>
  </dl>
  <p class=note>Swap <code>.png</code> for <code>.svg</code> on either. Every
  earlier week is there too: <code>/season/cards/{year}/</code> followed
  by <code>empire-start</code> or <code>empire-week-NN</code>, as in
  <code>{esc(week)}</code>.</p>
</div>"""


def empire_page(year, games, teams):
    """The Empire: the Big 12 imperialism map, replayed through the season.

    The rules and the geometry are empire.py's. This draws the map as it
    stands after the last week played, the holdings under it and every
    change of hands, and hands site/empire.js the earlier weeks so the
    scrubber can redraw them. Without the script the page is the current
    map and the full record, which is all of it that matters."""
    terr = empire_map(games, set(teams))
    blocks = terr["blocks"]
    # The schools on the map are the ones with a stadium to claim from. That
    # is all sixteen in every season built so far; one without would be left
    # off and its games would move nothing, rather than take the page down.
    teams_ = set(blocks)
    frames = empire_mod.replay(games, teams_)
    last = frames[-1]
    color = {t: team_color(teams, t) for t in teams_}
    logo = {t: f"{BASE}logos/{TEAM_KEY[t]}."
               f"{'png' if TEAM_KEY[t] == 'byu' else 'svg'}" for t in teams_}

    def label(f):
        if f["week"] is None:
            return "Before the first conference game"
        when = max((g.get("start") or "" for g in games
                    if g["week"] == f["week"] and g.get("completed")
                    and g["home"] in teams_ and g["away"] in teams_),
                   default="")
        return (f"Through Week {f['week']}"
                + (f" · {pretty_date(when, 'short')}" if when else ""))

    taken = {b for m in last["moves"] for b in m["took"]}
    paths = "".join(
        f"<path data-b=\"{esc(b)}\" class='emblock{' emnew' if b in taken else ''}'"
        f" fill='{color[last['owner'][b]]}' d='{blk['d']}'>"
        f"<title>{esc(b)}'s home territory, held by "
        f"{esc(last['owner'][b])}</title></path>"
        for b, blk in sorted(blocks.items()))
    # Each logo on a white badge: a mark drawn straight onto territory of its
    # own color (Utah on red, TCU on purple) all but disappears.
    S = 20
    marks = "".join(
        f"<circle class=emhome cx='{blk['home'][0]}' cy='{blk['home'][1]}' r='2.6'/>"
        f"<circle class=embadge cx='{blk['label'][0]}' cy='{blk['label'][1]}' "
        f"r='{S / 2 + 3}'/>"
        f"<image data-b=\"{esc(b)}\" href='{logo[last['owner'][b]]}' "
        f"x='{blk['label'][0] - S / 2}' y='{blk['label'][1] - S / 2}' "
        f"width='{S}' height='{S}'/>"
        for b, blk in sorted(blocks.items()))
    svg = (f"<svg class=emmap viewBox='{terr['viewBox']}' role=img "
           f"aria-label='Map of the lower 48 states split into sixteen Big 12 "
           f"territories, colored by the school that holds each'>"
           f"<g id=em-blocks>{paths}</g>"
           f"<path class=emstates d='{terr['states']}'/>"
           f"<g id=em-marks>{marks}</g></svg>")

    log = []
    for f in reversed(frames[1:]):
        items = "".join(
            f"<li>{team_name(m['winner'], 16)} beat "
            f"{team_name(m['loser'], 16)}"
            + (f" in the championship game" if m.get("ccg") else "")
            + (f" and took {', '.join(esc(b) for b in m['took'])} "
               f"<span class=dim>({sum(blocks[b]['area'] for b in m['took']) * 100:.1f}%"
               f" of the map)</span>" if m["took"] else
               " <span class=dim>(it held nothing to take)</span>")
            + "</li>"
            for m in f["moves"])
        log.append(f"<li><b>Week {f['week']}</b><ul>{items}</ul></li>")
    log_html = ("<ol class=emlog>" + "".join(log) + "</ol>") if log else (
        "<p class=dim>No Big 12 team has played another yet, so every school "
        "still holds the land it started with.</p>")

    data = {
        "frames": [{"label": label(f), "owner": f["owner"],
                    "took": sorted({b for m in f["moves"] for b in m["took"]})}
                   for f in frames],
        "blocks": {b: {"area": blk["area"]} for b, blk in blocks.items()},
        "teams": {t: {"color": color[t], "logo": logo[t],
                      "page": team_href(t)} for t in sorted(teams_)},
    }
    out_of_it = sum(1 for r in empire_mod.standings(last, blocks) if not r["blocks"])
    return f"""<div class=card id=empirecard><h2>The Big 12 empire</h2>
  <div id=empirebar></div>
  <p class=emlabel id=em-label>{esc(label(last))}</p>
  <figure class=emwrap>{svg}</figure>
  <p class=note>Every county in the lower 48 started the season with its
  nearest Big 12 school, measured to the home stadium; the dot in each
  territory is that stadium. When two Big 12 teams play, the winner takes
  everything the loser holds at that moment, not only the loser's own land.
  A team that has lost it all is out until it beats whoever holds some, and
  only games between two Big 12 teams count, because nobody else holds land
  to win. Outlined territories changed hands in the week shown.
  {f"{out_of_it} of the sixteen hold nothing right now." if out_of_it else ""}</p>
</div>
<div class="duo even">
<div class=stack><div class=card><h2>Who holds what</h2>
  <div class=tablewrap><table class=stbl><thead><tr><th></th><th>Team</th>
  <th>Share of the map</th><th>Territories held</th></tr></thead>
  <tbody id=em-rows>{_empire_rows(last, blocks)}</tbody></table></div>
  <p class=note>Share is land area, from an equal-area projection, so a
  county in the Mountain West counts for what it covers. Each territory is
  named for the school it started with.</p>
</div></div>
<div class=stack><div class=card><h2>How it moved</h2>
  {log_html}
</div></div>
</div>
{empire_share(year, games, teams)}
<script id=empire-data type=application/json>{json.dumps(data, separators=(",", ":"))}</script>"""


def standings_page(games, overrides, display_rows, teams):
    """Two boards side by side, drawn with the same chrome as the main
    standings table so the only difference a reader sees is the ordering.

    Non-conference and overall used to be left to the Scenarios board, on the
    grounds that at this width the conference record and the percentage are
    the comparison. That is true in November and badly wrong in September:
    the Big 12 does not start conference play until week four or five, so for
    the first month of every season THE STANDINGS PAGE IS ALL ZEROES while
    the teams on it have played three or four games. It does not read as
    "no conference games yet", it reads as broken.

    So the same four columns the Scenarios board already carries, in the same
    order, saying the same things. One quantity, one presentation."""
    head = ("<thead><tr><th></th><th>Team</th><th>Conf</th><th>Pct</th>"
            "<th>Non-conf</th><th>Overall</th></tr></thead>")
    by_team = {r["team"]: r for r in display_rows}
    frames = season_frames(games, overrides)
    state = ({r["t"]: r["s"] for r in frames[-1]["right"]} if frames else {})

    def cells(r, pos=None, trail=""):
        p = rules.pct(r["conf_w"], r["conf_l"])
        c = team_color(teams, r["team"])
        st = status_class(state.get(r["team"]), pos)
        return (f"<td class='teamcell{st}'><span class=cbar "
                f"style='background:{c}'>"
                f"</span>{team_name(r['team'], 20)}{trail}</td>"
                f"<td>{r['conf_w']}–{r['conf_l']}</td>"
                + ("<td>—</td>" if p is None else
                   f"<td style='color:{winpct_color(p)}'>{p:.3f}</td>")
                # Dimmed: they decide nothing. The conference record and its
                # percentage are what the procedure sorts on, and these two
                # are here so that a page read in September has a number on
                # it that has moved. Same order and same labels as the
                # Scenarios board.
                + f"<td class=dim>{r['nonconf_w']}–{r['nonconf_l']}</td>"
                + f"<td class=dim>{r['overall_w']}–{r['overall_l']}</td>")

    left = []
    for b in official_board(games, overrides, display_rows):
        n = len(b["teams"])
        for i, t in enumerate(b["teams"]):
            span = f" rowspan={n}" if n > 1 else ""
            pos = (f"<td class=posc{span}>{esc(b['pos'])}</td>"
                   if i == 0 else "")
            cls = " class=grpend" if i == n - 1 and n > 1 else ""
            left.append(f"<tr{cls}>{pos}{cells(by_team[t], b['pos'])}</tr>")

    ranks = display_ranks(display_rows)
    notes = tie_notes(display_rows)
    right = "".join(
        f"<tr><td class=posc>{ranks[r['team']]}</td>"
        # The label, not the number. status_class italicizes the top seed
        # on a match with "1", and a shared "T1" is not that: nothing has
        # put any one of those teams first.
        + cells(r, ranks[r["team"]],
                tie_chip(notes[r["team"]]) if r["team"] in notes else "")
        + "</tr>"
        # A tied team's row is followed by the pass that placed it, closed
        # until the chip is pressed.
        + (tie_panel(notes[r["team"]], r["team"])
           if r["team"] in notes else "")
        for r in display_rows)

    replay = ""
    if len(frames) > 1:
        marks = {t: {"color": team_color(teams, t),
                     "logo": f"{BASE}logos/{TEAM_KEY[t]}."
                             f"{'png' if TEAM_KEY[t] == 'byu' else 'svg'}",
                     "page": team_href(t)}
                 for t in sorted(TEAM_KEY) if t in
                 {r["t"] for r in frames[-1]["right"]}}
        replay = ("<div class=card id=replaycard>"
                  "<h2>Replay the season</h2>"
                  "<div id=replaybar></div>"
                  "<p class=note>Both boards below redraw to the Sunday "
                  "morning after the week you pick. Every frame is the real "
                  "rules engine run against the results that existed at the "
                  "time, so what you see is what the standings actually "
                  "were — not a reconstruction. A team that could still "
                  "reach the championship game that week is plain, "
                  "<b>bold</b> once its berth was clinched and "
                  "<b><i>bold italic</i></b> for the top seed; "
                  "<span class=st-out>struck through</span> means "
                  "eliminated. Rows flash green when a team climbed and red "
                  "when it fell.</p></div>"
                  "<script id=replay-data type=application/json>"
                  + json.dumps({"frames": frames, "teams": marks})
                  + "</script>")

    return f"""{replay}<div class="duo even">
<div class=stack>
<div class=card><h2>As the conference keeps it</h2>
  <div class=tablewrap><table class=stbl>{head}
  <tbody id=board-left>{"".join(left)}</tbody></table></div>
  <p class=note>These standings are kept on conference winning percentage
  alone, so teams tied on percentage share a position even when they have
  played a different number of games: 2–0 and 1–0 are both 1.000. The Big 12
  runs its tiebreaking procedure once the regular season is over, and for
  one purpose: naming the two teams that play in the championship game.
  Every other tie is left standing, which is why its published standings
  show co-positions instead of an order.</p>
</div>
</div>
<div class=stack>
<div class=card><h2>If every tie were broken</h2>
  <div class="tablewrap tbwrap"><table class=stbl>{head}
  <tbody id=board-right>{right}</tbody></table></div>
  <p class=note>The same procedure carried all the way down, one team per
  position wherever the rules can name one. The letter under a tied team is
  the step that placed it, with that team's figure at the step, and pressing
  it opens the whole pass. The conference never publishes
  this and it decides nothing: it is what they produce if you ask them to
  sort the whole league. A shared position is one the ladder has nothing to
  break, which early in the year is most of them, and it is the order the
  rest of this site uses so every team has a place to stand.
  <a href=how.html>The Rules</a> walks the steps.</p>
</div>
</div>
</div>
{bump_svg(frames, teams)}"""


def clinch_card(games, overrides, systems, stand_rows, sims,
                chip="", tail=None):
    """The Championship race card: proof-grade clinch/elimination statuses,
    Monte Carlo odds, and the Chaos Index. Computed at build time from real
    results only — what-if picks in the browser don't touch it."""
    # With the search on: a board that lists a team under "Eliminated"
    # because no completion of the schedule gets it in, weeks before the
    # bounds test could say so.
    res = engine.clinch_analyze(
        games, overrides, probs=engine.win_probs(games, systems) if systems else None)
    teams = res["teams"]
    n_sims = sims.get("_n", 0)

    chaos_html = ""
    if sims:
        cx = engine.chaos_index(stand_rows, res, sims)
        ccolor = ("var(--accent)" if cx["score"] >= 55
                  else "var(--warn)" if cx["score"] >= 35 else "var(--dim)")
        comps = cx["components"]
        # Two scales live in this band and they were run together on one
        # line: the score is 0-100, the three parts it is built from are
        # each 0-1. Reading "0 is a decided race, 100 is a sixteen-way
        # pileup" off the end of "still alive 1.00" makes the parts look
        # like they are on the hundred scale and broken. The gloss belongs
        # with the number it describes, and the parts get a line and a
        # scale of their own.
        chaos_html = (
            f"<div class=chaosband>"
            f"<span class=cnum style='color:{ccolor}'>{cx['score']}</span>"
            f"<div><b>Chaos Index: {cx['label']}</b>"
            f"<div class=chaosscale>0 is a decided race, 100 is a "
            f"sixteen-way pileup</div>"
            f"<div class=chaosparts>Built from three parts, each 0 to 1: "
            f"race entropy {comps['entropy']:.2f}, "
            f"tie tangle {comps['tangle']:.2f}, "
            f"still alive {comps['breadth']:.2f}</div>"
            f"</div></div>")

    def prob(t):
        # proofs override estimates
        if teams[t]["status"] == "clinched":
            return 1.0
        if teams[t]["status"] == "eliminated":
            return 0.0
        return sims.get(t, {}).get("p_ccg", 0.0) if sims else None

    chips = {
        "clinched": "<span class='tag live'>clinched</span>",
        "alive": "",
    }
    rows, eliminated = [], []
    order = sorted(teams, key=lambda t: (
        -(prob(t) or 0), -teams[t]["w"], t))
    for t in order:
        i = teams[t]
        if i["status"] == "eliminated":
            eliminated.append(t)
            continue
        p = prob(t)
        bar = pctcell = ""
        if p is not None:
            c = ccg_color(p, TEAM_COUNT)
            bar = (f"<span class=obar><i style='width:{p * 100:.1f}%;"
                   f"background:{c}'></i></span>")
            pctcell = f"<b class=opct style='color:{c}'>{fmt_prob(p)}</b>"
        bits = [chips[i["status"]]]
        if i["destiny"] and i["status"] == "alive":
            bits.append("<span class='tag destiny'>controls own destiny</span>")
        exp = sims.get(t, {}).get("exp_w")
        exptxt = (f" <span class=dim>· {exp:.1f} exp conf wins</span>"
                  if exp is not None and i["r"] > 0 else "")
        scen = ""
        if i["scenarios"]:
            scen = ("<ul class=scen>" + "".join(
                f"<li>{esc(s)}</li>" for s in i["scenarios"][:4]) + "</ul>")
        # Every cell gets its own grid column, including the empty ones —
        # a row with no odds still reserves the bar and percent columns, so
        # "clinched" sits under "clinched" all the way down instead of
        # wherever the team name happened to end.
        rows.append(
            f"<div class=clrow><div class=clmain>"
            f"{logo_img(t, 18)}"
            f"<b class=clteam>{team_name(t, logo=False)}</b>"
            f"<span class=clbar>{bar}</span>"
            f"<span class=clpct>{pctcell}</span>"
            f"<span class=cltags>{' '.join(b for b in bits if b)}</span>"
            f"<span class='dim clrec'>{i['w']}–{9 - i['r'] - i['w']}, "
            f"{i['r']} left{exptxt}</span>"
            f"</div>{scen}</div>")
    body = chaos_html + "".join(rows)
    if eliminated:
        body += (f"<p class='dim elim'>Eliminated: "
                 f"{', '.join(esc(t) for t in eliminated)}</p>")

    notes = []
    if not any(i["r"] for i in teams.values()):
        notes.append(
            "Every conference game has been played, so nothing here is an "
            "estimate: these are the two teams the official tiebreaker "
            "procedure named.")
        n_sims = 0
    elif res["mode"] == "exact":
        notes.append(
            f"Clinch/elimination statuses are proven across all "
            f"{res['n_outcomes']:,} remaining outcomes with the full "
            f"official tiebreaker procedure; scenario lines are for the "
            f"upcoming week's games.")
    elif res.get("search"):
        notes.append(
            "Clinch statuses are proven by strict win-count arithmetic. "
            "Eliminations are proven by a search over every remaining "
            "schedule for a path into the top two under the full "
            "tiebreaker: a team listed as eliminated has none. Each "
            "team's page shows its cheapest path. Exhaustive scenario "
            "math unlocks when the remaining schedule becomes enumerable.")
    else:
        notes.append(
            "Clinch/elimination statuses are proven by strict win-count "
            "arithmetic — no tiebreaker can undo them. Exhaustive scenario "
            "math unlocks when the remaining schedule becomes enumerable.")
    if n_sims:
        notes.append(
            f"Percentages are championship-game odds from {n_sims:,} season "
            f"simulations (win probabilities from an ensemble of "
            f"{', '.join(model_label(n, systems) for n in sorted(systems))}); "
            f"proofs override odds.")
        # Say it when most of the ensemble is running last season's numbers.
        # A reader is entitled to know that August odds rest on how teams
        # finished in December, and how much that has been discounted.
        stale = sorted(n for n, s in systems.items() if s.get("regressed"))
        if stale:
            notes.append(
                f"{', '.join(stale)} "
                f"{'has' if len(stale) == 1 else 'have'} not published for "
                f"this season yet, so {'its' if len(stale) == 1 else 'those'} "
                f"ratings are last season's finals, regressed toward the mean. "
                f"Simulations also draw each team's true strength rather than "
                f"trusting its rating exactly, which is why early-season odds "
                f"sit closer to even than the ratings alone would suggest.")
    return CLINCH_CARD.format(
        body=body, note=" ".join(notes), chip=chip,
        tail=CLINCH_TAIL if tail is None else tail)


# The percentage needs saying out loud. It is the chance of reaching the
# championship game — which TWO teams do — so the column adds to about 200%
# and not to 100%. Without that sentence a reader takes 57.2% for "chance to
# win the Big 12", then finds the column summing to twice what it should and
# has no way to tell which of the two readings is wrong.
CLINCH_CARD = """<div class=card id=clinchcard>
  <h2>Championship race{chip}</h2>
  <div id=raceout>{body}
  <p class=note>The percentage is the chance of <b>reaching the championship
  game</b>, not of winning it or of finishing first. Two teams get there, so
  these add up to about 200%. {note} {tail}</p></div>
</div>"""

# Everywhere but The Lab, this card is the build's last word on the race.
CLINCH_TAIL = "Reflects real results only — what-if picks don't change it."

# On The Lab it is the first word instead: the server paints the real season
# so the two pages agree at load — same proofs, same 10,000 simulations — and
# race.js takes the card over the moment a pick makes the season hypothetical.
CLINCH_TAIL_LAB = ("Reflects real results until you pick a game; from then on "
                   "it re-runs in your browser on the season your picks "
                   "describe.")



BRIEF_CSS = inline("brief.css")


def lab_week(g, season):
    """pk_week, falling back to CFBD's field when there is no kickoff yet.

    week_of reads the Central-local date off the kickoff and returns None
    without one, and a game whose time is not set still has to land under
    some heading."""
    w = pk_week(g, season)
    return g["week"] if w is None else w


def _prev_week_state(games, systems, overrides, last_week, season):
    """Re-run the season as it stood before `last_week` so the Brief can say
    what actually changed. Same truncated-replay trick the RSS wraps use.

    THE SAME n AS THE LIVE RUN, and that is not a detail. This used to ask for
    4,000 while the page it is compared against ran the default 10,000, so the
    two sides were different sample sizes of the same distribution and the
    difference between them was mostly sampling error. Measured on week 0 of
    2026: a non-conference result, which cannot move a conference title race
    at all, produced a false signal of up to 1.7 points and pushed five teams
    over the print threshold. Five teams is exactly what the card showed."""
    prev = [dict(g) for g in games]
    for g in prev:
        if lab_week(g, season) >= last_week and not g.get("ccg"):
            g["completed"] = False
            g["home_points"] = g["away_points"] = None
    sims = (engine.simulate(prev, systems, overrides)
            if systems else {})
    rows = engine.standings(prev, overrides)
    cl = engine.clinch_analyze(prev, overrides, budget=2)
    cx = engine.chaos_index(rows, cl, sims) if sims else None
    return {"sims": sims, "rows": rows, "chaos": cx, "clinch": cl["teams"]}


def build_brief(year, games, overrides, systems, sims, matchcard,
                canon=None):
    """The Brief: what changed this week. Deliberately not a second copy of
    The Race — this page is movement, not reference."""
    done = [g for g in games if g["completed"] and not g.get("ccg")
            and rules.has_score(g)]
    stand_rows = engine.standings(games, overrides)
    cl = engine.clinch_analyze(games, overrides)
    cx = engine.chaos_index(stand_rows, cl, sims) if sims else None
    # Eastern, like the footer on the same page: in UTC an evening build
    # dated the Brief tomorrow.
    _now = datetime.datetime.now(zoneinfo.ZoneInfo("America/New_York"))
    stamp = f"{_MON[_now.month - 1]} {_now.day}"
    parts = []

    if not done:
        board = sorted(((v["p_ccg"], t) for t, v in sims.items()
                        if not t.startswith("_")), reverse=True)[:3] if sims else []
        opener = min((g for g in games if g["start"]),
                     key=lambda g: g["start"], default=None)
        lede = "The season has not kicked off yet. "
        if opener:
            lede += (f"It opens {esc(game_date(opener, 'long'))} "
                     f"with {esc(opener['away'])} at {esc(opener['home'])}. ")
        if board:
            lede += ("The models make "
                     + ", ".join(f"<b>{esc(t)}</b> {p:.0%}" for p, t in board)
                     + " the likeliest championship-game participants.")
            # The caveat belongs where the numbers are, not only on the full
            # board. In August these rest on December's ratings.
            if any(s.get("regressed") for s in systems.values()):
                lede += (" Preseason odds lean on last season's ratings, "
                         "regressed toward the mean, and allow for how much "
                         "a rating can be wrong about a team this early. ")
        parts.append(
            f"<div class=card><h2>Preseason</h2><p>{lede}</p>"
            f"<p class=note>This page fills with movement — who rose, who "
            f"fell, and what it cost them — once games are played. For the "
            f"full board any time, see <a href=race.html>The Race</a>.</p>"
            f"</div>")
        upcoming = [g for g in games if not g["completed"]][:8]
        if upcoming:
            parts.append("<div class=card><h2>First up</h2><ul class=games>"
                         + "".join(game_row(g, pages=year == LIVE_YEAR)
                                   for g in upcoming)
                         + "</ul></div>")
        body = f"<p class=briefstamp>The Brief &middot; {esc(stamp)}</p>" + "".join(parts)
        return build_subpage(
            "The Brief", "brief", body, year, matchcard, canon=canon,
            desc=("The Big 12 championship race with the official "
                  "tiebreaking procedures applied to live results."))

    # pk_week, not CFBD's. Week 0 of 2026 is one game in Dublin on August 29,
    # and CFBD files it under week 1 along with the following weekend, so the
    # Brief announced "Week 1 is in the books" on the morning after week 0,
    # while the schedule and the pick'em both called the same game week 0.
    last_week = max(lab_week(g, year) for g in done)
    prev = _prev_week_state(games, systems, overrides, last_week, year)
    week_games = [g for g in done if lab_week(g, year) == last_week]

    # The title game is a week of its own and `done` leaves it out, so without
    # this the Brief stopped at the last regular Saturday and never said who
    # won the league.
    final = title_game(games)
    if final:
        won, lost, by = title_result(final)
        rec = next(r for r in stand_rows if r["team"] == won)
        link = (f" <a class=gamelink href='/schedule/game/{game_slug(final)}'>"
                f"{icon('note')}Recap</a>" if year == LIVE_YEAR else "")
        parts.append(
            f"<div class=card id=champion><h2>{esc(won)} won the Big 12</h2>"
            f"<p><b>{esc(won)}</b> beat {esc(lost)} {by} in the championship "
            f"game on {esc(game_date(final, 'long'))}, after going "
            f"{rec['conf_w']}&ndash;{rec['conf_l']} in the conference."
            f"{link}</p></div>")
        # The page's last word, so it carries the date of the news and not of
        # the build: it is rebuilt daily until the next season replaces it.
        stamp = game_date(final, "long")

    # A week is not over because its first games are. Week 1 of 2026 opened
    # with three Thursday games and twelve still on the schedule, and the
    # unconditional "in the books" declared the week finished with most of it
    # unplayed. Count what is left in the same week and say so.
    n_left = sum(1 for g in games
                 if not g.get("ccg") and not g["completed"]
                 and lab_week(g, year) == last_week)
    n_wk = len(week_games)
    if n_left:
        lede_bits = [f"<b>Week {last_week}</b> is in motion"]
        if week_games:
            lede_bits[0] += (
                f" &mdash; {n_wk} game{'' if n_wk == 1 else 's'} involving "
                f"Big 12 teams {'is' if n_wk == 1 else 'are'} final, "
                f"{n_left} still to play")
    else:
        lede_bits = [f"<b>Week {last_week}</b> is in the books"]
        if week_games:
            lede_bits[0] += (f" &mdash; {n_wk} game{'' if n_wk == 1 else 's'} "
                             f"involving Big 12 teams")
    if cx and prev["chaos"]:
        d = cx["score"] - prev["chaos"]["score"]
        if abs(d) >= 2:
            lede_bits.append(
                f"the Chaos Index {'rose' if d > 0 else 'fell'} {abs(d)} to "
                f"<b>{cx['score']}</b> ({esc(cx['label'].lower())})")
        else:
            lede_bits.append(f"the Chaos Index held at <b>{cx['score']}</b> "
                             f"({esc(cx['label'].lower())})")
    # rank 1 is only a leader when the tiebreaker put it there. An unresolved
    # tie still hands out ranks 1 through n, alphabetically, so after week 4
    # of 2026 this named Arizona State as leading eight teams at 1-0 that
    # nothing had separated. display_ranks is what the standings table
    # prints, "T1" for exactly that case, so the lede reads from it too.
    lead = [r for r in stand_rows if r["rank"] == 1]
    if lead:
        r = lead[0]
        rec = f"{r['conf_w']}&ndash;{r['conf_l']}"
        ranks = display_ranks(stand_rows)
        tied = [x["team"] for x in stand_rows if ranks.get(x["team"]) == "T1"]
        words = ["zero", "one", "two", "three", "four", "five", "six",
                 "seven", "eight", "nine", "ten", "eleven", "twelve",
                 "thirteen", "fourteen", "fifteen", "sixteen"]
        if len(tied) > 3:
            n = len(tied)
            lede_bits.append(f"{words[n] if n < len(words) else n} teams "
                             f"share the lead at {rec}")
        elif len(tied) > 1:
            names = [f"<b>{esc(t)}</b>" for t in tied]
            joined = (" and ".join(names) if len(names) == 2
                      else f"{names[0]}, {names[1]} and {names[2]}")
            lede_bits.append(f"{joined} share the lead at {rec}")
        else:
            over = not any(g["conference_game"] and not g.get("ccg")
                           and not g["completed"] for g in games)
            lede_bits.append(f"<b>{esc(r['team'])}</b> "
                             f"{'finished first' if over else 'leads the standings'}"
                             f" at {rec}")
    parts.append(f"<div class=card><h2>Week {last_week}</h2>"
                 f"<p>{'; '.join(lede_bits)}.</p></div>")

    if sims and prev["sims"]:
        moves = []
        for t, v in sims.items():
            if t.startswith("_"):
                continue
            was = prev["sims"].get(t, {}).get("p_ccg")
            if was is None:
                continue
            moves.append((v["p_ccg"] - was, t, was, v["p_ccg"]))
        moves.sort(reverse=True)
        # ABOVE THE NOISE, not above zero. Both sides of this comparison are
        # Monte Carlo runs, and two runs of the same season disagree with each
        # other on the seed alone: at 40,000 that spread measures 0.31 points
        # on average and 0.80 at the tail. The old 0.005 sat far under it, so
        # the card printed sampling error as though the week had caused it.
        #
        # One point clears the tail with margin. Retune this if N_SIMS moves
        # again: at 10,000 the tail was 1.7 and a point would not have been
        # enough. A conference weekend that really moves a team moves it by
        # five to twenty, so nothing worth reading is lost either way.
        NOISE = 0.01
        up = [m for m in moves if m[0] > NOISE][:5]
        down = [m for m in moves if m[0] < -NOISE][-5:][::-1]

        def was_out(t):
            return prev["clinch"].get(t, {}).get("status") == "eliminated"

        def now_out(t):
            return cl["teams"].get(t, {}).get("status") == "eliminated"

        def movement_rows(items):
            out = []
            for d, t, was, now in items:
                col = winpct_color(1.0 if d > 0 else 0.0)
                # Columns, like every other row list on this site. Run
                # inline, the team name's length decided where the swing
                # and the before/after landed on each line.
                out.append(
                    f"<div class=clrow><div class=movemain>"
                    f"{logo_img(t, 16)}<b class=clteam>"
                    f"{team_name(t, logo=False)}</b>"
                    f"<span class=movepts style='color:{col}'>"
                    f"{'+' if d > 0 else ''}{d * 100:.0f} pts</span>"
                    f"<span class=dim>{fmt_prob(was, out=was_out(t))} &rarr; "
                    f"{fmt_prob(now, out=now_out(t))}"
                    f" to reach the title game</span>"
                    f"</div></div>")
            return "".join(out)

        if up or down:
            parts.append(
                "<div class=card><h2>What the week cost and bought</h2>"
                + (("<p class=note>Risers</p>" + movement_rows(up)) if up else "")
                + (("<p class=note>Fallers</p>" + movement_rows(down)) if down else "")
                + "<p class=note>Change in championship-game probability "
                  "against the same simulation run on last week's results."
                  "</p></div>")

    news = []
    for t, info in cl["teams"].items():
        before = prev["clinch"].get(t, {}).get("status")
        if info["status"] != before and info["status"] != "alive":
            verb = ("clinched a championship-game berth"
                    if info["status"] == "clinched"
                    else "was eliminated from contention")
            news.append(f"<li><b>{esc(t)}</b> {verb}.</li>")
    if news:
        parts.append("<div class=card><h2>Status changes</h2><ul>"
                     + "".join(news) + "</ul></div>")

    if week_games:
        # "so far" while the week is still running: the list is honest about
        # what has finished, the heading should be too.
        parts.append(f"<div class=card>"
                     f"<h2>Week {last_week} finals"
                     f"{' so far' if n_left else ''}</h2>"
                     "<ul class=games>"
                     + "".join(game_row(g, pages=year == LIVE_YEAR)
                               for g in week_games[::-1])
                     + "</ul></div>")

    lev = leverage_of(sims)
    if lev:
        items = "".join(
            f"<li>{team_name(e['away'], 14)} at "
            f"{team_name(e['home'], 14)} <span class=dim>"
            f"&mdash; {e['total'] * 100:.0f} points of a title-game berth "
            f"change hands</span></li>" for e in lev[:3])
        parts.append(f"<div class=card><h2>What to watch next</h2>"
                     f"<ul>{items}</ul><p class=note>Full board on "
                     f"<a href=race.html>The Race</a>.</p></div>")

    body = f"<p class=briefstamp>The Brief &middot; {esc(stamp)}</p>" + "".join(parts)
    return build_subpage(
        "The Brief", "brief", body, year, matchcard, canon=canon,
        desc=("What changed in the Big 12 race this week: who rose, who fell, "
              "what clinched, and what the next slate decides — the official "
              "tiebreaking procedures applied to live results."))


SUBPAGE_EXTRA_CSS = inline("subpage.css")


def build_subpage(title, active, body, year, matchcard,
                  canon=None, desc=None, head="", section="tiebreaker",
                  page="", up="", subnavon=True, og=None):
    """`og` is (url, width, height) for a page with a preview image of its
    own; every other page shares the section's card."""
    sect_title = SECTIONS[section]["title"]
    head_title = (sect_title if title == sect_title
                  else f"{title} — {sect_title}")
    # rel=alternate claims another representation of THIS page. From a
    # pick'em page BASE points at ../tiebreaker/, so the unconditional version
    # advertised the tiebreaker's feed as an alternate form of the slate.
    rss = ("" if section == "pickem"
           else f"<link rel=alternate type=application/rss+xml "
                f"href={BASE}feed.xml>")
    social = ""
    if canon:
        social = f"""<link rel=canonical href="{canon}">
<meta name=description content="{esc(desc or '')}">
<meta property=og:type content=website>
<meta property=og:site_name content=Big12ology>
<meta property=og:title content="{esc(head_title)}">
<meta property=og:description content="{esc(desc or '')}">
<meta property=og:url content="{canon}">
<meta property=og:image content="{og[0] if og else 'https://big12ology.com/season/og.png'}">
<meta property=og:image:width content={og[1] if og else 1200}>
<meta property=og:image:height content={og[2] if og else 630}>
<meta name=twitter:card content=summary_large_image>"""
    return f"""<!doctype html>
<html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>{esc(head_title)}</title>
{social}
<link rel=icon type=image/svg+xml href="{BASE}favicon.svg">
<link rel=icon type=image/png sizes=32x32 href="{BASE}favicon-32.png">
<link rel=apple-touch-icon href="{BASE}favicon-180.png">
{BOOT_THEME}
{BOOT_CARDS}
<link rel=stylesheet href="{BASE}{asset_v("brand.css")}">
<script defer src="{BASE}{asset_v("theme.js")}"></script>
<script src="{BASE}{asset_v("state.js")}"></script>
<script src="{BASE}{asset_v("metrics.js")}"></script>
<script defer src="{BASE}{asset_v("cards.js")}"></script>
{rss}
<style>
{BRIEF_CSS}

{SUBPAGE_EXTRA_CSS}
</style>
<script defer src="{BASE}{asset_v("scrollcue.js")}"></script>{head}</head><body>
<a class=skip-link href="#main">Skip to content</a>
{topbar(section, year, BASE, acct=section in POOL_SECTIONS)}
{tracker_top(year, active, matchcard, section, page, up, subnavon=subnavon,
             yearpills=section not in POOL_SECTIONS)}
{body}
</main>
{footer()}
{BEACON}
</body></html>"""


# Times are stored as UTC and read by people in six zones. The server writes
# Eastern, which is how the sport publishes a kickoff and is a defensible
# answer with no JavaScript at all; the inline script below rewrites each one
# to the reader's own zone and says which zone that is. A time with no zone
# beside it is the actual failure here — it reads as local and is not.
LOCAL_TIME_JS = """<script>
(function () {
  // The server writes the kickoff in the venue's own zone, because that is
  // how schools publish it and how a reader checks this page against
  // theirs. This adds the reader's own clock beside it, and only when the
  // two actually differ — telling somebody in Tucson that 7pm MST is 7pm
  // their time is noise.
  //
  // It sits in <head>, so the rows do not exist yet; an inline script
  // cannot be deferred, and waiting for the parser is the whole job.
  function localize() {
    var mine;
    try { mine = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch (e) {}
    document.querySelectorAll("time[data-kick]").forEach(function (el) {
      var d = new Date(el.getAttribute("datetime"));
      if (isNaN(d)) return;
      var venue = el.getAttribute("data-tz");
      if (!mine || !venue) return;
      var fmt = function (tz) {
        return new Intl.DateTimeFormat([], {
          hour: "numeric", minute: "2-digit", timeZone: tz
        }).format(d);
      };
      var here, there;
      try { here = fmt(mine); there = fmt(venue); } catch (e) { return; }
      if (here === there) return;
      var span = document.createElement("span");
      span.className = "yourtime";
      span.textContent = " (" + here + " your time)";
      el.insertAdjacentElement("afterend", span);
    });
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", localize);
  } else {
    localize();
  }
})();
</script>"""


# The glyph set, drawn once per page and referenced by <use>. A webfont for
# two dozen icons is absurd — this is a couple of kilobytes, needs no request,
# and inherits currentColor, so both themes and the accent colors come free.
# Paths from Tabler Icons (MIT, https://tabler.io/icons); the same treatment
# the Archivo license gets in fonts/OFL.txt.
ICONS = {
    "clock": "<circle cx='12' cy='12' r='9'/><path d='M12 7v5l3 3'/>",
    "pin": ("<path d='M9 11a3 3 0 1 0 6 0a3 3 0 0 0 -6 0'/>"
            "<path d='M17.657 16.657 13.414 20.9a2 2 0 0 1 -2.827 0l-4.244"
            " -4.243a8 8 0 1 1 11.314 0z'/>"),
    "tv": ("<rect x='3' y='7' width='18' height='13' rx='2'/>"
           "<path d='M16 3l-4 4l-4 -4'/>"),
    # A roof over a floor, for the games where the sky is not part of the
    # story. Tabler's "building-arch", same license as the rest.
    "roof": ("<path d='M3 21h18'/><path d='M4 21v-10a8 8 0 0 1 16 0v10'/>"
             "<path d='M9 21v-9a3 3 0 0 1 6 0v9'/>"),
    # Tabler's "temperature". The sun glyph already means "fine weather" on
    # the slate, so it cannot also mean "this is the temperature" on a card
    # that prints wind and rain beside it.
    "temp": ("<path d='M10 13.5a4 4 0 1 0 4 0v-8.5a2 2 0 0 0 -4 0v8.5'/>"
             "<path d='M10 9h4'/>"),
    "sun": ("<circle cx='12' cy='12' r='4'/><path d='M3 12h1m8 -9v1m8 8h1m-9"
            " 8v1m-6.4 -15.4l.7 .7m12.1 -.7l-.7 .7m0 11.4l.7 .7m-12.1 -.7l-.7"
            " .7'/>"),
    "wind": ("<path d='M5 8h8.5a2.5 2.5 0 1 0 -2.34 -3.24'/>"
             "<path d='M3 12h15.5a2.5 2.5 0 1 1 -2.34 3.24'/>"
             "<path d='M4 16h5.5a2.5 2.5 0 1 1 -2.34 3.24'/>"),
    "rain": ("<path d='M7 18a4.6 4.4 0 0 1 0 -9a5 4.5 0 0 1 11 2h1a3.5 3.5 0"
             " 0 1 0 7h-1'/><path d='M11 20v1m4 -3v1m-8 -1v1'/>"),
    # Tabler's "cloud-snow" and "cloud-storm": the rain glyph's cloud with
    # flakes or a bolt under it, so the three read as one family and the
    # thing that changes is the thing that fell.
    "snow": ("<path d='M7 18a4.6 4.4 0 0 1 0 -9a5 4.5 0 0 1 11 2h1a3.5 3.5 0"
             " 0 1 0 7h-1'/><path d='M11 15v.01m0 3v.01m0 3v.01m4 -4v.01m0"
             " 3v.01m-8 -4v.01m0 3v.01'/>"),
    "storm": ("<path d='M7 18a4.6 4.4 0 0 1 0 -9a5 4.5 0 0 1 11 2h1a3.5 3.5"
              " 0 0 1 0 7h-1'/><path d='M13 14l-2 4l3 0l-2 4'/>"),
    "history": ("<path d='M12 8v4l3 3'/><path d='M3.05 11a9 9 0 1 1 .5 4m-.5"
                " 5v-5h5'/>"),
    "chart": ("<path d='M3 20h18'/><rect x='5' y='12' width='4' height='8'/>"
              "<rect x='10' y='8' width='4' height='12'/>"
              "<rect x='15' y='4' width='4' height='16'/>"),
    "note": ("<rect x='4' y='4' width='16' height='16' rx='2'/>"
             "<path d='M9 8h6M9 12h6M9 16h3'/>"),
    "out": ("<path d='M12 6H6a2 2 0 0 0 -2 2v10a2 2 0 0 0 2 2h10a2 2 0 0 0 2"
            " -2v-6'/><path d='M11 13l9 -9'/><path d='M15 4h5v5'/>"),
    # The Lab's controls. Every one of them is paired with a word, so they are
    # decoration in the same sense the slate's are — but they carry the colour
    # that says which of three jobs a button does, and the ones on a toggle
    # flip with the label so the glyph never contradicts the word beside it.
    "star": ("<path d='M12 17.75l-6.172 3.245l1.179 -6.873l-5 -4.867l6.9"
             " -1.002l3.086 -6.253l3.086 6.253l6.9 1.002l-5 4.867l1.179"
             " 6.873z'/>"),
    # Tabler's "sparkles", for filling in only the gaps: the same chalk as the
    # star, applied where the reader has not spoken.
    "spark": ("<path d='M16 18a2 2 0 0 1 2 2a2 2 0 0 1 2 -2a2 2 0 0 1 -2 -2a2"
              " 2 0 0 1 -2 2z'/><path d='M16 6a2 2 0 0 1 2 2a2 2 0 0 1 2 -2a2"
              " 2 0 0 1 -2 -2a2 2 0 0 1 -2 2z'/><path d='M9 18a6 6 0 0 1 6"
              " -6a6 6 0 0 1 -6 -6a6 6 0 0 1 -6 6a6 6 0 0 1 6 6z'/>"),
    # Single, for one disclosure; the doubles below are "expand ALL". The
    # same path cards.js draws for the card-level toggle, so a chevron means
    # the same thing at both levels of the market card rather than looking
    # like two unrelated controls that happen to point down.
    "chev": "<path d='M6 9l6 6l6 -6'/>",
    "chevdown": "<path d='M7 7l5 5l5 -5'/><path d='M7 13l5 5l5 -5'/>",
    "chevup": "<path d='M7 11l5 -5l5 5'/><path d='M7 17l5 -5l5 5'/>",
    "filter": ("<path d='M4 4h16v2.172a2 2 0 0 1 -.586 1.414l-4.414"
               " 4.414v7l-6 2v-8.5l-4.48 -4.928a2 2 0 0 1 -.52"
               " -1.345v-2.227z'/>"),
    "filteroff": ("<path d='M8 4h12v2.172a2 2 0 0 1 -.586 1.414l-3.914"
                  " 3.914m-.5 3.5v4l-6 2v-8.5l-4.489 -4.923a2 2 0 0 1 -.511"
                  " -1.34v-2.237'/><path d='M3 3l18 18'/>"),
    "share": ("<path d='M6 12m-3 0a3 3 0 1 0 6 0a3 3 0 1 0 -6 0'/>"
              "<path d='M18 6m-3 0a3 3 0 1 0 6 0a3 3 0 1 0 -6 0'/>"
              "<path d='M18 18m-3 0a3 3 0 1 0 6 0a3 3 0 1 0 -6 0'/>"
              "<path d='M8.7 10.7l6.6 -3.4'/><path d='M8.7 13.3l6.6 3.4'/>"),
    "check": "<path d='M5 12l5 5l10 -10'/>",
    "eraser": ("<path d='M19 20h-10.5l-4.21 -4.3a1 1 0 0 1 0 -1.41l10 -10a1 1"
               " 0 0 1 1.41 0l5 5a1 1 0 0 1 0 1.41l-9.2 9.3'/>"
               "<path d='M18 13.3l-6.3 -6.3'/>"),
}


def icon_sprite():
    """The whole set, hidden, once per page."""
    syms = "".join(
        f"<symbol id='i-{k}' viewBox='0 0 24 24' fill='none' "
        f"stroke='currentColor' stroke-width='2' stroke-linecap='round' "
        f"stroke-linejoin='round'>{v}</symbol>" for k, v in ICONS.items())
    return (f"<svg class=sprite width=0 height=0 aria-hidden=true "
            f"style='position:absolute'>{syms}</svg>")


def icon(name, cls="gi"):
    """Decorative by contract: the text beside it always says the same
    thing, so a reader who never sees the glyph loses nothing."""
    return (f"<svg class='{cls}' aria-hidden=true><use href='#i-{name}'/>"
            f"</svg>")


def load_time_notes():
    """Games whose kickoff a school publishes differently. Flags, not
    corrections — see data/time-notes.json."""
    p = os.path.join(HERE, "data", "time-notes.json")
    try:
        raw = json.load(open(p))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in raw.items() if not k.startswith("_")}


TIME_NOTES = load_time_notes()


def time_note(g):
    """A marker beside a contested kickoff. The number stays as fetched —
    everything else on the site is computed from it, and a clock edited in
    one place drifts from the rest in silence. This says the source is
    contested and names the other one."""
    n = TIME_NOTES.get(str(g.get("id")))
    if not n:
        return ""
    said = n.get("published", "")
    try:
        h, m = (int(x) for x in said.split(":"))
        ampm = "AM" if h < 12 else "PM"
        said = f"{h % 12 or 12}:{m:02d} {ampm}"
    except (ValueError, AttributeError):
        pass
    title = (f"{n.get('note', '')} Shown as fetched from "
             f"collegefootballdata.com; {esc(n.get('source', 'the school'))} "
             f"lists {said}.")
    return (f"<abbr class=timeflag title=\"{esc(title)}\" "
            f"aria-label=\"{esc(title)}\">*</abbr>")


def kickoff(g):
    """Kickoff in the venue's own zone, which is how every school and the
    conference publish it — a reader checking this page against a school's
    page should find the same number. The script beside it adds the
    reader's own time when the two differ, so nobody has to do the
    arithmetic either.

    Eastern is the fallback for a venue we have no zone for. CFBD publishes
    a placeholder hour for games with no window announced, so a TBD game
    says so rather than inventing 8pm.
    """
    iso = g.get("start")
    if not iso:
        return "<span class=dim>time TBD</span>"
    if g.get("start_tbd"):
        return (f"<span class=dim>{esc(game_date(g))} · time TBD</span>")
    try:
        when = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return "<span class=dim>time TBD</span>"
    tzname = g.get("venue_tz") or "America/New_York"
    try:
        zone = zoneinfo.ZoneInfo(tzname)
    except Exception:
        tzname, zone = "America/New_York", zoneinfo.ZoneInfo("America/New_York")
    local = when.astimezone(zone)
    # %Z gives the zone the venue actually keeps — MST for Arizona in
    # September, where its neighbors are on MDT. That distinction is the
    # whole reason a kickoff gets misread by an hour.
    label = local.strftime("%Z") or "local"
    stamp = (f'<time data-kick datetime="{esc(iso)}" '
             f'data-tz="{esc(tzname)}">'
             f"{_DOW[local.weekday()][:3]} {local.strftime('%-I:%M %p')} "
             f"{esc(label)}</time>")
    return stamp + time_note(g)


def where(g):
    """Venue and city, once the season's data carries them. Fetches before
    the venue fields existed simply have nothing to say here."""
    bits = [g.get("venue"), g.get("venue_city")]
    plain = " · ".join(b for b in bits if b)
    line = " · ".join(esc(b) for b in bits if b)
    if not line:
        return ""
    if g.get("neutral_site"):
        line += " <span class=dim>(neutral)</span>"
        plain += " (neutral)"
    # Wrapped, and this is not decoration. The card's two-column row clips
    # long lines with .slatemeta > div > :not(svg), which is an ELEMENT
    # selector — a bare text node matches nothing, so the venue never
    # truncated and "Bill Snyder Family Stadium · Manhattan, KS" ran straight
    # out of its column and under the broadcast beside it.
    #
    # The title carries the whole string, because the fix that stopped the
    # collision is also what hides the end of the longest names. A tooltip on
    # text that happens to fit is harmless; a stadium a reader cannot finish
    # reading is not. Plain text, assembled separately — the visible line has
    # a span in it by then.
    return (f"<div class=slatewhere>{icon('pin')}"
            f"<span title=\"{esc(plain)}\">{line}</span></div>")


# Above these it stops being weather and starts being a factor in the game,
# so the number takes the warning color and the glyph changes with it. A
# reader scanning sixteen cards should find the miserable one without
# reading a single figure.
WIND_WARN = 20      # mph
RAIN_WARN = 50      # percent


def precip_kind(w):
    """(word, glyph) for what the chance is a chance OF.

    Open-Meteo's probability covers anything falling, so "rain" was wrong for
    a November night in Ames. weather.py names the type from the models'
    expected amounts and votes on thunder; a record written before it did
    either carries neither, and reads as rain, which is what it always said.
    Thunder outranks the type: a storm at kickoff means lightning holds, and
    that is the fact a reader needs whether what falls is rain or snow."""
    if w.get("thunder"):
        return "storms", "storm"
    if w.get("precipType") == "snow":
        return "snow", "snow"
    return "rain", "rain"


def fell(w):
    """What a played game's record says fell in the kickoff hour, or None.

    The amount, never the chance. A record used to carry only the forecast's
    probability, and the page printed it under a final score as "rain that
    hour", which reads as a measurement and was not one. A record with no
    amount (written before amounts were kept, and past the ~92 days Open-Meteo
    still serves) says nothing about precipitation rather than that.

    Snow is its depth and rain its water, which is how either is ever
    reported. Under a hundredth of an inch of water is dry."""
    if w.get("precipIn") is None:
        return None
    if w.get("precipType") == "snow" and (w.get("snowIn") or 0) >= 0.1:
        return f"{w['snowIn']:.1f} in", "snow"
    if w["precipIn"] < 0.01:
        return "Dry", None
    return f"{w['precipIn']:.2f} in", "rain"


def weather_line(g):
    """The forecast inside sixteen days, the venue's average beyond it.

    Both are three numbers on one line. The average is muted, prefixed with
    the word that makes it not a forecast, and carries the history glyph —
    it is a fact about the place, not a claim about the day, and it must
    never be mistakable for one.
    """
    # Indoors, the line has nothing to report. A dome's forecast is a
    # statement about the parking lot: it does not move a ball, a kicker or a
    # crowd, and printed in the same slot as Lubbock in a crosswind it reads
    # as though it might. Say where the game is instead — which is the one
    # fact the weather line was standing in for.
    #
    # CFBD's flag does not separate a fixed roof from a retractable one, and
    # nothing published says in August whether Mercedes-Benz will be open in
    # September. "Indoors" is what is true of the building either way; a
    # temperature would be a guess about a roof nobody has decided yet.
    if g.get("dome"):
        return (f"<div class='slatewx dim' title='A domed or roofed stadium. "
                f"The forecast is left off because it is not about the "
                f"game.'>{icon('roof')}<span>Indoors</span></div>")

    w = g.get("weather")
    if w:
        wind = w.get("windMph")
        rain = w.get("precipChance")
        windy = wind is not None and round(wind) >= WIND_WARN
        # A modeled thunderstorm warns at any percentage. It took a majority
        # of the models to put it there, and the percentage is the chance of
        # anything falling, not the chance of the storm.
        storm = bool(w.get("thunder"))
        wet = storm or (rain is not None and round(rain) >= RAIN_WARN)
        kind, kglyph = precip_kind(w)
        parts = [f"{round(w['tempF'])}&deg;F"]
        if wind is not None:
            mph = f"{round(wind)} mph"
            parts.append(f"<span class=wxwarn>{mph}</span>" if windy else mph)
        if rain is not None:
            pct = f"{round(rain)}% {kind}"
            parts.append(f"<span class=wxwarn>{pct}</span>" if wet else pct)
        glyph = kglyph if wet else ("wind" if windy else "sun")
        cls = "gi wxwarn" if wet or windy else "gi"
        # A played game's numbers are what happened, not what was expected,
        # and the two must not read alike. The wet/windy warning colours come
        # off with the forecast: they exist to warn somebody deciding whether
        # to go, and nobody is deciding about a game that is over.
        if w.get("observed"):
            said = [f"{round(w['tempF'])}&deg;F"]
            if wind is not None:
                said.append(f"{round(wind)} mph")
            f = fell(w)
            if f:
                amt, what = f
                said.append(f"{amt} {what}" if what else amt.lower())
                if w.get("thunder"):
                    said.append("thunder")
            return (f"<div class=slatewx title='Recorded at the venue for the "
                    f"kickoff hour.'>{icon('history', 'gi')}<span>"
                    + ", ".join(said) + " at kickoff</span></div>")
        return (f"<div class=slatewx>{icon(glyph, cls)}<span>"
                + ", ".join(parts) + "</span></div>")

    n = g.get("normal")
    if not n:
        return ""
    parts = [f"{n['tempF']}&deg;F"]
    if n.get("windMph") is not None:
        parts.append(f"{n['windMph']} mph")
    if n.get("rainPct") is not None:
        parts.append(f"{n['rainPct']}% wet days")
    # The share of days that saw measurable precipitation, snow included
    # (normals.py counts precipitation_sum, which is melted snow and rain
    # alike), and not a chance of rain at kickoff — Miami in September reads 93% and is not
    # wrong. Say which one it is, because the two look identical.
    return (f"<div class='slatewx dim' title='Ten seasons at this venue for "
            f"this two-week window: mean temperature and wind, and the share "
            f"of "
            f"days with measurable rain or snow. Not a forecast.'>"
            f"{icon('history')}<span>Average " + ", ".join(parts)
            + "</span></div>")


def broadcast(g):
    """Who is carrying it. TV first and web after, because one is a channel
    number and the other is an app — and a game on both should not read as
    if it were on two networks. No radio: CFBD's media feed has none."""
    media = g.get("media") or []
    tv = [m["outlet"] for m in media if m.get("type") == "tv"]
    web = [m["outlet"] for m in media if m.get("type") == "web"]
    if not tv and not web:
        return ""
    # One weight for all of them. Bolding the TV window and leaving the
    # stream plain read as two different typefaces rather than as a
    # distinction, and the outlet's own name already says which it is —
    # nobody mistakes ESPN+ for a channel. TV first, streams after.
    names = list(dict.fromkeys(tv + web))
    joined = " / ".join(names)
    return (f"<div class=slatetv>{icon('tv')}"
            f"<span title=\"{esc(joined)}\">{esc(joined)}</span></div>")


def market(g):
    """The line, said the way people say it.

    CFBD stores the home spread — negative means the home team is favored —
    which is a convention, not a sentence. A reader wants a team and a
    number, so name the favorite. A pick'em game has no favorite to name,
    so it says so."""
    ln = g.get("line") or {}
    spread, total = ln.get("spread"), ln.get("over_under")
    bits = []
    if spread is not None:
        if spread == 0:
            bits.append("pick'em")
        else:
            fav = g["home"] if spread < 0 else g["away"]
            bits.append(f"{esc(fav)} {-abs(spread):g}")
    if total is not None:
        bits.append(f"O/U {total:g}")
    if not bits:
        # A card is a fixed shape; a row is not. Saying nothing here leaves
        # a hole that reads as a bug, so the card says what is true.
        return (f"<div class='slateline dim'>{icon('chart')}"
                f"<span>No line posted</span></div>")
    src = book_src(ln)
    return (f"<div class=slateline title='{src[0].upper() + src[1:]}'>"
            f"{icon('chart')}<span>" + " · ".join(bits) + "</span></div>")


def espn_link(g):
    """The box score once it exists, the preview until then. Same id either
    way — CFBD's game id is ESPN's."""
    gid = g.get("id")
    if not gid:
        return ""
    # rules.has_score, like everywhere else, though nothing here can crash on a
    # half-scored row: this one only chooses a destination. A game whose score
    # is half in is a game ESPN has no box score for either, so it gets the
    # preview link and the plain label until both numbers land.
    played = g["completed"] and rules.has_score(g)
    kind = "boxscore" if played else "game"
    # Beside our own Preview link, "Game preview" twice would be two names
    # for two different things. The destination is the label.
    label = "ESPN box score" if played else "ESPN"
    return (f"<a class='slatelink dim' target=_blank rel=noopener "
            f"href='https://www.espn.com/college-football/{kind}/_/gameId/"
            f"{gid}'>{icon('out')}{label}</a>")


def slug_part(name):
    """A team name as it appears in a URL: "Texas A&M" -> "texas-a-m"."""
    keep = [c.lower() if c.isalnum() else "-" for c in name]
    return "".join(keep).strip("-").replace("--", "-")


def game_slug(g):
    """<id>-<away>-at-<home>.html — the id makes it unambiguous and stable,
    the names make a shared link readable."""
    return f"{g['id']}-{slug_part(g['away'])}-at-{slug_part(g['home'])}.html"


def team_slug(team):
    """<team>.html under team/. No id: a team's name is its own stable key
    here, the same string every data file uses."""
    return f"{slug_part(team)}.html"


# The season whose pages are being written. build_season sets it beside
# BASE, and for the same reason: a link to a team's page has to know which
# season's team/ directory it is pointing at, and that is a fact about the
# build in progress, not about the caller.
SEASON = None


def team_href(team):
    """The team's page, relative to the page being written, or None for a
    team that has none: an opponent from outside the conference.

    BASE is the tiebreaker root from here, whichever section this is; the
    season's directory sits under it for an archived year and IS it for
    the live one, which is the same rule year_href applies to the pills."""
    if team not in TEAM_KEY:
        return None
    root = BASE if SEASON in (None, LIVE_YEAR) else f"{BASE}{SEASON}/"
    return f"{root}team/{team_slug(team)}"


def team_name(team, size=16, text=None, logo=True, link=True):
    """A team, named: its mark and its name, the name a link to its page.

    ONE renderer for every place a team is named on a built page. There
    were eleven, each a mark beside an escaped string, and linking them one
    at a time would have left the twelfth unlinked. `text` is for the
    places that show the abbreviation; `logo` off is for a table head with
    no room for a mark. A team without a page is named exactly as before.
    `link` off is for a row that is already a link, such as game_row's
    preview link: an anchor inside an anchor is not HTML, and the browser
    resolves it by breaking the outer one apart.
    """
    label = esc(team if text is None else text)
    href = team_href(team) if link else None
    if href:
        label = f"<a class=teamlink href='{href}'>{label}</a>"
    return f"{logo_img(team, size) if logo else ''}{label}"


def joiner(g):
    """"at" for a home game, "vs" for a neutral site.

    A neutral-site game has no home team in the sense the word "at" carries —
    Baylor did not travel to Auburn, they both traveled to Atlanta. The
    data still labels one side home, because a feed needs a column for it,
    and printing that as "at" tells the reader something untrue about who
    had the crowd. The hub has said "vs" since it started showing the next
    kickoff; this is the rest of the site agreeing with it.
    """
    return "vs" if g.get("neutral_site") else "at"


def matchup(g, size=18):
    """Both teams with their marks, scored if it has been played."""
    hn, an = team_name(g["home"], size), team_name(g["away"], size)
    # The else branch already renders exactly what a half-scored game should
    # look like — both names, no figures — so switching the test here does not
    # need a new case, it just stops the comparison below from being reached
    # with a None on one side of it.
    if g["completed"] and rules.has_score(g):
        hw = g["home_points"] > g["away_points"]
        away = (f"<b>{an}</b> {g['away_points']}" if not hw
                else f"{an} {g['away_points']}")
        home = (f"<b>{hn}</b> {g['home_points']}" if hw
                else f"{hn} {g['home_points']}")
    else:
        away, home = an, hn
    tag = ""
    if g.get("ccg"):
        tag = " <span class=ccgtag>Championship</span>"
    elif not g["conference_game"]:
        tag = " <span class=nctag>non-conf</span>"
    return f"{away} <span class=dim>{joiner(g)}</span> {home}{tag}"


def when_line(g):
    """Kickoff, or the word for a game that has already happened."""
    inner = ("<span class=dim>final</span>" if g["completed"]
             else kickoff(g))
    return f"<div class=slatewhen>{icon('clock')}{inner}</div>"


def pickem_line(g):
    """An empty slot for what the pick'em made of this game.

    One gauge, three places on the site, and this is one of them: each side's
    mark, its share of the room, and a bar filled to that share. The pick'em
    card row is where the shape comes from, and the point of repeating it
    exactly is that a reader who has learned it once has learned all three.

    The names used to be the labels and there were no numbers, on the theory
    that at this size the reading is only "which way, and how far". Marks say
    the same thing in a fifth of the width, which is what buys room for the
    two percentages beside them.

    The marks are emitted here rather than fetched because the build already
    has them, and logo_img is the one place that knows which teams have a
    usable one. pickcon.js moves them into the gauge rather than building its
    own, so a team with no mark behaves the same way here as everywhere else.

    Ships empty and hidden. pickcon.js fills whichever of these it finds, in
    one request for the whole page, and leaves the rest alone: no line, no
    lock, too few cards, or no Worker all mean the row simply is not there.
    """
    if not PICKEM_ENABLED:
        return ""
    if not (g.get("line") or {}).get("spread"):
        return ""
    teams_ = load_teams()
    # Full names, not abbreviations. These are no longer drawn: they are what
    # the tooltip and the screen-reader sentence say, and both want the name
    # the reader would use out loud.
    # EMPTY, not a hex, for a team we have no color for. The old fallback
    # baked #252932 in here, which is the light theme's neutral and vanishes
    # against a dark card. It did not show while this was a gradient and the
    # marker carried the number; now the block IS the number, so a side that
    # disappears in dark mode takes the reading with it. pickcon.js puts a
    # theme-aware variable in its place.
    return (f"<div class=slateline data-pkcon='{g['id']}' hidden "
            f"data-ac='{team_color(teams_, g['away'], '')}' "
            f"data-hc='{team_color(teams_, g['home'], '')}' "
            f"data-al=\"{esc(g['away'])}\" data-hl=\"{esc(g['home'])}\">"
            f"<span class=pcmk>{logo_img(g['away'], 13)}</span>"
            f"<span class=pcmk>{logo_img(g['home'], 13)}</span></div>")


def slate_card(g, pages=True, extra=""):
    """One game, with everything a reader needs to go and watch it.

    Sixteen of these are the week. Every line holds one fact and stays on
    one line — the grid is two up rather than four precisely so that the
    longest stadium name still fits.

    `extra` is one more meta row, already marked up, for a caller with one
    more fact about the game: the team pages put the model's line here.
    """
    # Game pages exist for the live season only, so an archived slate must
    # not offer a Preview link — it would point at a 404, and the page that
    # produced it would look perfectly fine doing so.
    ours = (f"<a class=slatelink href='game/{game_slug(g)}'>"
            f"{icon('note')}"
            f"{'Recap' if g['completed'] else 'Preview'}</a>" if pages else "")
    return (f"<div class=slate>"
            f"<div class=slateteams>{matchup(g)}</div>"
            f"<div class=slatemeta>{when_line(g)}{where(g)}"
            f"{broadcast(g)}"
            f"{weather_line(g)}{market(g)}{extra}</div>"
            f"{pickem_line(g)}"
            f"<div class=slatelinks>{ours}{espn_link(g)}</div></div>")


def pk_week(g, season):
    """The week this schedule groups a game under — the pick'em's, not CFBD's.

    NOT g["week"], and the difference is visible rather than academic. CFBD's
    week 1 in 2026 runs August 29 to September 6: nine days and sixteen games,
    of which one is the Dublin opener and the other fifteen are the following
    Thursday-to-Sunday. Grouping by that field put a lone game from the
    previous month at the top of a card headed by its own date, so the header
    was wrong about fifteen of the sixteen games under it.

    pickem.week_of runs Tuesday to Monday off the kickoff's Central-local
    date, which makes every week a single weekend — the same rule the pick'em
    grades on, so the two sections now agree about what week a game is in.
    """
    return pickem_mod.week_of(g, season)


def pk_day(g):
    """The calendar day a game is shown under, or None if it has no kickoff.

    The Central-local date, which is the same clock pk_week uses. Using the
    venue's own zone would read more naturally for one game and would put a
    late West Coast Saturday into Sunday's group on the odd week — a day
    heading that disagreed with the week it sat inside.

    EXCEPT when there is no kickoff to convert. A game with no announced
    window arrives at midnight EASTERN on its date, which is CFBD's
    placeholder and not a time anybody plays at — and converting it to
    Central walks it an hour backwards, into the day before. Week 4 came out
    with seven cards each reading "Sat, Sep 26 · time TBD" filed under a
    heading that said Friday, September 25. The date in the placeholder is
    the real fact about the game; the hour is not, so only the date is used.
    """
    if g.get("start_tbd") and g.get("start"):
        try:
            return datetime.datetime.fromisoformat(
                g["start"].replace("Z", "+00:00")).date()
        except ValueError:
            return None
    k = pickem_mod.kickoff(g)
    return None if k is None else k.astimezone(pickem_mod.CENTRAL).date()


def game_date(g, style="short"):
    """A game's date as a reader would say it.

    pretty_date(g["start"]) was the old spelling and it is wrong for most of
    the season: `start` is UTC, so any kickoff after 6pm Central falls on the
    NEXT UTC day and printed as tomorrow. Eighty-five of 2026's hundred and
    twenty games were listed a day late — "Northern Arizona at Arizona (Sun,
    Sep 6)" for a Saturday night game, "Colorado at Georgia Tech (Fri, Sep 4)"
    for a Thursday one. Nothing caught it because the wrong answer is a
    plausible date next to a real matchup.

    Central rather than the venue's own zone, deliberately: this is the date a
    game is FILED under — the same one pk_week and pk_day use — so a row, its
    day heading and its week can never disagree. The venue's clock is still
    what the game cards print for the kickoff TIME, which is the question
    "when do I watch this" rather than "which day is this on".
    """
    d = pk_day(g)
    return pretty_date(d.isoformat(), style) if d else pretty_date(g.get("start"), style)


def slate_week(games, season):
    """The week the page opens on: the one the next kickoff sits in, and
    once every game is played, the last week of the season."""
    ahead = [g for g in games if not g["completed"] and g.get("start")]
    if ahead:
        return pk_week(min(ahead, key=lambda g: g["start"]), season)
    unplayed = [w for w in (pk_week(g, season) for g in games
                            if not g["completed"]) if w is not None]
    if unplayed:
        return min(unplayed)
    return max((w for w in (pk_week(g, season) for g in games)
                if w is not None), default=None)


def day_blocks(week_games, season, card):
    """A week's games as one block per day, in order.

    Games with no kickoff yet go last under their own heading rather than
    being dropped or guessed at — a schedule that silently omits a game it
    knows about is worse than one that says the time is not set.
    """
    by_day = {}
    for g in week_games:
        by_day.setdefault(pk_day(g), []).append(g)
    # A week played on one day needs no day heading: the card's own header
    # already carries that date, and repeating it reads as a subheading for a
    # group that has nothing to be distinguished from. Week 0 is exactly this
    # case — one game, one Saturday — so it is what the section looks like for
    # the first nine days of the season rather than an edge case.
    single = len(by_day) == 1 and None not in by_day
    out = ""
    for d in sorted(by_day, key=lambda x: (x is None, x)):
        head = ""
        if not single:
            label = "Time to be announced" if d is None \
                else pretty_date(d.isoformat(), "long")
            head = f"<h3 class=dayhead>{esc(label)}</h3>"
        out += (head + "<div class=slatelist>"
                + "".join(card(g) for g in by_day[d]) + "</div>")
    return out


def build_schedule_page(games, ctx):
    """This week's games, in the order they kick off. The grid that used to
    open this page answers a different question — which pairings exist at
    all — and now has its own page; this one answers what is on today."""
    season = ctx.get("year")
    wk = slate_week(games, season)
    week_games = sorted((g for g in games if pk_week(g, season) == wk),
                        key=lambda g: (g.get("start") or "", g["home"]))
    if week_games:
        # The whole span, not the first kickoff. A week that opens Thursday
        # and ends Sunday was being headed "Thu, Sep 3", which is the one date
        # most of the games under it are not on.
        days = sorted(d for d in (pk_day(g) for g in week_games) if d)
        if days:
            lo, hi = pretty_date(days[0].isoformat()), \
                pretty_date(days[-1].isoformat())
            span = f" <span class=dim>&middot; {esc(lo)}</span>" if lo == hi \
                else f" <span class=dim>&middot; {esc(lo)} &ndash; {esc(hi)}</span>"
        else:
            span = ""
        slate = (f"<div class=card id=slate><h2>Week {wk}{span}</h2>"
                 + day_blocks(week_games, season,
                              lambda g: slate_card(
                                  g, pages=bool(ctx.get("game_pages"))))
                 + "<p class=note>Kickoffs are in the venue's own time zone, "
                 "the way a school publishes them, with your clock beside "
                 "it when the two differ. An asterisk marks a time the "
                 "school lists differently — hover it for both. A forecast "
                 "appears about two weeks out; before that the line reads "
                 "what that venue is usually like at this point in the "
                 "season.</p></div>")
    else:
        slate = ("<div class=card id=slate><h2>No games scheduled</h2>"
                 "<p class=note>The season's schedule has not been "
                 "published yet.</p></div>")

    # Grouped by the same week rule as the card above, so a game does not
    # appear under week 1 here and week 0 there. No day subheadings: unlike
    # the cards, game_row already carries each game's date on its own row, and
    # a heading per day would be a second copy of what every line already says.
    rem = sorted((g for g in games
                  if not g["completed"] and pk_week(g, season) != wk),
                 key=lambda g: (pk_week(g, season) if pk_week(g, season)
                                is not None else 99, g["start"] or ""))
    by_week = {}
    for g in rem:
        by_week.setdefault(pk_week(g, season), []).append(g)
    up = ""
    for w in sorted(by_week, key=lambda x: (x is None, x)):
        head = "Week to be announced" if w is None else f"Week {w}"
        up += (f"<h3 class=wkhead>{head}</h3><ul class=games>"
               + "".join(game_row(g, pages=bool(ctx.get("game_pages")))
                         for g in by_week[w]) + "</ul>")
    upcard = (f"<div class=card><h2>The rest of the season</h2>{up}</div>"
              if up else "")
    done = [g for g in games if g["completed"]
            and rules.has_score(g) and pk_week(g, season) != wk]
    done.sort(key=lambda g: g["start"] or "", reverse=True)
    # Grouped by week and counted down from the most recent, which is the same
    # structure "the rest of the season" uses above and the only way to look a
    # particular week back up. It was a flat list of the last forty games —
    # newest first with no headings and a silent cut — so by October week 1
    # had simply fallen off the page and there was nowhere to find it. No cap
    # now: the card collapses, and an archive that hides its oldest half is
    # not one.
    rescard = ""
    if done:
        past = {}
        for g in done:
            past.setdefault(pk_week(g, season), []).append(g)
        blocks = ""
        for w in sorted(past, key=lambda x: (x is None, x), reverse=True):
            head = "Week to be announced" if w is None else f"Week {w}"
            blocks += (f"<h3 class=wkhead>{head}</h3><ul class=games>"
                       + "".join(game_row(g, pages=bool(ctx.get("game_pages")))
                                 for g in past[w]) + "</ul>")
        rescard = (f"<div class=card><h2>Results, newest first</h2>"
                   f"{blocks}</div>")
    return slate + upcard + rescard


def model_card(g, ctx):
    """What four rating systems make of it, against what the market makes
    of it. This is the section nobody else can write: the models are all
    public, but nobody lines them up beside the number and says who
    disagrees."""
    favs = ctx.get("favorites") or {}
    gid = str(g.get("id"))
    rows = []
    for name in MODEL_ORDER:
        f = (favs.get(name) or {}).get(gid)
        if f:
            rows.append((name, f["team"], f["margin"]))
    if not rows:
        return ""
    ln = g.get("line") or {}
    spread = ln.get("spread")
    mkt = None
    if spread is not None and spread != 0:
        mkt = (g["home"] if spread < 0 else g["away"], abs(spread))
    top = max([m for _, _, m in rows] + ([mkt[1]] if mkt else [0])) or 1

    def bar(team, margin, cls=""):
        pct = min(100 * margin / top, 100)
        return (f"<div class='mrow {cls}'><span class=mname>{esc(team)}</span>"
                f"<span class=mbar><i style='width:{pct:.0f}%'></i></span>"
                f"<b class=mval>{margin:g}</b></div>")

    # The year sits under the name rather than beside it: this column is 44px
    # and the bar beside it is the point of the card.
    def sys_label(n):
        y = model_year(n, ctx.get("systems"))
        return f"{esc(n)}{f'<i>{esc(y)}</i>' if y else ''}"

    body = "".join(
        f"<div class=mline><span class=msys>{sys_label(n)}</span>"
        f"{bar(t, m)}</div>" for n, t, m in rows)
    if mkt:
        body += (f"<div class='mline mmarket'><span class=msys>Market</span>"
                 f"{bar(mkt[0], mkt[1], 'market')}</div>")
    # The market row names its source here rather than borrowing the one on
    # the card above it. The two cards are independent — a game page shows
    # both, the slate shows neither in text — and a benchmark row every other
    # row is being judged against is the last place to make a reader go
    # looking for where a number came from.
    #
    # And it is only a CLOSING spread once there is nothing left to close.
    # Before kickoff this is the current average, the same figure printed
    # above as "opened -7" moved to -6.8; calling that a closing line
    # described a number that does not exist yet on the one kind of page —
    # a preview — where this card does its most useful work.
    src = book_src(g.get("line"))
    note = ("Predicted margin in points, each system carrying its own "
            "home-field bump. The year under a name is the season those "
            "ratings come from. The market row is "
            + (f"the closing spread, {src}."
               if g.get("completed")
               else f"the spread as it stands, {src}."))
    # Before a season starts, most of these are last year's numbers pulled
    # toward the mean. A reader comparing against published SP+ deserves to
    # know why ours is smaller rather than assuming one of us is wrong. The
    # labels now say which ones are last season's, so this says what was done
    # to them rather than naming them a second time.
    stale = sorted({n for n in MODEL_ORDER
                    if (ctx.get("systems") or {}).get(n, {}).get("year")
                    not in (None, ctx.get("year"))})
    if stale:
        note += (f" Where that is last season, the rating is regressed toward "
                 f"the mean for how wrong a rating can be about a team this "
                 f"early.")
    if mkt:
        agree = sum(1 for _, t, _ in rows if t == mkt[0])
        if agree == len(rows):
            note += (f" All {len(rows)} systems side with the favorite.")
        elif agree == 0:
            note += " Every system takes the other side."
    return (f"<div class=card id=modelcard><h2>What the models make it</h2>{body}"
            f"<p class=note>{note}</p></div>")


def race_card(g, ctx):
    """What the result does to the championship picture. Conference games
    only — a non-conference result cannot move a conference race."""
    lev = (ctx.get("leverage") or {}).get(str(g.get("id")))
    if not lev or not g.get("conference_game"):
        return ""
    total = lev["total"] * 100
    # d is measured against the home team winning, so a negative number is
    # a team that gains when the away side wins — not one that loses by
    # winning. Say the gain and the result that produces it, or the row
    # reads as nonsense: "Arizona -21% if Arizona wins".
    # Today is never the midpoint between the two branches, and that is the
    # whole insight — it sits nearer whichever branch is likelier. BYU is 23%
    # now, 33% if it wins and 7% if it loses, because it is expected to win:
    # most of the winning branch is already priced in, so the game is worth
    # +10 to BYU rather than the +27 the raw gap suggests. Which is why every
    # cell prints the move as well as the level.
    sims = ctx.get("sims") or {}

    # THE FORK. Two results, two teams, four numbers — the shape of the
    # question a preview is actually asked. A sentence could carry two of
    # them ("33% if BYU wins, 7% if Arizona does") and was carrying exactly
    # two, which made the game look like it was about one team. It is about
    # both, and the other side's number is the half nobody was being shown.
    #
    # Each cell also says what the result MOVES, because a probability with
    # no baseline is a number without a verb: 33% means nothing until you
    # know they were on 23%.
    teams_ = ctx.get("teams") or {}
    # Everybody the result touches, in one component. The teams that are not
    # playing used to sit below this in bars of their own, spanning the two
    # futures with a tick at today — a good drawing of a range, and the wrong
    # answer to the question being asked. A bar sorts its ends high to low,
    # so it could say Texas Tech lives between 57% and 58% and could not say
    # WHICH result put it at which. In the fork the branch is the box the
    # number is standing in, and that ambiguity cannot arise.
    fork = fork_block(g, lev, sims, teams_)
    teach = teach_block(g, lev, (ctx.get("leverage_cond") or {}).get(
        str(g.get("id"))), teams_)

    key = (f"<p class='note swkey'>Two teams reach the championship game "
           f"&mdash; think of that as two berths. The rest of the season is "
           f"played out ten thousand times with this result set and the "
           f"season played around it; the percentages are how often each "
           f"team ends up in a berth, and the arrow is the move from where "
           f"they stand today. <b>100 points is a whole berth</b> changing "
           f"hands. Under the rule in each box are the teams that are not "
           f"playing but whose own chance the result moves by a point or "
           f"more.</p>")
    # Only when the second block is there to be explained. Late in the
    # season it is not, and a paragraph about a distinction the page is no
    # longer drawing is worse than no paragraph.
    why = (f"<p class=note>The second pair of boxes is those same two "
           f"results read the other way. The first asks what the result "
           f"DOES, holding fixed everything the model believes about these "
           f"teams. The second asks what this page will actually say "
           f"afterwards, which is more &mdash; because a win is not only an "
           f"event, it is evidence. Beating a team rated this highly is a "
           f"reason to think better of the winner, and a team thought "
           f"better of wins more of what it plays next. The signed figure "
           f"is that difference: what the game teaches, as against what it "
           f"decides. It shrinks as the ratings settle, and by November "
           f"there is little enough left that these boxes stop "
           f"appearing.</p>") if teach else ""
    return (f"<div class=card id=racecard><h2>What it does to the race</h2>"
            f"<div class=levtotal><b>{total:.0f}</b> "
            f"<span class=dim>points of a title-game berth change hands "
            f"on this result</span></div>{fork}{teach}{key}{why}"
            f"<p class=note>From the same simulations the race card runs. "
            f"100 means a full berth's worth of probability moves on this "
            f"result. Each pair is that team's chance in the two futures, "
            f"not a move from where it stands now &mdash; today's number "
            f"already contains both, weighted by who is likely to "
            f"win.</p></div>")


def series_card(g, ctx):
    """The record between them as conference opponents, and the fact that
    this game is the first tiebreak step if they finish level."""
    wl = ctx.get("series") or {}
    a, b = g["home"], g["away"]
    rec = (wl.get(a) or {}).get(b)
    if not rec or not g.get("conference_game"):
        return ""
    w, l = rec
    if w + l == 0:
        line = f"{esc(a)} and {esc(b)} have never met as conference opponents."
    else:
        line = (f"<b>{esc(a)} {w}&ndash;{l} {esc(b)}</b> as conference "
                f"opponents since 2011.")
    return (f"<div class=card id=seriescard><h2>The series</h2><p>{line}</p>"
            f"<p class=note>If these two finish level in the standings, "
            f"step (a) of the tiebreaker is head-to-head &mdash; which is "
            f"this game. It is the first thing that separates them, before "
            f"any of the six steps below it are read.</p></div>")


def png_size(path):
    """(width, height) from a PNG header, or None.

    Thirty-three bytes and no dependency: a PNG opens with an 8-byte
    signature and then an IHDR chunk whose first two fields are the
    dimensions, big-endian. Adding Pillow to a stdlib-only build to read two
    integers would be the wrong trade by a distance.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(24)
    except OSError:
        return None
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return (int.from_bytes(head[16:20], "big"),
            int.from_bytes(head[20:24], "big"))


def jsonld(obj):
    """A JSON-LD block, escaped for the one thing that can break out of it.

    A `</script>` sequence inside a JSON string ends the element early — the
    browser is scanning for the tag before it is parsing JSON — so the slash
    is escaped. Nothing here is attacker-controlled today; team names and
    venues come from a committed file. It is one line and it stops this from
    being the place that matters if that ever stops being true.
    """
    s = json.dumps(obj, separators=(",", ":"), sort_keys=True)
    safe = s.replace("</", "<\\/")
    return f'<script type="application/ld+json">{safe}</script>'


# The og:image is inlined in five page templates already. This is the sixth
# place that needs it, and the only one that is not an HTML template, so it
# gets the name rather than a sixth copy of the literal.
OG_IMAGE = "https://big12ology.com/season/og.png"


def game_desc(g, year):
    """The one-sentence summary of a game page.

    Shared because it is in two places now: the meta description, and the
    SportsEvent, which had no description at all. One string means the
    snippet and the structured data cannot drift apart.
    """
    return (f"{g['away']} {joiner(g)} {g['home']}, week {g['week']} "
            f"of the {year} Big 12 season: kickoff, venue, broadcast, "
            f"the line, and what four rating models make of it.")


def game_jsonld(g, year, url):
    """SportsEvent for one game, and the trail that gets you to it.

    Every one of these is a real, dated, located event with two named
    competitors, which is exactly the shape search engines already understand
    — and the site has 120 of them a season carrying nothing but prose. The
    fields are the ones schema.org actually defines for a sporting fixture;
    nothing is invented to fill a slot.
    """
    when = g.get("start")
    if when and g.get("start_tbd"):
        # CFBD returns a placeholder hour for an unannounced window. Claiming
        # 04:00 UTC would be a wrong time rather than a missing one, so only
        # the date is published — which is all anybody has decided.
        when = when[:10]
    elif when:
        when = when.replace(".000Z", "Z")

    ev = {
        "@context": "https://schema.org",
        "@type": "SportsEvent",
        "name": f"{g['away']} {joiner(g)} {g['home']}",
        "description": game_desc(g, year),
        "sport": "American Football",
        "url": url,
        # Not art for this game: it is the same card every page on the site
        # shares. It is accurate as the page's image and Search Console counts
        # it, which is the whole of why it is here.
        "image": OG_IMAGE,
        "competitor": [
            {"@type": "SportsTeam", "name": g["away"]},
            {"@type": "SportsTeam", "name": g["home"]},
        ],
    }
    if when:
        ev["startDate"] = when
    if not g.get("neutral_site"):
        ev["homeTeam"] = {"@type": "SportsTeam", "name": g["home"]}
        ev["awayTeam"] = {"@type": "SportsTeam", "name": g["away"]}
    if g.get("venue"):
        place = {"@type": "Place", "name": g["venue"]}
        # A Place with a name and no address is the thing Google reads as an
        # incomplete location. Every game on the slate resolves its venue_id
        # against the committed catalog, so the locality is always there; the
        # region and country are not, for the handful of venues abroad.
        addr = {"@type": "PostalAddress"}
        for key, field in (("addressLocality", "venue_locality"),
                           ("addressRegion", "venue_region"),
                           ("addressCountry", "venue_country")):
            if g.get(field):
                addr[key] = g[field]
        if len(addr) > 1:
            place["address"] = addr
        ev["location"] = place
    # Both of these were conditional on the game being unplayed, which left
    # every finished game with neither. There is no schema.org status for
    # "already happened": EventScheduled means it is going ahead as planned,
    # which stays true after the fact, and a game played in a stadium was an
    # offline event whether or not the clock has run out.
    ev["eventStatus"] = "https://schema.org/EventScheduled"
    ev["eventAttendanceMode"] = \
        "https://schema.org/OfflineEventAttendanceMode"
    # WHO PUTS THE GAME ON. The conference runs its own games and not the
    # rest of the slate, so it is never a site-wide constant. Outside the
    # conference a game is the host school's: Notre Dame at BYU is BYU's home
    # game, sold, staffed and run by BYU, and Search Console flagged all 45
    # pages like it for the missing field (2026-10-17).
    #
    # A neutral-site game outside the conference is left without one. Those
    # are put on by a third party, a kickoff classic or a stadium promoter,
    # and nothing this site fetches says which. Naming the "home" side the
    # feed happens to list would be inventing a fact to quiet a warning that
    # is only a suggestion.
    if g.get("conference_game"):
        ev["organizer"] = {
            "@type": "SportsOrganization",
            "name": "Big 12 Conference",
            "url": "https://big12sports.com/",
        }
    elif not g.get("neutral_site"):
        ev["organizer"] = {"@type": "SportsTeam", "name": g["home"]}

    crumbs = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Big12ology",
             "item": "https://big12ology.com/"},
            {"@type": "ListItem", "position": 2, "name": f"{year} schedule",
             "item": "https://big12ology.com/schedule/"},
            {"@type": "ListItem", "position": 3,
             "name": f"{g['away']} {joiner(g)} {g['home']}"},
        ],
    }
    return jsonld(ev) + jsonld(crumbs)


def venue_card(g):
    """Where it is played and what it will be like there, at the size of a
    card rather than the size of a row.

    The slate says this in three muted words per line because sixteen of them
    have to fit a week on one screen. A preview page has one game on it and
    room to say the thing properly, so it borrows the market card's shape —
    figure first, what it is underneath — and the two cards read as one
    system instead of one card and one leftover.
    """
    name, city = g.get("venue"), g.get("venue_city")
    if not name and not city:
        return ""

    tag = (" <span class=nctag>neutral site</span>"
           if g.get("neutral_site") else "")
    head = (f"<div class=venname>{icon('pin', 'gi vengi')}"
            f"{esc(name or city)}"
            f"{f' <span class=vencity>{esc(city)}</span>' if name and city else ''}"
            f"{tag}</div>")

    cells, note = [], ""
    if g.get("dome"):
        # A roofed stadium gets the headline to itself. There is no figure to
        # print and inventing one — the forecast for the car park — is the
        # thing this card exists to stop.
        cells.append(("Indoors", "roof over the field", "roof"))
        note = ("A domed or roofed stadium, so no forecast is shown: the "
                "weather outside is not part of this game.")
    elif g.get("weather"):
        w = g["weather"]
        wind, rain = w.get("windMph"), w.get("precipChance")
        # Played or not. The same three numbers mean different things either
        # side of kickoff, and this card was reading them as a forecast for a
        # game that was already final -- which is how the Dublin opener came
        # to sit under a final score describing a two-week average.
        was = bool(w.get("observed"))
        cells.append((f"{round(w['tempF'])}&deg;F", "at kickoff", "temp"))
        if wind is not None:
            # No warning colour on a game that is over. It is there to warn
            # somebody deciding whether to go, and that decision has passed.
            windy = not was and round(wind) >= WIND_WARN
            cells.append((f"<span class=wxwarn>{round(wind)} mph</span>"
                          if windy else f"{round(wind)} mph",
                          "wind", "wind"))
        kind, kglyph = precip_kind(w)
        if was:
            f = fell(w)
            if f:
                amt, what = f
                label = (f"{what} that hour" if what
                         else "no rain that hour")
                if w.get("thunder"):
                    label += ", with thunder"
                cells.append((amt, label, kglyph))
        elif rain is not None:
            wet = bool(w.get("thunder")) or round(rain) >= RAIN_WARN
            cells.append((f"<span class=wxwarn>{round(rain)}%</span>"
                          if wet else f"{round(rain)}%",
                          f"chance of {kind}", kglyph))
        note = ("Recorded at the venue for the hour of kickoff, via "
                "Open-Meteo." if was else
                "Forecast for the hour of kickoff, via Open-Meteo.")
    elif g.get("normal"):
        n = g["normal"]
        cells.append((f"{n['tempF']}&deg;F", "average temperature", "temp"))
        if n.get("windMph") is not None:
            cells.append((f"{n['windMph']} mph", "average wind", "wind"))
        if n.get("rainPct") is not None:
            # Said in full here, because the card has the room the slate's
            # title attribute did not: this is the share of DAYS that saw
            # rain or snow, not a chance of either at kickoff. Miami in
            # September reads 93% and is not wrong. "Or snow" because the
            # count is precipitation_sum, which does not tell them apart.
            cells.append((f"{n['rainPct']}%", "of days see rain or snow",
                          "rain"))
        note = ("Ten seasons at this venue for this two-week window &mdash; "
                "a fact about the place, not a forecast for the day.")

    grid = "".join(f"<div><div class=mkval>{v}</div>"
                   f"<div class=dim>{icon(ic, 'gi vengi')}{k}</div></div>"
                   for v, k, ic in cells)
    body = f"<div class=mkgrid>{grid}</div>" if grid else ""
    tail = f"<p class=note>{note}</p>" if note else ""
    return (f"<div class=card id=venuecard><h2>The venue</h2>"
            f"{head}{body}{tail}</div>")


def build_game_page(g, ctx):
    """One game, everything the build already knows about it."""
    # The same week the schedule index files this game under. It read
    # g["week"] — CFBD's — so a game the index listed under week 0 linked back
    # to "Week 1", which is the sort of disagreement a reader assumes is their
    # own mistake.
    gw = pk_week(g, ctx.get("year"))
    back = ("<div class=gameback><a href='../'>&#8592; "
            + (f"Week {gw}" if gw is not None else "Schedule") + "</a></div>")
    # The head answers "which game, and when can I watch it" — the two things
    # somebody arriving from a link wants in the first line. The stadium and
    # what it will be like there is a different question, asked by somebody
    # who has already decided to care, so it gets its own card rather than a
    # fourth row of the banner. It also gives the short column something to
    # hold: on a page with a market and a model card, the venue card is what
    # stops the left column ending halfway up the right one.
    head = (back + f"<div class=card id=gamehead>"
            f"<div class=gamematch>{matchup(g, 22)}</div>"
            f"<div class=slatemeta>{when_line(g)}{broadcast(g)}</div></div>")

    venue = venue_card(g)

    ln = g.get("line") or {}
    mk = ""
    if ln:
        cells = []
        spread = ln.get("spread")
        if spread is not None:
            fav = ("pick'em" if spread == 0
                   else f"{esc(g['home'] if spread < 0 else g['away'])} "
                        f"{-abs(spread):g}")
            op = ln.get("spread_open")
            cells.append((fav, f"opened {-abs(op):g}{opener_src(ln)}"
                          if op not in (None, spread) else "spread"))
        if ln.get("over_under") is not None:
            op = ln.get("over_under_open")
            cells.append((f"O/U {ln['over_under']:g}",
                          f"opened {op:g}"
                          if op not in (None, ln["over_under"]) else "total"))
        # The implied score: what the spread and the total say each side
        # scores, the two numbers solved together. The total is their sum and
        # the spread their difference (home's number, negative when home is
        # favored), so home is half of total minus spread and away the rest.
        # Both rounded to a tenth; their sum is the total to within rounding.
        # One row read like a final, the two teams at its ends, rather than
        # two loose figures: it is one prediction, and split across the
        # columns it looked like two unrelated numbers.
        if spread is not None and ln.get("over_under") is not None:
            tot = ln["over_under"]
            cells.append((f"<span class=mkteam>{esc(g['home'])}</span> "
                          f"{(tot - spread) / 2:.1f} &ndash; "
                          f"{(tot + spread) / 2:.1f} "
                          f"<span class=mkteam>{esc(g['away'])}</span>",
                          "implied score", "mkwide"))
        # A moneyline the book cannot have posted is dropped rather than
        # printed. Coastal Carolina at West Virginia arrived carrying
        # "-100000" for the +19.5 underdog — a price implying it wins 99.9%
        # of the time, sitting in the same card as the spread saying the
        # opposite. Two impossibilities, both structural rather than a
        # judgement about how big a number is allowed to get:
        #
        #   |price| < 100 does not exist. American odds are a stake-to-win
        #   ratio either side of even money, and ±100 IS even money.
        #
        #   The underdog cannot be priced as the favourite. The spread
        #   already named which side is which, so a negative price on the
        #   other one contradicts the number printed beside it. Both sides
        #   negative is the same fault seen from the other end.
        #
        # No magnitude cap: a genuine forty-point favourite is legitimately
        # in the thousands, and a threshold picked to catch this one row
        # would quietly eat those.
        def ml_ok(price, is_fav):
            if price is None or abs(price) < 100:
                return False
            return (price < 0) if is_fav else (price > 0)

        home_fav = spread is not None and spread < 0
        away_fav = spread is not None and spread > 0
        if spread is None or spread == 0:
            # No favourite named, so there is nothing to contradict; only
            # the even-money floor applies.
            home_fav = away_fav = None
        for team, price, label in (
                (g["home"], ln.get("home_ml"), f"{esc(g['home'])} moneyline"),
                (g["away"], ln.get("away_ml"), esc(g["away"]))):
            fav = home_fav if team == g["home"] else away_fav
            ok = (price is not None and abs(price) >= 100 if fav is None
                  else ml_ok(price, fav))
            if ok:
                cells.append((f"{price:+g}", label))
        grid = "".join(f"<div{' class=' + c[0] if c else ''}>"
                       f"<div class=mkval>{v}</div>"
                       f"<div class=dim>{k}</div></div>" for v, k, *c in cells)
        src = book_src(ln)
        mk = (f"<div class=card><h2>The market</h2>"
              f"<div class='mkgrid mkpair'>{grid}</div>"
              f"{book_table(ln, g, ctx.get('teams') or {})}"
              f"<p class=note>{src[0].upper() + src[1:]}.</p></div>")

    # What the public did with that number. Ships hidden and empty; pickcon.js
    # fills it from /api/consensus once the week has locked, and leaves it
    # hidden otherwise — no slate, no lock, no Worker, no card. Placed after
    # the market because that is the number the public was reacting to.
    #
    # Team colors are emitted here rather than fetched: the build already
    # knows them, and a second request for sixteen hex values would be silly.
    teams_ = ctx.get("teams") or {}
    con = ""
    if g.get("line") and PICKEM_ENABLED:
        # The marks ride along hidden, the same way the slate line carries
        # them, so pickcon.js draws one gauge for both and neither has to
        # know how this site decides a team has a usable logo.
        con = (f"<div class=card id=pickcon hidden "
               f"data-gid='{g['id']}' "
               f"data-away=\"{esc(g['away'])}\" data-home=\"{esc(g['home'])}\" "
               f"data-ac='{team_color(teams_, g['away'], '')}' "
               f"data-hc='{team_color(teams_, g['home'], '')}'>"
               f"<h2>Pickem says</h2>"
               f"<span class=pcmk hidden>{logo_img(g['away'], 18)}</span>"
               f"<span class=pcmk hidden>{logo_img(g['home'], 18)}</span>"
               f"<div class=pcbody></div></div>")

    # Market first, then the venue, then the models. The column flow fills in
    # source order, so this is also the balancing: two short cards on the left
    # against the tall model card on the right.
    return (head + mk + venue + model_card(g, ctx) + con + race_card(g, ctx)
            + series_card(g, ctx)
            + f"<div class=card id=elsewhere><h2>Elsewhere</h2>"
              f"<div class=slatelinks>{espn_link(g)}</div></div>")


def series_records(year, teams, games):
    """Every pairing's record as conference opponents.

    Reads fifteen seasons out of history/, so it is worth computing once a
    season and handing round — which is now what happens: render() puts it in
    ctx and the two readers take it from there.

    IT USED TO MEMOISE ITSELF, on (year, id(games)), and that key was wrong in
    two ways at once. It left out `teams`, which the two callers passed
    differently — one a sorted list, the other the raw dict — so the second
    caller silently received whatever the first had computed, and the code was
    correct only because all_time_records sorts its argument and could not
    tell them apart. And id() is an address, which CPython reuses after a
    collection, so a freed season's games could hand its record to a later
    one. Neither had bitten. Both were waiting on a caller being added or
    reordered, which is a poor thing to leave in a cache nobody needed.
    """
    seasons = fetcher.usable_seasons(range(2011, year))
    return rotation_mod.all_time_records(seasons, teams, current=games)


def build_matrix_page(ctx):
    """Who plays whom, as a grid. This and the remaining-difficulty table
    are both about the shape of the draw rather than about this weekend,
    which is why they sit together and away from the week's slate."""
    return ctx["h2hcard"] + ctx["soscard"]


def build_race_page(ctx):
    """Two columns on wide screens: the full race board on the left, the
    week's leverage and the model scorecard on the right where they're
    seen without scrolling past sixteen teams."""
    return (f"<div class=duo><div class=stack>{ctx['clinchcard']}</div>"
            f"<div class=stack>{ctx['levcard']}{ctx['modelcard']}</div>"
            f"</div>")


def default_season(today=None):
    today = today or datetime.date.today()
    return today.year if today.month >= 6 else today.year - 1


def esc(s):
    return html.escape(str(s))


_MON = ["January", "February", "March", "April", "May", "June", "July",
        "August", "September", "October", "November", "December"]
_DOW = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday",
        "Sunday"]


def pretty_date(iso, style="short"):
    """Dates for prose. The year is omitted, since readers know what season
    they are looking at. style: 'short' (Sat, Sep 12) or 'long' (Saturday,
    August 29).

    A full timestamp is read on the Central calendar, never sliced: `start`
    is UTC, and slicing it filed every evening kickoff under the next day.
    A plain date is taken as given. For a game, prefer game_date(g), which
    also knows what a TBD placeholder means; this is the fallback for
    callers that only hold a timestamp."""
    if not iso:
        return ""
    try:
        if len(iso) > 10 and "T" in iso:
            t = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=datetime.timezone.utc)
            d = t.astimezone(pickem_mod.CENTRAL).date()
        else:
            d = datetime.date.fromisoformat(iso[:10])
    except ValueError:
        return iso[:10]
    if style == "long":
        return f"{_DOW[d.weekday()]}, {_MON[d.month - 1]} {d.day}"
    return f"{_DOW[d.weekday()][:3]}, {_MON[d.month - 1][:3]} {d.day}"


def game_row(g, pages=False):
    """One game on one line, wherever a card lists many.

    Each Big 12 name is a link to its team page and, with `pages`, the row
    ends in a Preview link to the game's page: two destinations, two links,
    the same pair the slate card offers. The row used to BE the game link,
    which left no room for the names to go anywhere; an anchor around
    anchors is not HTML. `pages` is the same gate as slate_card's Preview,
    passed by each caller because game pages exist for the live season only
    and this row also renders on archived briefs and schedules.
    Root-relative, like section_href: the rows appear under /season/
    and /schedule/ both, and the pages live at /schedule/game/ regardless
    of who is asking."""
    hn, an = team_name(g["home"]), team_name(g["away"])
    if g["completed"] and rules.has_score(g):
        hw = g["home_points"] > g["away_points"]
        home = f"<b>{hn} {g['home_points']}</b>" if hw \
            else f"{hn} {g['home_points']}"
        away = f"<b>{an} {g['away_points']}</b>" if not hw \
            else f"{an} {g['away_points']}"
        score = f"{away} <span class=dim>{joiner(g)}</span> {home}"
        cls = "done"
    else:
        when = game_date(g)
        score = (f"{an} <span class=dim>{joiner(g)}</span> "
                 f"{hn} <span class=dim>({when})</span>")
        cls = "upcoming"
    tag = ("" if g["conference_game"]
           else " <span class=nctag>non-conf</span>")
    if g.get("ccg"):
        tag = " <span class=ccgtag>Championship</span>"
    row = f"{score}{tag}"
    if pages:
        row += (f" <a class=gamelink href='/schedule/game/{game_slug(g)}'>"
                f"{icon('note')}{'Recap' if cls == 'done' else 'Preview'}</a>")
    return f"<li class={cls}>{row}</li>"


# Almost every venue in the catalog sits in the United States, and CFBD's row
# carries a region code with no country beside it. The exceptions are few
# enough to name: two region codes that are not US states, and the rows with
# no region at all, where the timezone is the only signal left. Nassau has
# neither, so it gets no country rather than a guessed one, which is also why
# this returns None instead of defaulting to "US".
US_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN "
    "MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA "
    "WA WV WI WY DC".split())
NON_US_REGIONS = {"BC": "CA", "NSW": "AU"}
COUNTRY_BY_TZ = {
    "Europe/London": "GB",
    "Europe/Dublin": "IE",
    "Australia/Sydney": "AU",
}


# Carried on the game record for the structured data and nothing else. The
# Lab serializes the whole record into the page, so anything added here ships
# to every reader's browser: these three say nothing app.js or engine.js can
# use, and venue_city is already there as the display form.
JSONLD_ONLY_FIELDS = ("venue_locality", "venue_region", "venue_country")

# A building that changed its name after the catalog learned it. CFBD's venue
# record and every game that references it still carry the old one, and the
# catalog is only refetched when a venue goes MISSING, so a renaming never
# arrives on its own. Keyed by venue_id and the first season the new name
# applies to, because the archive is right to keep the old one: a 2024 page
# saying Jones AT&T Stadium is what the building was called in 2024.
# The table is data/venue-renames.json, shared with the attendance fetcher so
# the two sites cannot disagree about a building's name. Current entry: 3784,
# Lubbock, where AT&T let its deal lapse in June 2026 and Galaxy signed 15 years.
with open(os.path.join(HERE, "data", "venue-renames.json")) as _f:
    VENUE_RENAMES = {int(k): (v["from"], v["name"])
                     for k, v in json.load(_f).items()}


def venue_country(state, tz):
    """Two-letter country for a venue row, or None when it cannot be known."""
    if state in US_STATES:
        return "US"
    if state in NON_US_REGIONS:
        return NON_US_REGIONS[state]
    return COUNTRY_BY_TZ.get(tz or "")


def place_and_forecast(year, games):
    """Give each game its city, its broadcast, its line and — if it is
    close enough for one — its forecast.

    Both read from committed data or a keyless API, so this costs no CFBD
    quota and a finished season costs nothing at all: every game is played,
    so nothing is in forecast range and no request is made.
    """
    # Before the catalog is consulted, so the name on the game is the one
    # every renderer and the JSON-LD then read. The catalog row keeps its
    # own name; only the city, coordinates and roof are taken from it.
    for g in games:
        renamed = VENUE_RENAMES.get(g.get("venue_id"))
        if renamed and year >= renamed[0]:
            g["venue"] = renamed[1]
    venues = fetcher.load_venues()
    if venues:
        for g in games:
            v = venues.get(str(g.get("venue_id")))
            if not v:
                continue
            g["venue_city"] = ", ".join(
                x for x in (v.get("city"), v.get("state")) if x)
            # The joined "City, ST" above is what the pages print. The parts
            # ride along separately because a PostalAddress wants them apart,
            # and splitting the display string back up is a parser nobody
            # should have to own.
            if v.get("city"):
                g["venue_locality"] = v["city"]
            if v.get("state"):
                g["venue_region"] = v["state"]
            country = venue_country(v.get("state"), v.get("tz"))
            if country:
                g["venue_country"] = country
            if v.get("tz"):
                g["venue_tz"] = v["tz"]
            # Carried onto the game because that is where every renderer
            # looks; weather.py reads it too, and declines to spend a
            # forecast on a building with a roof.
            if v.get("dome"):
                g["dome"] = True
    # Both already on disk: the market is fetched for the what-if models and
    # the broadcast list on the weekly refresh. Reading them here spends
    # nothing and is the whole reason the slate can show them.
    media = fetcher.load_media(year)
    lines = load_lines(year)
    for g in games:
        gid = str(g.get("id"))
        if gid in media:
            g["media"] = media[gid]
        if gid in lines:
            g["line"] = lines[gid]
    try:
        weather_mod.attach(games, venues, season=year)
    except Exception as e:
        # A forecast is the least important thing on the page. It never
        # takes a deploy down with it.
        print(f"weather: skipped ({e})")
    # Then averages, for the games a forecast could not reach. Committed by
    # normals.py, and second on purpose: normal_for declines to answer for a
    # game that already has a forecast, so the order is what enforces "a
    # real forecast always wins".
    normals = weather_mod.load_normals()
    if normals:
        for g in games:
            n = weather_mod.normal_for(g, normals)
            if n:
                g["normal"] = n


def render(year, games):
    place_and_forecast(year, games)
    overrides = rules.load_overrides()
    teams = load_teams()
    systems = load_ratings(year).get("systems", {})
    closing_lines = load_lines(year)
    track, _wk = next_conf_week_ids(games)
    # Every conference game still to play, for the team pages' "what matters
    # next": the conditional reading is free per game, so take all of them.
    left = [g["id"] for g in games if g["conference_game"]
            and not g.get("ccg") and not g["completed"]]
    sims = (simulate_week(games, systems, overrides, track, cond_track=left)
            if systems else {})
    favorites = favorites_for(games, systems)
    # `kind` is load-bearing, not documentation. payload.favorites is the
    # pick source for the UI and now holds three different things — the four
    # ratings, the blend of them, and the market — while race.js's
    # ensembleMargins averaged EVERY key it found. Adding the blend and Vegas
    # therefore averaged six opinions, double-weighting the blend (which is
    # already their mean) and folding in a line that is not a rating at all,
    # silently moving every probability the Lab draws. Consumers filter on
    # this rather than guessing from a name.
    models = [{"name": n, "year": systems[n].get("year"), "kind": "rating"}
              for n in MODEL_ORDER if n in favorites]
    # The blend goes FIRST, which makes it the default: app.js opens on
    # models[0]. A reader arriving from the race card should see the Lab
    # agree with the number that sent them there, and reach for one system
    # only when they want that system's opinion specifically.
    if len(favorites) > 1:
        favorites[BLEND] = blend_favorites(favorites, games)
        models.insert(0, {"name": BLEND, "year": None, "kind": "blend"})
    # AFTER the blend, deliberately. The blend is the four rating systems,
    # because that is what the race board averages (odds.ensemble_margin) and
    # the whole point of it is to agree with the board. Folding the market in
    # would make the Lab's default disagree with every other number on the
    # site while looking like it had been made more accurate.
    mkt = market_favorites(games)
    if mkt:
        favorites["Vegas"] = mkt
        models.append({"name": "Vegas", "year": None, "kind": "market"})
    rows = engine.standings(games, overrides)
    display_rows = pad_standings(rows, games)
    ccg = engine.championship(games, overrides)
    reg = [g for g in games if g["conference_game"] and not g.get("ccg")]
    played = [g for g in games if g["completed"] and rules.has_score(g)]
    remaining = [g for g in games if not g["completed"]]
    reg_played = [g for g in reg if g["completed"] and rules.has_score(g)]
    now = datetime.datetime.now(datetime.timezone.utc)

    # -- matchup card -----------------------------------------------------
    if not rows:
        # CONFERENCE play, not the season. This card appears when there are
        # no standings rows, which means no conference game has been played
        # yet, and that is routinely true while the season is underway: 2026
        # opened on August 29 with a non-conference game in Dublin and the
        # first Big 12 game is weeks after it. The body always said
        # "conference"; only the heading claimed the whole season.
        card = ("<div class=card id=matchcard>"
                "<h2>Conference play has not started</h2>"
                "<p>No conference results yet. The projected championship "
                "matchup will appear after the first Big 12 game.</p></div>")
    else:
        # THREE STATES, NOT TWO. The card used to know "no conference games"
        # and "here are two teams", and the gap between them is most of
        # September: a leader exists and the field behind it has not sorted
        # itself. Asked for a second seed then, the engine answered with the
        # team that had just lost, over fourteen teams that had not lost at
        # all. It now answers with nothing, and nothing has to be drawable.
        badge = ("<span class='badge ok'>resolved</span>" if ccg["resolved"]
                 else "<span class='badge warn'>not settled yet</span>"
                 if ccg.get("reason") == "unplayed"
                 else "<span class='badge warn'>needs SportSource rating "
                      "or coin toss</span>")
        status = "Final championship matchup" if not remaining \
            else "Projected championship matchup (if the season ended today)"
        note = f"<p class=note>{esc(ccg['note'])}</p>" if ccg.get("note") else ""
        final = title_game(games)
        if final:
            won, lost, by = title_result(final)
            status, badge = "Big 12 championship game", (
                "<span class='badge ok'>final</span>")
            note = (f"<p><b>{esc(won)}</b> beat {esc(lost)} {by} to win the "
                    f"Big 12.</p>{note}")
        if not ccg["seed1"]:
            # Two empty slots is not a matchup, it is a sentence. The note
            # already is that sentence, so the panels are dropped rather than
            # drawn twice as question marks.
            card = (f"<div class=card id=matchcard><h2>{status} {badge}</h2>"
                    f"{note}</div>")
        else:
            panels = []
            for seed, t in ((1, ccg["seed1"]), (2, ccg["seed2"])):
                if not t:
                    panels.append(
                        f"<div class='side tbd'><span class=tbdmark>?</span>"
                        f"<div><span class=seed>{seed}</span> "
                        f"<span class=tname>TBD</span></div></div>")
                    continue
                c = team_color(teams, t)
                panels.append(
                    f"<div class=side style='border-bottom-color:{c}'>"
                    f"{logo_img(t, 56)}<div><span class=seed>{seed}</span> "
                    f"<span class=tname>{team_name(t, logo=False)}</span>"
                    f"</div></div>")
            card = (f"<div class=card id=matchcard><h2>{status} {badge}</h2>"
                    f"<div class=matchup>{panels[0]}<span class=vs>vs</span>"
                    f"{panels[1]}</div>{note}</div>")

    # -- standings table --------------------------------------------------
    body = []
    tie_colors = {}
    ranks = display_ranks(display_rows)
    for r in display_rows:
        tg = r["tie_group"]
        if tg and tg not in tie_colors:
            tie_colors[tg] = len(tie_colors) % 4
        cls = f"tie{tie_colors[tg]}" if tg else ""
        mark = f"<sup>{list(tie_colors).index(tg) + 1}</sup>" if tg else ""
        p = rules.pct(r["conf_w"], r["conf_l"])
        c = team_color(teams, r["team"])
        body.append(
            f"<tr class='{cls}' data-rank={r['rank']} "
            f"data-w={r['conf_w']} data-l={r['conf_l']}>"
            f"<td>{ranks[r['team']]}</td>"
            f"<td class=teamcell><span class=cbar style='background:{c}'>"
            f"</span>{team_name(r['team'], 20)}{mark}</td>"
            f"<td>{r['conf_w']}–{r['conf_l']}</td>"
            + ("<td>—</td>" if p is None else
               f"<td style='color:{winpct_color(p)}'>{p:.3f}</td>") +
            f"<td class=dimcell>{r['nonconf_w']}–{r['nonconf_l']}</td>"
            f"<td>{r['overall_w']}–{r['overall_l']}</td></tr>")
    sorter = ("<div class=sorter>Sort: "
              "<button class='on' id=sort-pct>Win % (official)</button>"
              "<button id=sort-raw>Raw wins</button></div>")
    # display_rows always carries all sixteen teams, so the table is never
    # hidden — the preseason view is a legitimate 0-0 board.
    table = ("<div id=tablewrap class='tablescroll scrollbox'>" + sorter +
             "<table><thead><tr><th></th><th>Team</th><th>Conf</th>"
             "<th>Pct</th><th>Non-conf</th><th>Overall</th></tr></thead>"
             "<tbody id=stand>"
             + "".join(body) + "</tbody></table></div>")

    # -- tiebreaker narratives ---------------------------------------------
    stories = []
    n = 0
    for r in rows:
        if r["log"] is not None:
            n += 1
            tie_names = tie_headline(r["tie_group"])
            lines = "".join(
                f"<li class=seeded>{esc(x)}</li>" if "seeded." in x
                else f"<li>{esc(x)}</li>" for x in r["log"])
            stories.append(
                f"<details {'open' if n == 1 else ''}><summary><sup>{n}</sup> "
                f"{tie_names}</summary>"
                f"<ol class=steps>{lines}</ol></details>")
    stories = "".join(stories) or "<p class=dim>No ties in the standings.</p>"

    # -- games -------------------------------------------------------------
    last_done = played[-12:][::-1]
    next_up = remaining[:12]
    results = "".join(game_row(g) for g in last_done) or "<li class=dim>None yet.</li>"
    upcoming = "".join(game_row(g) for g in next_up) or "<li class=dim>None — regular season complete.</li>"

    # -- client payload for the what-if simulator ---------------------------
    team_meta = {}
    for t, k in TEAM_KEY.items():
        team_meta[t] = {
            "logo": f"{BASE}logos/{k}.{'png' if k == 'byu' else 'svg'}",
            "color": team_color(teams, t),
            "abbr": (teams.get(t) or {}).get("abbr") or t,
            # The what-if board names teams the way every built table does.
            "page": team_href(t),
        }
    # Marks for everyone else on the schedule. `teams` is the sixteen and the
    # page counts it — "all sixteen are 0–0", the list of teams not yet
    # placed — so the non-conference marks ride separately. Without them the
    # week list drew a logo beside the Big 12 side of a game and nothing
    # beside its opponent, which is the one thing logo_img() exists to avoid.
    mark_only = {
        t: f"{BASE}logos/{e['key']}.{(e.get('ext') or '.svg').lstrip('.')}"
        for t, e in MARKS.items()
        if t not in team_meta and e.get("usable") is not False
    }
    # The week the rest of the site files a game under. CFBD's week 1 in 2026
    # spans August 29 to September 6 (the Dublin opener plus the following
    # weekend), so the Lab grouped a game from the previous month under a card
    # headed "Week 1" and the season had no week 0 in it at all, while the
    # schedule and the pick'em both had one. engine.js never reads this field
    # (app.js does, for the heading), so only the grouping moves.
    lab_games = [dict({k: v for k, v in g.items()
                       if k not in JSONLD_ONLY_FIELDS},
                      week=lab_week(g, year),
                      # The pick list's date, on the same calendar the
                      # schedule files the game under (pk_day). app.js used
                      # to slice it off the UTC `start`, which put every
                      # evening kickoff on the next day.
                      day=(lambda d: f"{d:%m/%d}" if d else "")(
                          pk_day(g)))
                 for g in games]
    payload = json.dumps({
        "year": year,
        "teams": team_meta,
        "marks": mark_only,
        "games": lab_games,
        "favorites": favorites,
        "models": models,
        "overrides": overrides,
        # A finished season is safe to rewrite: nothing on the page claims to
        # be live, so every game becomes a lever. The season in progress
        # stays locked to what actually happened.
        "unlocked": year != LIVE_YEAR,
    }).replace("</", "<\\/")

    unlocked = year != LIVE_YEAR
    n_remaining = len([g for g in lab_games
                       if not g.get("ccg")
                       and (unlocked or not g["completed"])])
    # Grouped, because the list contains three different KINDS of thing and
    # looked like one: the blend, the four ratings it is made of, and the
    # market, which is not in it. An optgroup is the accessible way to draw
    # that line — a screen reader announces the group, where a horizontal
    # rule would be silent decoration.
    def _opt(m):
        year = f" ({esc(m['year'])})" if m.get("year") else ""
        return f"<option value='{esc(m['name'])}'>{esc(m['name'])}{year}</option>"

    rated = [m for m in models if m.get("kind") == "rating"]
    model_opts = "".join(
        [_opt(m) for m in models if m.get("kind") == "blend"]
        + ([f"<optgroup label='In the blend'>"
            + "".join(_opt(m) for m in rated) + "</optgroup>"] if rated else [])
        + ([f"<optgroup label='Not in the blend'>"
            + "".join(_opt(m) for m in models if m.get("kind") == "market")
            + "</optgroup>"]
           if any(m.get("kind") == "market" for m in models) else []))
    whatif = "" if not n_remaining else WHATIF_CARD.format(
        n=n_remaining, model_opts=model_opts,
        blurb=("rewrite any of the {n} games this season and watch the "
               "tiebreakers answer" if unlocked else
               "pick winners for the {n} remaining games, conference and "
               "non-conference").format(n=n_remaining),
        # Two fills, because they answer two different questions. "All" is the
        # model's whole season and overwrites anything already on the board;
        # "unpicked" fills the gaps around picks the reader has made, which is
        # what somebody who has worked through three weeks by hand and wants
        # the rest as chalk is actually asking for. The labels name whose
        # favorites these are — app.js rewrites them when the model changes.
        modelrow=("" if not models else
                  '<div class=wgroup>'
                  '<label class=dim for=w-model>Model</label>'
                  f'<select id=w-model class=wbtn>{model_opts}</select>'
                  '<button id=w-fav class=wbtn title="Pick every game shown'
                  ' the way this model would, replacing what is there">'
                  f'{icon("star", "bi bi-chalk")}'
                  '<span class=blab>Use favorites for all</span></button>'
                  '<button id=w-favun class=wbtn title="Fill in only the games'
                  ' with no pick yet, and leave your own picks alone">'
                  f'{icon("spark", "bi bi-chalk")}'
                  '<span class=blab>Use favorites for unpicked</span></button>'
                  '</div>'),
        i_chev=icon("chevdown", "bi bi-view"),
        i_filter=icon("filter", "bi bi-view"),
        i_share=icon("share", "bi"),
        # The finished season resets to history rather than to nothing, and
        # the glyph says which of the two this page is doing.
        i_clear=icon("history" if unlocked else "eraser", "bi"),
        clearlabel=("Reset to what happened" if unlocked else "Clear picks"))

    standcard = STAND_CARD.format(
        played=len(reg_played), total=len(reg), table=table, stories=stories)

    site_url = "https://big12ology.com/season/"
    page = TEMPLATE.format(
        year=year,
        base=BASE,
        lab_css=LAB_CSS,
        # Named for the globals so the same placeholder text works here and
        # in build_subpage's f-string, which reads them straight off the
        # module. One spelling, three templates.
        BOOT_THEME=BOOT_THEME, BOOT_CARDS=BOOT_CARDS, BEACON=BEACON,
        v_engine=asset_v("engine.js"),
        v_pct=asset_v("pct.js"),
        v_race=asset_v("race.js"),
        v_scroll=asset_v("scrollcue.js"),
        v_brand=asset_v("brand.css"),
        v_theme=asset_v("theme.js"),
        v_cards=asset_v("cards.js"),
        v_state=asset_v("state.js"),
        v_metrics=asset_v("metrics.js"),
        v_app=asset_v("app.js"),
        canon=(f"{site_url}lab.html" if year == LIVE_YEAR
               else f"{site_url}{year}/lab.html"),
        topbar=topbar("tiebreaker", year, BASE),
        footer=footer(),
        # No matchup card. The Lab is a place you go to change the season,
        # not to be told what it currently is — and the card is the one
        # thing on the page that does not respond to a single pick.
        top=tracker_top(year, "tracker", "", page="lab.html"),
        whatif=whatif,
        standcard=standcard,
        clinchcard=clinch_card(
            games, overrides, systems, rows, sims,
            chip=' <span id=w-chip3 class=wchip hidden>what-if</span>',
            tail=CLINCH_TAIL_LAB),
        payload=payload,
    )
    ctx = {
        "clinchcard": clinch_card(games, overrides, systems, rows, sims),
        "levcard": leverage_card(games, sims, teams) if sims else "",
        "soscard": sos_card(games, systems),
        "modelcard": scorecard_card(games, systems, closing_lines, year),
        # The PADDED board, or a September grid has six rows: the teams
        # with a conference result, which is not what "every meeting" means.
        "h2hcard": h2h_card(games, teams, display_rows),
        "matchcard": card,
        "standingspage": standings_page(games, overrides, display_rows, teams),
        "sims": sims,
        "systems": systems,
        "year": year,
        # Only the live season gets a page per game; the slate asks before
        # linking to one.
        "game_pages": year == LIVE_YEAR,
        "teams": teams,
        # For the game pages. All three are already computed above for other
        # cards; exposing them here is cheaper than recomputing per game —
        # the series in particular reads fifteen seasons off disk.
        "favorites": favorites,
        "leverage": {str(e["game"]["id"]): e for e in leverage_of(sims)},
        # The same games read the other way, for the preview pages.
        "leverage_cond": leverage_cond_of(sims),
        "series": series_records(year, teams, games),
    }
    return page, ctx


# ---------------------------------------------------------------------------
# TEAM PAGES. One per team per season at team/<slug>.html, and an index at
# teams.html, beside the season's other pages.
#
# Every other page here answers a conference-level question and a team is a
# row in the answer. These read the same numbers the other way round, with
# one team as the subject. Nothing is computed that the season build has not
# already computed: the odds are the race's run, the leverage is the
# conditional reading the Lab shows on a fork, the ratings are the Nerds',
# the draw and the rotation are their own pages' rows. The cost is rendering,
# which is why every season gets them and not only the live one. A finished
# season has no ratings and so no odds, and the cards that would show them
# are left out rather than rendered empty.

TEAM_CSS = """<style>
.teamhead{border-top:6px solid var(--tc)}
.teamtitle{display:flex;gap:16px;align-items:center;margin-bottom:12px}
.teamtitle h2{margin:0;font-size:var(--t-title,1.5rem);text-transform:none;letter-spacing:0}
.teamtitle .mark{width:56px;height:56px}
.teamsub{margin:2px 0 0;opacity:.75}
.teamstats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:8px 0}
.teamstat{display:flex;flex-direction:column;gap:2px}
.teamstat b{font-size:1.7rem;font-weight:700;line-height:1.1;color:var(--tc)}
.teamstat span{font-size:var(--t-meta,.8rem);opacity:.75}
.spark{display:block;max-width:100%;height:auto}
.wklabel{display:block;font-size:var(--t-micro,.72rem);text-transform:uppercase;letter-spacing:.04em;opacity:.7;margin:10px 0 4px}
.teamgrid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.teamgrid .card{margin:0}
@media(max-width:820px){
  .teamgrid{grid-template-columns:1fr}
}
/* Seven columns on a phone: the table scrolls in its own box, not the page. */
.teamidx .tablewrap{overflow-x:auto}
.teamidx td.num,.teamidx th.num{text-align:right;font-variant-numeric:tabular-nums}
</style>"""

ATT_SEASONS = os.path.join(HERE, "..", "attendance", "data", "seasons")


def ordinal(n):
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def odds_pct(p, out=False):
    """One decimal under ten percent, none above: "7.5%" and "53%".

    Never "0.0%" for a team still alive: that digit is the simulation's
    sample size, not the team's chances. See fmt_prob for the rule; this is
    the same floor at the team pages' resolution."""
    if out:
        return "0%"
    if p < 0.0005:
        return "&lt;0.1%"
    return f"{p * 100:.1f}%" if p < 0.095 else f"{p * 100:.0f}%"


def forecast_history(year, team):
    """[(through_week, p_ccg, exp_w)] as published each week, from the
    forecast records the build commits. Empty for a season without them."""
    out = []
    d = os.path.join(HERE, "forecasts", str(year))
    if not os.path.isdir(d):
        return out
    for name in sorted(os.listdir(d)):
        if not name.startswith("week-") or not name.endswith(".json"):
            continue
        try:
            f = json.load(open(os.path.join(d, name)))
        except (OSError, ValueError):
            continue
        t = (f.get("teams") or {}).get(team)
        if t and t.get("p_ccg") is not None:
            out.append((f.get("through_week"), t["p_ccg"], t.get("exp_w")))
    return out


def sparkline(points, color, w=220, h=44):
    """A line through the points, scaled to their own range. The range is
    the point: a team at 7% all season should read as flat, not as a
    hairline at the bottom of a chart drawn to 100."""
    if len(points) < 2:
        return ""
    lo, hi = min(points), max(points)
    span = (hi - lo) or 1
    xs = [i * (w - 8) / (len(points) - 1) + 4 for i in range(len(points))]
    ys = [h - 6 - ((p - lo) / span) * (h - 14) for p in points]
    path = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}"
                    for i, (x, y) in enumerate(zip(xs, ys)))
    dots = "".join(f"<circle cx='{x:.1f}' cy='{y:.1f}' r='2.5' fill='{color}'/>"
                   for x, y in zip(xs, ys))
    return (f"<svg class=spark viewBox='0 0 {w} {h}' width={w} height={h} "
            f"aria-hidden=true><path d='{path}' fill=none stroke='{color}' "
            f"stroke-width=2/>{dots}</svg>")


def home_gates(team, years):
    """{year: [attendance record]} for the team's home games, from the
    attendance section's season files. A home game is one with no `role`:
    away and neutral games carry the word, home games do not."""
    out = {}
    for y in years:
        try:
            a = json.load(open(os.path.join(ATT_SEASONS, f"{y}.json")))
        except (OSError, ValueError):
            continue
        out[y] = [g for g in a.get("games", []) if g.get("team") == team
                  and not g.get("role")]
    return out


def team_history(year):
    """{team: [(season, standings row, title game or None)]} for every
    season before this one that the tracker holds. Computed once per
    season build and read sixteen times, because each season's standings
    are a JS round trip and sixteen of those per season is not free."""
    out = {}
    overrides = rules.load_overrides()
    for y in fetcher.usable_seasons(range(2011, year)):
        gy = load_games(y)
        if not gy:
            continue
        ccgs = [g for g in gy if g.get("ccg")]
        for r in engine.standings(gy, overrides):
            ccg = next((g for g in ccgs
                        if r["team"] in (g["home"], g["away"])), None)
            out.setdefault(r["team"], []).append((y, r, ccg))
    return out


def blend_now(g, systems):
    """The five systems' average margin for a game, home-signed, in points,
    on today's ratings. favorites_for's arithmetic for a game already
    played, which favorites_for skips on purpose: this is the re-judged
    line the scorecard's note owns up to."""
    ms = [d for d in (system_margin(s, g, strict=True)
                      for s in systems.values()) if d is not None]
    return sum(ms) / len(ms) if ms else None


def team_page_body(team, year, games, ctx, rows, clinch, extras):
    """The page. `extras` carries what write_team_pages computed once for
    all sixteen: draw rows, rotation rows, history, blend and market
    favorites."""
    systems = ctx["systems"]
    teams = ctx["teams"]
    sims = ctx.get("sims") or {}
    live = year == LIVE_YEAR
    color = team_color(teams, team)
    ab = team_abbr(teams, team)
    me = next((r for r in rows if r["team"] == team), None)
    if me is None:
        return ""
    mine = [g for g in games if team in (g["home"], g["away"])
            and not g.get("ccg")]
    race = sims.get(team) or {}
    state = (clinch.get(team) or {})

    # --- header -----------------------------------------------------------
    # The board's own rank text: "T4" is ten teams at 0-0 in September, and
    # calling each of them "4th" would be the board disagreeing with itself.
    rk = extras["ranks"].get(team, str(me["rank"]))
    place = (f"tied for {ordinal(int(rk[1:]))}" if rk.startswith("T")
             else ordinal(int(rk)))
    sub = (f"{me['overall_w']}-{me['overall_l']} overall · "
           f"{me['conf_w']}-{me['conf_l']} Big 12 · "
           f"{place} in the standings")
    # The title game, once it has been played. The season's own result
    # belongs at the top; the history card is for the seasons before it.
    ccg = next((g for g in games if g.get("ccg")
                and team in (g["home"], g["away"])), None)
    if ccg and ccg.get("completed") and rules.has_score(ccg):
        w = (ccg["home_points"] > ccg["away_points"]) == (ccg["home"] == team)
        other = ccg["away"] if ccg["home"] == team else ccg["home"]
        sub += (f" · <b>{'won' if w else 'lost'} the title game "
                f"{ccg['home_points']}-{ccg['away_points']} vs {esc(other)}</b>")
    stats = ""
    note = ""
    # Odds are a live-season quantity. A finished season's page says how it
    # finished, which the record and the title game already do; "0.0% title
    # game" under a team that lost in December is a simulation of nothing.
    if race and live:
        hist = forecast_history(year, team)
        status = {"alive": "Alive", "clinched": "Clinched",
                  "eliminated": "Eliminated"}.get(state.get("status"), "Alive")
        wit = state.get("witness") or {}
        # The sub-label is the headline of the card below it, so it is the
        # link to it: a path when there is one, the proof when there is not.
        has_path = bool(wit.get("found")) or (
            state.get("status") == "eliminated" and bool(state.get("r")))
        under = ("clinched a berth" if state.get("status") == "clinched"
                 else "out of the race" if state.get("status") == "eliminated"
                 else "needs no upsets" if wit.get("found") and not wit["upsets"]
                 else f"needs {wit['upsets']} upset{'s' if wit['upsets'] != 1 else ''}"
                 if wit.get("found")
                 else "controls its own fate" if state.get("destiny")
                 else "needs help")
        spark = ""
        if len(hist) >= 2:
            spark = (f"<div class=teamstat>{sparkline([h[1] for h in hist], color)}"
                     f"<span>odds by week · "
                     f"{' → '.join(odds_pct(h[1]) for h in hist)}</span></div>")
        out = state.get("status") == "eliminated"
        stats = (f"<div class=teamstats>"
                 f"<div class=teamstat><b>{'Out' if out else odds_pct(race['p_ccg'])}</b>"
                 f"<span>title game</span></div>"
                 f"<div class=teamstat><b>{race['exp_w']:.1f}</b>"
                 f"<span>expected conf. wins</span></div>"
                 f"<div class=teamstat><b>{status}</b><span>"
                 f"{f'<a href=#path>{under}</a>' if has_path else under}"
                 f"</span></div>"
                 f"{spark}</div>")
        n = sims.get("_n") or engine.constants()["N_SIMS"]
        note = (f"<p class=note>Title-game odds from {n:,} season simulations "
                f"on the blend of {len(systems)} rating systems, the same run "
                f"behind <a href={BASE}race.html>The Race</a>. The sparkline is "
                f"the number as it was published each week.</p>")
    head = (f"<div class='card teamhead' style='--tc:{color}'>"
            f"<div class=teamtitle>{logo_img(team, 56)}<div>"
            f"<h2>{esc(team)} <span class=dim>"
            f"{esc((teams.get(team) or {}).get('mascot', ''))}</span></h2>"
            f"<p class=teamsub>{sub}</p></div></div>{stats}{note}</div>")

    # --- the schedule -----------------------------------------------------
    blend, market = extras["blend"], extras["market"]
    cards = []
    for g in sorted(mine, key=lambda g: (g["week"], g["start"] or "")):
        gid = str(g["id"])
        line = ""
        if g["completed"] and rules.has_score(g) and systems:
            # The live season reads what the build said BEFORE the game, from
            # the forecast record; a game with no record says nothing rather
            # than re-judging it. An archived season has no records and the
            # whole season's ratings, and says which it is using.
            sp = None
            if live:
                rec = forecast_for(year, g)
                d = rec["margin"] if rec else None
                sp = rec.get("spread") if rec else None
            else:
                d = blend_now(g, systems)
            if d is not None:
                sign = 1 if g["home"] == team else -1
                mine_m = d * sign
                act = (g["home_points"] - g["away_points"]) * sign
                bits = [f"model {esc(ab)} {mine_m:+.1f}"]
                if sp is not None:
                    # A home spread of -3 is the home side by three.
                    bits.append(f"Vegas {esc(ab)} {-sp * sign:+.1f}")
                bits += [f"actual {act:+d}",
                         f"{'covered' if act > mine_m else 'fell short'} by "
                         f"{abs(act - mine_m):.1f}"]
                line = (f"<div class='slatemodel dim'>{icon('note')}<span>"
                        f"{' · '.join(bits)}</span></div>")
        elif not g["completed"]:
            bits = []
            for label, src in (("Nerds", blend), ("Vegas", market)):
                f = src.get(gid)
                if f:
                    bits.append(f"{label}: {esc(team_abbr(teams, f['team']))} "
                                f"by {f['margin']:.1f}")
            if bits:
                line = (f"<div class='slatemodel dim'>{icon('note')}<span>"
                        f"{' · '.join(bits)}</span></div>")
        card = slate_card(g, pages=ctx.get("game_pages", False), extra=line)
        # The card's preview link is written for /schedule/, where the
        # game pages are. From here that is a hop to the other section.
        card = card.replace("href='game/", f"href='{BASE}../schedule/game/")
        cards.append(f"<div><span class=wklabel>Week {g['week']}</span>{card}</div>")
    caveat = ("" if not systems else
              " Played games carry the model's line and the market's as they "
              "stood before kickoff, from the week's forecast record, against "
              "the result. Unplayed games carry the blend and the market as "
              "of this build."
              if live else
              " Each game carries the blend's line on the season's final "
              "ratings against the result: what the systems made of the "
              "matchup with the whole season known, not what they said "
              "before kickoff.")
    sched = (f"<div class=card id=schedule><h2>The schedule</h2>"
             f"<div class=slategrid>{''.join(cards)}</div>"
             f"<p class=note>Every game, conference and not.{caveat}</p></div>")

    # --- what matters next --------------------------------------------------
    nxt = ""
    lev = ctx.get("leverage_cond") or {}
    if race and lev:
        own, others = [], []
        for e in lev.values():
            g = e.get("game") or {}
            if not g or g.get("completed"):
                continue
            if team in (g["home"], g["away"]):
                p = (e.get("pair") or {}).get(team)
                if not p:
                    continue
                ph, pa = p
                w, l = (ph, pa) if g["home"] == team else (pa, ph)
                own.append((w - l, g, w, l))
            else:
                m = next((m for m in e.get("movers", []) if m[0] == team), None)
                if m:
                    others.append((abs(m[2] - m[3]), g, m[2], m[3]))
        own.sort(key=lambda r: -r[0])
        others.sort(key=lambda r: -r[0])

        def trow(g, a, b):
            return (f"<tr><td>Wk {g['week']}</td>"
                    f"<td class=teamcell>{matchup(g, 16)}</td>"
                    f"<td class=num>{odds_pct(a)}</td><td class=num>{odds_pct(b)}</td>"
                    f"<td class=num><b>{(a - b) * 100:+.0f}</b></td></tr>")
        own_t = (f"<h3>{esc(ab)}'s own games</h3><table><thead><tr><th></th>"
                 f"<th>Game</th><th class=num>if {esc(ab)} wins</th>"
                 f"<th class=num>if {esc(ab)} loses</th><th class=num>swing</th>"
                 f"</tr></thead><tbody>{''.join(trow(g, w, l) for _, g, w, l in own)}"
                 f"</tbody></table>" if own else "")
        oth_t = (f"<h3>Everyone else's</h3><table><thead><tr><th></th>"
                 f"<th>Game</th><th class=num>home wins</th>"
                 f"<th class=num>away wins</th><th class=num>swing</th>"
                 f"</tr></thead><tbody>"
                 f"{''.join(trow(g, a, b) for _, g, a, b in others[:6])}"
                 f"</tbody></table>" if others else "")
        if own_t or oth_t:
            nxt = (f"<div class=card id=next><h2>What matters next</h2>{own_t}{oth_t}"
                   f"<p class=note>{esc(team)}'s title-game odds under each "
                   f"result, in points of probability, read off the seasons in "
                   f"the baseline run where it went that way: what the board "
                   f"would say on Sunday. A game's own preview shows the other "
                   f"reading, the result asserted and the season run around it."
                   f"</p></div>")

    # --- the nerds ------------------------------------------------------------
    nerds = ""
    if systems:
        # Same grading as the scorecard: the record before kickoff for the
        # live season, the season's ratings for an archived one.
        recs = forecast_records(year, mine) if live else {}
        tally = (scorecard_mod.tally_records(mine, recs) if recs
                 else scorecard_mod.tally(mine, systems, extras["lines"]))
        big12 = sorted(teams)
        trs = []
        for name in MODEL_ORDER:
            s = systems.get(name)
            if not s or team not in s["ratings"]:
                continue
            per = s.get("per_pt", 1.0) or 1.0
            # Centered on the FBS mean, so Elo's 1500 and SP+'s 0 both read
            # as "points better than an average team". FBS specifically:
            # SRS rates 265 teams, and a mean over the FCS as well put every
            # Big 12 side twenty points clear of "average".
            fbs = [v for t, v in s["ratings"].items() if t in extras["fbs"]]
            mid = sum(fbs) / len(fbs) if fbs else 0.0
            conf = sorted((s["ratings"].get(t, -1e9) for t in big12), reverse=True)
            rk = conf.index(s["ratings"][team]) + 1
            rec = tally.get(name, {})
            trs.append(f"<tr><td>{esc(model_label(name, systems))}"
                       f"{' <span class=dim>regressed</span>' if s.get('regressed') else ''}"
                       f"</td><td class=num>{(s['ratings'][team] - mid) / per:+.1f}</td>"
                       f"<td class=num>{rk} of {len(big12)}</td>"
                       f"<td class=num>{rec.get('w', 0)}-{rec.get('l', 0)}</td></tr>")
        vg = tally.get("Vegas")
        if vg:
            trs.append(f"<tr><td>Vegas</td><td class=num>—</td><td class=num>—</td>"
                       f"<td class=num>{vg['w']}-{vg['l']}</td></tr>")
        nerds = (f"<div class=card id=nerds><h2>The Nerds on {esc(ab)}</h2>"
                 f"<table><thead><tr><th>System</th><th class=num>rating (pts)</th>"
                 f"<th class=num>in the Big 12</th><th class=num>picking "
                 f"{esc(ab)} games</th></tr></thead><tbody>{''.join(trs)}</tbody>"
                 f"</table><p class=note>Points better than an average FBS "
                 f"team, each system on its own scale. The record is each "
                 f"system's favorite in {esc(team)}'s games this season, "
                 f"{'as it stood before kickoff' if live else 'on the season'}"
                 f"{'' if live else chr(39) + 's final ratings'}. "
                 f"See <a href={BASE}model.html>The Model</a>.</p></div>")

    # --- the draw and the rotation ------------------------------------------
    draw = next((r for r in extras["draw"] if r["team"] == team), None)
    drank = next((i + 1 for i, r in enumerate(extras["draw"])
                  if r["team"] == team), None)
    rot = next((r for r in extras["rotation"] if r["team"] == team), None)
    dr = ""
    if draw:
        dr = (f"<p>Expected conference wins on this slate: <b>{draw['own']:.1f}</b>, "
              f"<b>{draw['vs_average']:+.2f}</b> against the same team on the "
              f"average draw, the {ordinal(drank)} hardest of {len(extras['draw'])}. "
              f"Hardest slate for {esc(ab)} would be "
              f"{esc(draw['hardest'][1])}'s ({draw['hardest'][0]:.1f}), easiest "
              f"{esc(draw['easiest'][1])}'s ({draw['easiest'][0]:.1f}).</p>")
    miss = ""
    if rot and rot.get("missing"):
        def last_met(m):
            return ("never met in conference play" if m["last"] is None
                    else f"last met {m['last']}")
        items = "".join(
            f"<li>{team_name(m['opponent'])} "
            f"<span class=dim>{last_met(m)}</span></li>"
            for m in rot["missing"])
        miss = f"<p>Misses this season:</p><ul class=firstlist>{items}</ul>"
    drawcard = ""
    if dr or miss:
        sched_base = f"{BASE}../schedule/" if live else f"{BASE}../schedule/{year}/"
        drawcard = (f"<div class=card id=draw><h2>The draw and the rotation</h2>"
                    f"{dr}{miss}<p class=note>From "
                    f"<a href={sched_base}draw.html>The Draw</a> and "
                    f"<a href={sched_base}rotation.html>The Rotation</a>.</p></div>")

    # --- home gates -----------------------------------------------------------
    gates = home_gates(team, range(year - 2, year + 1))
    this = "".join(
        f"<li>Wk {g['week']} vs {esc(g['opponent'])}: <b>{g['attendance']:,}</b>"
        + (f" <span class=dim>({g['weather']['tempF']}°F)</span>"
           if g.get("weather") and g["weather"].get("tempF") is not None else "")
        + "</li>"
        for g in gates.get(year, []) if g.get("attendance"))
    trs = []
    for y in sorted(gates):
        got = [g["attendance"] for g in gates[y] if g.get("attendance")]
        if got:
            trs.append(f"<tr><td>{y}</td><td class=num>{len(got)}</td>"
                       f"<td class=num>{sum(got) / len(got):,.0f}</td>"
                       f"<td class=num>{max(got):,}</td></tr>")
    gatecard = ""
    if this or trs:
        gatecard = (f"<div class=card id=gates><h2>Home gates</h2>"
                    f"<ul class=firstlist>{this or '<li class=dim>No home gate reported yet.</li>'}</ul>"
                    + (f"<table><thead><tr><th>Season</th><th class=num>home games</th>"
                       f"<th class=num>average</th><th class=num>best</th></tr></thead>"
                       f"<tbody>{''.join(trs)}</tbody></table>" if trs else "")
                    + f"<p class=note>From <a href={BASE}../attendance/>Attendance</a>."
                    f"</p></div>")

    # --- in the big 12 --------------------------------------------------------
    hist_rows = ""
    for y, r, ccg in extras["history"].get(team, []):
        what = ""
        if ccg and ccg.get("completed") and rules.has_score(ccg):
            w = (ccg["home_points"] > ccg["away_points"]) == (ccg["home"] == team)
            other = ccg["away"] if ccg["home"] == team else ccg["home"]
            what = (f"{'won' if w else 'lost'} the title game "
                    f"{ccg['home_points']}-{ccg['away_points']} vs {esc(other)}")
        # Only seasons kept online get a link; the rest are a fact in a
        # table, not a page.
        cell = (f"<a href='{BASE}{y}/team/{team_slug(team)}'>{y}</a>"
                if y in ARCHIVE_YEARS else str(y))
        hist_rows += (f"<tr><td>{cell}</td>"
                      f"<td class=num>{r['conf_w']}-{r['conf_l']}</td>"
                      f"<td class=num>{r['overall_w']}-{r['overall_l']}</td>"
                      f"<td class=num>{r['rank']}</td><td class=dim>{what}</td></tr>")
    histcard = ""
    if hist_rows:
        histcard = (f"<div class=card id=history><h2>In the Big 12</h2>"
                    f"<table><thead><tr><th>Season</th><th class=num>conf.</th>"
                    f"<th class=num>overall</th><th class=num>finish</th><th></th>"
                    f"</tr></thead><tbody>{hist_rows}</tbody></table>"
                    f"<p class=note>Regular season, as the tracker keeps it, "
                    f"with ties left standing. Seasons this team was not in the "
                    f"conference are not listed.</p></div>")

    side = "".join(c for c in (nerds, drawcard, gatecard, histcard) if c)
    # --- what it would take -------------------------------------------------
    # The witness: one completion of the remaining conference schedule that
    # puts the team in the top two, with the fewest results against the
    # model's favorite. It answers the question the status cell cannot:
    # "Alive" at 0-3 is a win-count technicality, "needs 9 upsets" is what
    # it would take. Its own games first; everyone else's are listed only
    # where the favorite has to lose, since a game not listed goes to the
    # favorite.
    path = ""
    if race and live:
        wit = state.get("witness") or {}
        byid = {g["id"]: g for g in games}
        if wit.get("found"):
            own = [x for x in wit["results"] if x["own"]]
            own_up = sum(1 for x in own if x["upset"])
            k = wit["upsets"]
            w, l = wit["record"]
            # Everyone else's: every upset, and every loss by a team that
            # could still have reached this one's final win total. Upsets
            # alone hid the results the path stands on: a contender that has
            # to lose as the model's underdog (Texas Tech at 44% and 49%,
            # holding Arizona State's path together in November 2026) went
            # to "the favorite" and so was never listed, and the reader saw
            # no way for it to reach the cut. Finishing level is not the
            # test either: on Arizona's 7-2 path the same two Tech losses
            # leave Tech at 6-3, below, and a 5-1 team the reader can see
            # passing Arizona still needs its losses shown.
            ceil = {r["team"]: r["conf_w"] for r in rows}
            for x in wit["results"]:
                for side in (x["home"], x["away"]):
                    ceil[side] = ceil.get(side, 0) + 1
            oth = sorted(
                (x for x in wit["results"] if not x["own"] and (
                    x["upset"] or ceil.get(
                        x["away"] if x["winner"] == x["home"] else x["home"],
                        0) >= w)),
                key=lambda x: (x["week"], str(x["id"])))

            def prow(x):
                g = byid.get(x["id"]) or {"home": x["home"], "away": x["away"],
                                          "completed": False}
                tag = (f"<span class=dim>upset · {whole_pct(x['p'])}</span>"
                       if x["upset"] else
                       f"<span class=dim>favored · {whole_pct(x['p'])}</span>"
                       if not x["own"] else "")
                return (f"<tr><td>Wk {x['week']}</td>"
                        f"<td class=teamcell>{matchup(g, 16)}</td>"
                        f"<td>{team_name(x['winner'])}</td><td>{tag}</td></tr>")

            if k == 0:
                lead = (f"The favorites' results alone put {esc(team)} in the "
                        f"top two. {esc(ab)} finishes {w}-{l}.")
            else:
                lead = (f"The fewest results against the model's favorite that "
                        f"put {esc(team)} in the top two: <b>{k} upset"
                        f"{'s' if k != 1 else ''}</b>"
                        + ("" if not own_up
                           else f", {esc(ab)}'s own" if k == 1
                           else f", all {esc(ab)}'s own" if own_up == k
                           else f", {own_up} of them {esc(ab)}'s own")
                        + f". {esc(ab)} finishes {w}-{l}"
                        + ("" if wit.get("sure") else
                           ", and the cut comes down to a tiebreaker step the "
                           "procedure cannot settle")
                        + ".")
            own_t = (f"<h3>{esc(ab)}'s games</h3><table><thead><tr><th></th>"
                     f"<th>Game</th><th>needs</th><th></th></tr></thead><tbody>"
                     f"{''.join(prow(x) for x in own)}</tbody></table>"
                     if own else "")
            oth_t = (f"<h3>Everyone else's</h3><table><thead><tr><th></th>"
                     f"<th>Game</th><th>needs</th><th></th></tr></thead><tbody>"
                     f"{''.join(prow(x) for x in oth)}</tbody></table>"
                     if oth else "")
            path = (f"<div class=card id=path><h2>What it would take</h2>"
                    f"<p>{lead}</p>{own_t}{oth_t}"
                    f"<p class=note>One path of many: a search over every "
                    f"completion of the {wit['remaining']} remaining conference "
                    f"games, under the full tiebreaker procedure, for the fewest "
                    f"results against the blend's favorite and, among those, the "
                    f"likeliest. Upsets are against the model's favorite, not the "
                    f"betting line, and a game the model has no number for "
                    f"counts as one either way. Other teams' games are listed "
                    f"where the favorite loses or where a team that could "
                    f"still reach {w} wins loses; every game not "
                    f"listed goes to the favorite.</p></div>")
        elif state.get("status") == "eliminated" and state.get("r"):
            path = (f"<div class=card id=path><h2>What it would take</h2>"
                    f"<p>Nothing does. No completion of the {state['r']} "
                    f"conference games {esc(ab)} has left"
                    + (" puts it in the top two under the tiebreaker procedure."
                       if state.get("method") == "search" else
                       " can get it past the teams already above its ceiling.")
                    + "</p></div>")
    return (head + sched + path + nxt
            + (f"<div class=teamgrid>{side}</div>" if side else ""))


def teams_index_body(year, rows, sims, clinch):
    """Sixteen rows, one link each, in standings order."""
    live_cols = bool(sims)
    trs = []
    for r in rows:
        t = r["team"]
        s = sims.get(t) or {}
        st = (clinch.get(t) or {}).get("status", "")
        word = {"clinched": "Clinched", "eliminated": "Eliminated"}.get(st, "")
        odds = (f"<td class=num>{'—' if st == 'eliminated' else odds_pct(s['p_ccg'])}</td>"
                f"<td class=num>{s['exp_w']:.1f}</td><td>{word}</td>"
                if live_cols and s else
                ("<td class=num>—</td><td class=num>—</td><td></td>" if live_cols else ""))
        trs.append(f"<tr><td>{r['rank']}</td><td class=teamcell>"
                   f"{team_name(t)}</td>"
                   f"<td class=num>{r['conf_w']}-{r['conf_l']}</td>"
                   f"<td class=num>{r['overall_w']}-{r['overall_l']}</td>{odds}</tr>")
    head = ("<th class=num>title game</th><th class=num>exp. wins</th><th></th>"
            if live_cols else "")
    return (f"<div class='card teamidx'><h2>The teams</h2>"
            f"<div class=tablewrap><table><thead><tr><th></th><th>Team</th>"
            f"<th class=num>conf.</th>"
            f"<th class=num>overall</th>{head}</tr></thead><tbody>{''.join(trs)}"
            f"</tbody></table></div><p class=note>One page per team: the record, the "
            f"odds, every game with the model's line, what matters next, the "
            f"draw, the gates and the history. Standings order, ties sorted for "
            f"readability as on <a href=standings.html>The Standings</a>.</p></div>")


def write_team_pages(year, games, ctx, rows, clinch, outdir, base, canon):
    """team/<slug>.html for every team in the season's standings."""
    tdir = os.path.join(outdir, "team")
    os.makedirs(tdir, exist_ok=True)
    systems, teams = ctx["systems"], ctx["teams"]
    names = [r["team"] for r in rows]
    extras = {
        "draw": swap_mod.matrix(games, systems, names)[1] if systems else [],
        "rotation": rotation_mod.report(
            games, teams, fetcher.usable_seasons(range(2011, year)))[0],
        "history": team_history(year),
        # The rating systems only. render() has already added the blend and
        # the market to ctx["favorites"]; averaging those back in would
        # double-weight the blend and fold in a line that is not a rating,
        # the exact mistake the `kind` field exists to prevent.
        "blend": blend_favorites(
            {k: v for k, v in (ctx.get("favorites") or {}).items()
             if k in systems}, games),
        "market": market_favorites(games),
        "lines": load_lines(year),
        "ranks": display_ranks(rows),
        # Who counts as FBS this season, from the games themselves.
        "fbs": {g[side] for g in games for side in ("home", "away")
                if g.get(f"{side}_class") == "fbs"},
    }
    # One directory deeper than the season's pages, so the asset base
    # climbs once more, the same way the game pages do under /schedule/.
    BASE_was, globals()["BASE"] = BASE, "../" + base
    try:
        head = TEAM_CSS + LOCAL_TIME_JS + (
            f'<script defer src="/season/{asset_v("gauge.js")}"></script>'
            f'<script defer src="/season/{asset_v("pickcon.js")}"></script>'
            if PICKEM_ENABLED and year == LIVE_YEAR else "")
        n = 0
        for team in names:
            body = team_page_body(team, year, games, ctx, rows, clinch, extras)
            if not body:
                continue
            slug = team_slug(team)
            with open(os.path.join(tdir, slug), "w") as f:
                f.write(build_subpage(
                    team, "teams", body, year, "",
                    canon=f"{canon}team/{slug}",
                    desc=(f"{team} in the {year} Big 12 season: record, "
                          f"title-game odds, every game with the model's line, "
                          f"what matters next, the draw, the gates and the "
                          f"history."),
                    head=head, section="tiebreaker",
                    page=f"team/{slug}", up="../"))
            n += 1
    finally:
        globals()["BASE"] = BASE_was
    print(f"built {n} team pages -> {tdir}")


STAND_CARD = """<div class="card standcard">
  <h2>Conference standings · {played} of {total} games played
  <span id=w-chip class=wchip hidden>what-if</span></h2>
  <progress max={total} value={played}></progress>
  {table}
  <div style="margin-top:14px" id=stories>{stories}</div>
  <p class=note>The conference breaks ties only to name the two
  championship-game participants; positions below that stay tied in its
  official standings. This table sorts every tie for readability — see
  <a href=standings.html>The Standings</a> for both boards side by side.</p>
</div>"""


# Three groups, in the order the work happens: lay the model's chalk down,
# change what you are looking at, then do something with the board you built.
# The label of a button that toggles lives in its own span, because app.js has
# to rewrite the word without throwing away the glyph beside it.
WHATIF_CARD = """<div class=card id=whatif>
  <h2>What if&hellip; <span class=dim style="text-transform:none">{blurb}</span></h2>
  <div class=wcontrols>
    {modelrow}
    <div class=wgroup>
      <button id=w-weeks class=wbtn>{i_chev}<span class=blab>Expand all weeks</span></button>
      <button id=w-conf class=wbtn aria-pressed=false title="Show only the games that decide the conference race">{i_filter}<span class=blab>Conference only</span></button>
    </div>
    <div class=wgroup>
      <button id=w-link class=wbtn title="Copy a link to this scenario">{i_share}<span class=blab>Share link</span></button>
      <button id=w-clear class=wbtn>{i_clear}<span class=blab>{clearlabel}</span></button>
    </div>
    <span id=w-count class=dim></span>
  </div>
  <div id=wgames></div>
  <p class=note id=w-note></p>
</div>"""




LAB_CSS = inline("lab.css")
HOW_CSS = inline("how.css")
# Both must run before first paint — one sets the theme attribute, the other
# pre-collapses cards — so they are inline script tags rather than files the
# browser would have to go and fetch.
BOOT_THEME = inline("boot-theme.js")
BOOT_CARDS = inline("boot-cards.js")
BEACON = inline("beacon.html")


TEMPLATE = """<!doctype html>
<html lang=en>
<head>
<meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>The Lab · what-if simulator — Big 12 Tiebreaker Tracker</title>
<meta name=description content="The official Big 12 tiebreaking procedures applied to live results after every game — projected championship matchup, tie narratives, and a what-if simulator.">
<link rel=canonical href="{canon}">
<link rel=icon type=image/svg+xml href="{base}favicon.svg">
<link rel=icon type=image/png sizes=32x32 href="{base}favicon-32.png">
<link rel=apple-touch-icon href="{base}favicon-180.png">
<meta property=og:type content=website>
<meta property=og:site_name content=Big12ology>
<meta property=og:title content="The Lab · Big 12 what-if simulator — {year}">
<meta property=og:description content="The official Big 12 tiebreaking procedures applied to live results after every game — plus a what-if simulator you can run on this season or replay against a finished one.">
<meta property=og:url content="{canon}">
<meta property=og:image content="https://big12ology.com/season/og.png">
<meta property=og:image:width content=1200>
<meta property=og:image:height content=630>
<meta name=twitter:card content=summary_large_image>
{BOOT_THEME}
{BOOT_CARDS}
<link rel=stylesheet href="{base}{v_brand}">
<script defer src="{base}{v_theme}"></script>
<script src="{base}{v_state}"></script>
<script src="{base}{v_metrics}"></script>
<script defer src="{base}{v_cards}"></script>
<link rel=alternate type=application/rss+xml title="Big 12 Tiebreaker Tracker" href={base}feed.xml>
<style>
{lab_css}
</style>
</head>
<body>
<a class=skip-link href="#main">Skip to content</a>
{topbar}
{top}

<div class=duo>
<div class=stack>

{whatif}

</div>
<div class=stack>

{clinchcard}

{standcard}

<div class=card id=teamwhy>
  <h2>Why is my team where they are?
  <span id=w-chip2 class=wchip hidden>what-if</span></h2>
  <div class=wcontrols>
    <label class=dim for=team-sel>Team</label>
    <select id=team-sel class=wbtn><option value="">Choose a team&hellip;</option></select>
  </div>
  <div id=team-out class=whyout></div>
  <p class=note>Follows your what-if picks when they're active. Full
  walkthrough of the procedure:
  <a href=how.html>The Rules</a>.</p>
</div>
</div>
</div>
</main>
<script id=payload type=application/json>{payload}</script>
<script src={base}{v_engine}></script>
<script defer src={base}{v_scroll}></script>
<script src={base}{v_pct}></script>
<script src={base}{v_race}></script>
<script src={base}{v_app}></script>
{footer}
{BEACON}
</body>
</html>
"""


EXPLAINER = """<!doctype html>
<html lang=en>
<head>
<meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>How the Big 12 tiebreakers work — Big12ology</title>
<meta name=description content="A plain-English walkthrough of the official Big 12 football tiebreaking procedures, with the 2024 four-way tie worked step by step.">
<link rel=canonical href="https://big12ology.com/season/how.html">
<link rel=icon type=image/svg+xml href="{base}favicon.svg">
<link rel=icon type=image/png sizes=32x32 href="{base}favicon-32.png">
<link rel=apple-touch-icon href="{base}favicon-180.png">
{BOOT_THEME}
{BOOT_CARDS}
<link rel=stylesheet href="{base}{v_brand}">
<script defer src="{base}{v_theme}"></script>
<script src="{base}{v_state}"></script>
<script src="{base}{v_metrics}"></script>
<script defer src="{base}{v_cards}"></script>
<meta property=og:type content=article>
<meta property=og:site_name content=Big12ology>
<meta property=og:title content="How the Big 12 tiebreakers actually work">
<meta property=og:description content="The official procedure in plain English, plus the 2024 four-way tie worked step by step by the tracker's rules engine.">
<meta property=og:url content="https://big12ology.com/season/how.html">
<meta property=og:image content="https://big12ology.com/season/og.png">
<meta name=twitter:card content=summary_large_image>
<style>
{how_css}
</style>
</head>
<body>
<a class=skip-link href="#main">Skip to content</a>
{topbar}
{top}

<p class=lead>Sixteen teams, nine conference games each, no round robin —
which means two teams can finish with identical records having played
completely different schedules. The Big 12 sends its two best conference
winning percentages to the championship game, and when teams tie, a strict
seven-step procedure decides who goes. This site runs that procedure,
verbatim, after every game.</p>

<h2>The two golden rules</h2>
<p>Before any step-counting, two structural rules do a lot of work:</p>
<ul>
  <li><b>Win percentage, not raw wins.</b> The goal is the two best conference
  <i>winning percentages</i> — mid-season, a 5–1 team outranks a 6–2 team.
  (The standings table has a toggle if you want to see it both ways.)</li>
  <li><b>A two-way tie for first between teams that met is no tie at all.</b>
  Both are in the championship game; the head-to-head winner is the #1 seed.
  The procedure below is for everything messier.</li>
</ul>

<h2>The seven steps</h2>
<p>Applied in order; the first step that separates anyone wins. With three or
more tied teams, the moment one team is seeded, the survivors go back to the
top and start over (dropping to the two-team rules once only two remain).</p>
<ol class=rules>
  <li><b>Head-to-head.</b> For two teams: did you play, and who won? For
  three-plus: winning percentage in games among the tied group — with one
  twist: a team that beat every other team in the group is seeded even if the
  group didn't all play each other.</li>
  <li><b>Common opponents.</b> Win percentage against the conference opponents
  every tied team played. Different schedules, same yardstick.</li>
  <li><b>The standings walk.</b> Compare records against the best-placed team
  everyone played, then the next, on down the standings. Tied placement groups
  count as one collective opponent — you're compared against the group, not
  its members individually — and only the members every tied team played are
  in it. A group nobody shares is walked past, not counted.</li>
  <li><b>Strength of schedule.</b> Combined conference record of each team's
  nine conference opponents. The tiebreaker equivalent of "who had the harder
  road."</li>
  <li><b>Total wins</b> across the full 12-game season — with at most one win
  over an FCS opponent counting, so a cupcake-heavy September can't decide a
  title.</li>
  <li><b>SportSource Analytics rating.</b> A proprietary metric the conference
  buys; it is not public. When a projection reaches this step, the site flags
  it rather than guessing.</li>
  <li><b>Coin toss.</b> Yes, really. It has never come to this.</li>
</ol>

<h2>A real one: the 2024 four-way tie</h2>
<p>The procedure's baptism by fire came immediately: in its first season at
sixteen teams, Arizona State, BYU, Colorado, and Iowa State all finished
7–2. Two championship-game spots, four teams, none of whom had all played
each other. Here is the full resolution — generated by this site's rules
engine from the 2024 results, matching the conference's official outcome
(Arizona State #1, Iowa State #2):</p>
<div class=worked>
  <p class=meta>Engine output, 2024 season, tie group: Arizona State · BYU ·
  Colorado · Iowa State</p>
  <ol>
{worked_2024}
  </ol>
</div>
<div class=aside><b>A question this example settles.</b> When a step
separates the group but leaves two teams tied at the top — here BYU and Iowa
State at .800 with Colorado at .600 — does Colorado get bounced, with the
other two restarting as a two-team tie? Reasonable, and many conferences do
work that way, but the Big 12 does not: its policy only removes a team from a
multi-team tie by <i>seeding</i> it, and 2024 proves the point. Bouncing
Colorado at step (b) would put <b>BYU</b> in the championship game on step
(c). The conference sent <b>Iowa State</b> — exactly what carrying all three
teams to step (d) produces.</div>

<p>Worth noticing: head-to-head never fired (the four didn't all meet),
Arizona State escaped on <b>common opponents</b>, the standings walk twice
found information but never a <i>single</i> leader, and Iowa State's ticket
was punched by <b>strength of schedule</b> — step four — while BYU and
Colorado never trailed anyone by record. That's the procedure working as
designed: it keeps asking narrower questions until exactly one team has the
better answer.</p>

<h2>The what-if simulator</h2>
<p>Every unplayed conference game on the main page has two buttons. Pick
winners — one game or all seventy-two — and the site replays the entire
procedure on the simulated season instantly, in your browser. The matchup
card, standings, and tie narratives all update; clear your picks and reality
returns. Nothing is uploaded or saved.</p>
<p>The ★ marks each game's favorite under the selected rating model, with the
projected margin (home field included) in the hover text:</p>
<table class=models>
  <tr><th>Model</th><th>What it is</th></tr>
  <tr><td><b>SP+</b></td><td>Bill Connelly's efficiency-based rating —
  the industry-standard public power number.</td></tr>
  <tr><td><b>FPI</b></td><td>ESPN's Football Power Index.</td></tr>
  <tr><td><b>Elo</b></td><td>The chess rating applied to football: beat good
  teams, number goes up.</td></tr>
  <tr><td><b>SRS</b></td><td>Simple Rating System — margin of victory
  adjusted for schedule. The classic.</td></tr>
</table>
<div class=aside>Preseason, the models carry last season's ratings until the
new year's numbers publish — each is labeled with the year it comes
from.</div>

<h2>The Championship race card</h2>
<p>Three layers, in order of certainty. <b>Clinch and elimination
statuses are proofs</b>: early in the season, strict win-count arithmetic
that no tiebreaker can undo; from mid-November, exhaustive enumeration of
every remaining outcome through the full procedure — which is also where the
"clinches with a win + a Utah loss" scenario lines come from.
<b>Percentages are Monte Carlo odds</b>: ten thousand simulations of the
rest of the season, win probabilities from an ensemble of the public rating
models, every simulated season scored with the real tiebreakers. Proofs
always override odds. And the <b>Chaos Index</b> compresses the whole race
into one number from 0 (decided) to 100 (sixteen-way pileup): 60% the
entropy of the championship odds, 25% how many living teams are tangled in
ties, 15% how many teams are still mathematically alive.</p>

<h2>How we know the engine is right</h2>
<p>The conference publishes final standings every year, but they list tied
teams as a block without applying the procedure — 2024's four 7-2 teams are
printed BYU, Arizona State, Iowa State, Colorado, while the teams actually
sent to the championship game were Arizona State and Iowa State. The pairing
itself is the only published artifact that encodes the tiebreakers' result,
so that is what we test against: <b>this engine reproduces all nine
championship-game pairings of the championship era, 2017 through 2025</b>,
from the game results alone. It also reproduces the 2024 four-way tie exactly,
which is the case that pins down the rule discussed above.</p>

<h2>Where the policy is silent, and what we chose</h2>
<p>The published procedure is specific about the ladder and mostly specific
about the mechanics, but a working implementation has to answer a few
questions the text doesn't. In the interest of showing our work:</p>
<ul>
  <li><b>Teams that trail but don't lose outright.</b> The policy removes a
  team from a multi-team tie only by <i>seeding</i> it ("after one team has an
  advantage and is seeded, all remaining teams … repeat the tie-breaking
  procedure"). It never says a team that merely trails at some step drops out.
  We carry the whole group forward — and 2024 confirms it, since bouncing
  Colorado at step (b) would have sent BYU rather than Iowa State.</li>
  <li><b>Whether tied teams count as their own common opponents.</b> Step (b)
  says "all common conference opponents played by all other teams involved in
  the tie." We read the tied teams themselves out of that set, because games
  among them are precisely what step (a) already weighed; counting them twice
  would let step (a) decide step (b).</li>
  <li><b>Which members of a tied group count.</b> Step (c) scores a tied
  placement group "as a group," and we read "common opponent" there the way
  step (b) defines it: a member counts only if every tied team played it. The
  other reading, any game against any member, seeds 2024's BYU over Iowa
  State on a 1-0 against a 1-1 that includes a Texas Tech game BYU never
  played; the conference's own Week 14 scenario table says that step was
  indecisive and sent the seed to strength of schedule. Replayed against all
  twelve outcomes the conference published that week, this reading matches
  every one and the other misses two.</li>
  <li><b>A standings group that separates without crowning anyone.</b> Step
  (c) says to compare against the next highest placed common opponent
  "proceeding through the standings." When a placement group splits the tied
  teams but leaves two or more still level at the top, we keep walking down
  the standings, and fall through to step (d) only after the whole ladder of
  opponents is exhausted.</li>
  <li><b>The championship game itself.</b> Step (e) counts wins "in a 12-game
  season," so the title game — a thirteenth — is excluded from that count, and
  from conference records everywhere on this site.</li>
</ul>
<p>Every one of these choices is testable, and the nine championship pairings
above are the test.</p>

<h2>Where the data comes from</h2>
<p>Scores arrive from
<a href="https://collegefootballdata.com">collegefootballdata.com</a>; the
procedure text comes from the
<a href="https://s3.amazonaws.com/big12sports.com/documents/2025/11/4/Big_12_Football_2024_Tiebreaker_Policy.pdf">official
Big 12 tiebreaker policy</a>. During the season the site rebuilds itself
hourly through weekend game windows (and daily otherwise), so the projection
updates within about an hour of a final whistle. The rules engine is
validated against the 2024 and 2025 seasons and every displayed conclusion
comes with its step-by-step reasoning — if you think it's wrong, the receipts
are right there. Found a bug anyway? <a
href="mailto:dept@big12ology.com">dept@big12ology.com</a>.</p>

<a class=backlink href="./">← Back to the tracker</a>
</main>
{footer}
{BEACON}
</body>
</html>
"""


RATINGS_PAGE = """<!doctype html>
<html lang=en>
<head>
<meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Big12ology ratings \u2014 every FBS team</title>
<meta name=description content="This site's own team ratings, in points of margin, for every FBS team. Filter to the Big 12.">
<link rel=canonical href="{canon}">
<link rel=icon type=image/svg+xml href="{base}favicon.svg">
<link rel=icon type=image/png sizes=32x32 href="{base}favicon-32.png">
<link rel=apple-touch-icon href="{base}favicon-180.png">
{BOOT_THEME}
{BOOT_CARDS}
<link rel=stylesheet href="{base}{v_brand}">
<script defer src="{base}{v_theme}"></script>
<script src="{base}{v_state}"></script>
<script src="{base}{v_metrics}"></script>
<script defer src="{base}{v_cards}"></script>
<meta property=og:type content=website>
<meta property=og:site_name content=Big12ology>
<meta property=og:title content="Big12ology ratings">
<meta property=og:description content="This site's own team ratings, in points of margin, for every FBS team.">
<meta property=og:url content="{canon}">
<meta property=og:image content="https://big12ology.com/season/og.png">
<meta name=twitter:card content=summary_large_image>
<style>
{how_css}
{ratings_css}
</style>
</head>
<body>
<a class=skip-link href="#main">Skip to content</a>
{topbar}
{top}

<p class=lead>{lead}</p>

<div class=rtbar>
  {filter_btn}
  <a class=wbtn href="model-how.html">{i_note}<span>How this is calculated</span></a>
</div>
{table}
<p class=rtnote>{note}</p>
{footer}
<script>
(function () {{
  var btn = document.getElementById("r-b12");
  var tab = document.getElementById("rtab");
  if (!btn || !tab) return;
  var only = false;
  btn.onclick = function () {{
    only = !only;
    var rows = tab.querySelectorAll("tbody tr");
    for (var i = 0; i < rows.length; i++) {{
      rows[i].hidden = only && rows[i].className.indexOf("b12") < 0;
    }}
    btn.setAttribute("aria-pressed", only ? "true" : "false");
    btn.title = only ? "Show every FBS team" : "Show only Big 12 teams";
    // Guarded, like every other caller: a page shipped without metrics.js
    // must keep working. Nothing about who pressed it is sent, only that
    // the table was narrowed or widened.
    if (window.B12Metrics) window.B12Metrics.send("ratings", only ? "b12" : "all");
    var lab = btn.querySelector(".blab");
    if (lab) lab.textContent = only ? "All FBS" : "Big 12 only";
    var use = btn.querySelector("use");
    if (use) use.setAttribute("href", only ? "#i-filteroff" : "#i-filter");
  }};
}})();
</script>
</body>
</html>
"""


RATINGS_CSS = """
/* The ratings table. Fixed columns so rank, rating and record line up down
   the page rather than drifting with the widest team name. */
.rtwrap { overflow-x:auto; margin:10px 0 6px }
.rtab { border-collapse:collapse; width:100%; min-width:26rem;
  font-size:var(--t-label); font-variant-numeric:tabular-nums }
.rtab th, .rtab td { padding:6px 12px 6px 0; white-space:nowrap;
  border-bottom:1px solid var(--line) }
.rtab thead th { font-size:var(--t-fine); text-transform:uppercase;
  letter-spacing:.05em; color:var(--dim); font-weight:600;
  border-bottom:2px solid var(--line); position:sticky; top:0;
  background:var(--bg) }
.rtab .rk { color:var(--dim); width:3.5rem; text-align:right }
.rtab .rv, .rtab thead th.rv { text-align:right; font-weight:600 }
.rtab .rc { color:var(--dim); font-size:var(--t-meta) }
.rtab tbody tr.b12 .rk { color:var(--ink) }
.rtab tbody tr.b12 td { background:color-mix(in srgb, var(--accent) 7%,
  transparent) }
/* Ranks are over all of FBS and do not renumber when the list is filtered:
   a Big 12 team's number is its place in the country, which is the only
   thing it could usefully mean. */
.rtab tr[hidden] { display:none }
.rtnote { color:var(--dim); font-size:var(--t-meta); margin:2px 0 0 }
.rtbar { display:flex; gap:10px; align-items:center; flex-wrap:wrap;
  margin:14px 0 4px }
/* CARRIED, NOT INHERITED. .wbtn and .gi live in inline/subpage.css, which
   the schedule pages load and this one does not: it is built on the
   explainer's stylesheet. Without them the buttons rendered as two enormous
   unsized SVGs with the labels adrift beneath. Copied rather than pulling
   the whole sheet in, because this page needs two rules out of four hundred
   lines, and duplicating two is cheaper to read than loading the rest. */
.rtbar .gi { width:15px; height:15px; flex:0 0 15px; color:var(--dim);
  opacity:.85 }
.rtbar .wbtn { font:inherit; font-size:var(--t-row); font-weight:600;
  line-height:1.5; border:1px solid var(--line); background:var(--panel);
  color:var(--ink); border-radius:7px; padding:5px 11px; cursor:pointer;
  white-space:nowrap; display:inline-flex; align-items:center; gap:6px;
  text-decoration:none; box-shadow:0 1px 0 rgba(0,0,0,.05) }
.rtbar .wbtn:hover { border-color:var(--accent); background:var(--bg) }
.rtbar button.wbtn:active { transform:translateY(1px); box-shadow:none }
.rtbar .wbtn:focus-visible { outline:2px solid var(--accent);
  outline-offset:2px }
.rtbar .wbtn[aria-pressed=true] { border-color:var(--accent);
  color:var(--accent) }
"""


MODEL_CSS = """/* The one table on this page. Figures right-aligned under their headers and
   in the same tabular figures the rest of the site uses for numbers, so the
   columns line up instead of drifting with the digits. */
.scorewrap { overflow-x:auto; margin:14px 0 4px }
.scoretab { border-collapse:collapse; font-size:var(--t-label);
  font-variant-numeric:tabular-nums; min-width:32rem }
.scoretab th, .scoretab td { padding:7px 16px 7px 0; white-space:nowrap;
  border-bottom:1px solid var(--line) }
.scoretab thead th { font-size:var(--t-fine); text-transform:uppercase;
  letter-spacing:.05em; color:var(--dim); font-weight:600;
  border-bottom:2px solid var(--line) }
.scoretab .num, .scoretab thead th:not(:first-child) { text-align:right }
.scoretab tbody th { text-align:left; font-weight:600 }
.scoretab tbody tr:last-child th,
.scoretab tbody tr:last-child td { border-bottom:0 }
"""


MODEL_PAGE = """<!doctype html>
<html lang=en>
<head>
<meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>How our rating is calculated \u2014 Big12ology</title>
<meta name=description content="The one rating on this site we compute ourselves: least squares over every result, home field measured rather than assumed, and the out-of-sample numbers that justify it.">
<link rel=canonical href="https://big12ology.com/season/model-how.html">
<link rel=icon type=image/svg+xml href="{base}favicon.svg">
<link rel=icon type=image/png sizes=32x32 href="{base}favicon-32.png">
<link rel=apple-touch-icon href="{base}favicon-180.png">
{BOOT_THEME}
{BOOT_CARDS}
<link rel=stylesheet href="{base}{v_brand}">
<script defer src="{base}{v_theme}"></script>
<script src="{base}{v_state}"></script>
<script src="{base}{v_metrics}"></script>
<script defer src="{base}{v_cards}"></script>
<meta property=og:type content=article>
<meta property=og:site_name content=Big12ology>
<meta property=og:title content="How our rating is calculated">
<meta property=og:description content="Least squares over every result, home field measured rather than assumed, and the out-of-sample numbers that justify it.">
<meta property=og:url content="https://big12ology.com/season/model-how.html">
<meta property=og:image content="https://big12ology.com/season/og.png">
<meta name=twitter:card content=summary_large_image>
<style>
{how_css}
{model_css}
</style>
</head>
<body>
<a class=skip-link href="#main">Skip to content</a>
{topbar}
{top}

<p class=backlink><a href="model.html">&#8592; The ratings</a></p>

<p class=lead>The Lab weighs several ratings of who is better. Most of them
are published elsewhere and quoted here. One is computed on this site, from
the same results everything else on it is built from, and this page is what
it does.</p>

<h2>One sentence</h2>
<p>Every game says <b>the home team won by this much</b>. The rating is the
set of team numbers that comes closest to explaining all of them at once.</p>
<p class=note>Formally: choose ratings and a home-field number minimizing the
squared error of <code>margin = rating(home) \u2212 rating(away) + home
field</code> across every result.</p>

<h2>Whose method this is</h2>
<p>The method is <b>Kenneth Massey\u2019s</b> least-squares rating, set out in
his 1997 thesis
<a href="https://masseyratings.com/theory/massey97.pdf">Statistical Models
Applied to the Rating of Sports Teams</a> and used in various forms ever
since, including as a component of the old BCS formula. Massey publishes his
own ratings at <a href="https://masseyratings.com/">masseyratings.com</a>;
those are his and are not reproduced here. What follows is his method applied
to this site\u2019s own results.</p>

<p>Three things depart from the plain version:</p>
<ul>
  <li><b>Ratings are shrunk toward zero.</b> Textbook least squares believes
  every result completely. A penalty on large ratings means a team only
  travels far from average when the evidence keeps insisting, which matters
  most when there is least evidence.</li>
  <li><b>Non-FBS opponents are kept, pooled into one team.</b> The usual
  treatment is to drop those games. Keeping them recovers roughly 126
  results a season.</li>
  <li><b>Home field is measured, not assumed.</b> It is fitted alongside the
  ratings rather than set to a constant beforehand.</li>
</ul>
<p class=note>Each is described below, with what it is worth.</p>

<h2>What comes out</h2>
<ul>
  <li><b>Ratings in points.</b> A team rated 8 higher than another is an
  eight-point favorite on a neutral field. No conversion and no scaling
  constant \u2014 the number already is the margin it predicts.</li>
  <li><b>A measured home field.</b> It is a free parameter of the fit rather
  than a constant chosen in advance, so the games decide it. Over a full
  season it settles near three points.</li>
  <li><b>Zero is average.</b> Ratings are centered: positive is better than a
  typical FBS team, negative is worse.</li>
</ul>

<h2>How it treats a season</h2>
<p><b>Every game counts the same, whenever it was played.</b> A result from
September carries the same weight in December as one from last week. Recency
weighting was tested and made the rating less accurate, not more.</p>

<p><b>Ratings are pulled toward the middle.</b> A team that has won once by 40
is not four touchdowns better than the field; it has one result. The fit is
charged for large ratings, so a rating only travels far from zero when the
evidence keeps insisting. The effect is large in September and fades on its
own as games accumulate.</p>

<p><b>Games against FCS opposition count, together.</b> Beating an FCS side by
three says something, so those results are used, with every non-FBS opponent
treated as a single pooled team. Rated individually they would contribute
mostly the noise of teams that played one FBS game all year.</p>

<p><b>Blowouts are not capped.</b> A 45-point win is entered as 45. Damping
them was tested and, alongside the pull toward the middle, changed nothing.</p>

<h2>Early in a season</h2>
<p>For the first month, no arithmetic can separate <em>this team is
better</em> from <em>this team was at home</em>. The give-away is the home
field number: fitted on two weeks it reads around twelve points, four times
what it should be, because it is absorbing differences the games have not
yet pinned on anyone. It settles once teams have played five.</p>
<p>Until then the rating is not published, and last season\u2019s is shown in
its place, pulled toward average to reflect that a year has passed. The Lab
labels it with the season it came from, as it does for any rating still on
last year\u2019s numbers.</p>

<h2>How accurate it is</h2>
<p>Measured the way it is used: rate the weeks already played, predict the
week ahead, repeat for every week of a finished season. Against the same
games, with and without the two adjustments above:</p>
{scoreboard}
<p class=note>Roughly a point and a quarter of accuracy per game, holding
across two independent seasons and winning 10 of 12 weeks in 2024 and 9 of 12
in 2025. Against the published systems on the same out-of-sample games it is
ahead of some and level with the best of them.</p>

{footer}
</body>
</html>
"""


def build_model_ratings(year, matchcard, outdir=None):
    """Render site/model.html: this site's own ratings, every FBS team.

    The numbers shown are the ones the rest of the site reasons about, after
    engine.regress_stale — not the raw fit. A reader comparing a team here
    against the margin on its game page should see the same arithmetic, and
    publishing the unregressed figures would quietly make those two disagree
    whenever the rating is still last season's.
    """
    # A FINISHED SEASON SHOWS ITS OWN FINAL RATING, unregressed. Regression
    # exists to say "this is last year's, and a year has passed" — which is
    # true on the live page and nonsense on the 2025 archive, where 2025's
    # rating is not stale, it is the answer. The live season shows what the
    # rest of the site actually reasons about, regressed or not.
    # Only for a season that is over. The refit writes the live season into
    # the same store, in the checkout of the run that made it, so that one
    # build found a 2026 entry there and published the live page as "Final
    # 2026 ratings" until the next deploy replaced it. The store having an
    # entry does not make a season finished; the calendar does.
    own = fetcher.load_own(year) if year != LIVE_YEAR else None
    live = load_ratings(year).get("systems", {}).get(fetcher.OURS) or {}
    s = own if own and own.get("ratings") else live
    archived = bool(own and own.get("ratings"))
    ratings = s.get("ratings") or {}
    teams_ = load_teams()
    b12 = set(fetcher.BIG12)
    rows = []
    for rank, (t, v) in enumerate(
            sorted(ratings.items(), key=lambda kv: -kv[1]), 1):
        # No conference column. teams.json carries the sixteen Big 12
        # schools and nothing else, so it would have been blank on 120 of
        # 136 rows — worse than not asking. Big 12 teams are marked by the
        # row tint instead, which is also what the filter keys on.
        cls = " class=b12" if t in b12 else ""
        rows.append(f"<tr{cls}><td class=rk>{rank}</td>"
                    f"<td>{team_name(t, logo=False)}</td>"
                    f"<td class=rv>{v:+.1f}</td></tr>")
    src_year = s.get("year")
    stale = not archived and src_year is not None and src_year != year
    shown = (f"<b>These are the {src_year} ratings</b>, pulled "
             f"{int(round((1 - (s.get('regressed') or 1)) * 100))}% toward "
             f"average because a season has passed. {year}\u2019s own "
             f"ratings replace them once teams have played about five games "
             f"each \u2014 until then there is no way to tell a good team "
             f"from a team that has been at home. " if stale else "")
    lead = (
        shown +
        "Every FBS team, rated in points of margin: the difference between "
        "two teams is the margin this site expects on a neutral field, "
        "before home advantage. Zero is an average FBS team."
        if ratings else
        # Two different nothings. A finished season that predates the rating
        # has no numbers and never will; the live one has none YET. Saying
        # "not published yet" on the 2024 archive would promise a table that
        # is never coming.
        "This season\u2019s ratings are not published yet. They need about "
        "five games per team before the fit can tell a good team from a home "
        "team, and until then the race and the game pages use last "
        "season\u2019s, regressed."
        if s else
        "This rating was not computed for this season.")
    note = "" if not ratings else (
        (f"Final {src_year} ratings, fitted to all {s.get('games', 0)} "
         f"FBS-against-FBS games that season. " if archived else "")
        + (f"Home advantage is measured at {s['hfa']:.1f} points and is not "
           f"included above. " if s.get("hfa") else "")
        + "Ranks are over all of FBS and do not renumber when filtered.")
    # When the numbers above were last fitted, for the footer. Only where a
    # fit recorded it: the archived seasons are final and say so in the note,
    # and a fit from before the stamp existed has nothing to quote.
    asof = ""
    try:
        d = datetime.date.fromisoformat((s.get("fitted") or "")[:10])
        asof = f"ratings last fit {_MON[d.month - 1]} {d.day}"
    except ValueError:
        pass
    out = os.path.join(outdir or SITE, "model.html")
    with open(out, "w") as f:
        f.write(RATINGS_PAGE.format(
            base=BASE, how_css=HOW_CSS, ratings_css=RATINGS_CSS,
            lead=lead, note=note, i_note=icon("note"),
            # PER SEASON, not the live URL. Each year's table is different
            # data — 2024 shows 2024's final ratings — so three pages all
            # declaring themselves canonical at /tiebreaker/model.html would
            # tell a crawler two of them are duplicates of a page they do not
            # match. The explainer is genuinely the same every year and keeps
            # a single canonical, which is what the evergreen list is for.
            canon=("https://big12ology.com/season/model.html"
                   if year == LIVE_YEAR else
                   f"https://big12ology.com/season/{year}/model.html"),
            # No filter and no table furniture with nothing to filter: an
            # empty table prints its headers and a rule under them, which
            # reads as a table that failed to load rather than a season
            # that has none.
            filter_btn=("" if not rows else
                        '<button id=r-b12 class=wbtn aria-pressed=false '
                        'title="Show only Big 12 teams">'
                        + icon("filter")
                        + '<span class=blab>Big 12 only</span></button>'),
            table=("" if not rows else
                   '<div class=rtwrap><table class=rtab id=rtab>'
                   '<thead><tr><th class=rk>rank</th><th>team</th>'
                   '<th class=rv>rating</th></tr></thead><tbody>'
                   + "".join(rows) + '</tbody></table></div>'),
            BOOT_THEME=BOOT_THEME, BOOT_CARDS=BOOT_CARDS,
            v_brand=asset_v("brand.css"), v_theme=asset_v("theme.js"),
            v_cards=asset_v("cards.js"), v_state=asset_v("state.js"),
            v_metrics=asset_v("metrics.js"),
            topbar=topbar("tiebreaker", year, BASE),
            footer=footer(asof if not archived else ""),
            top=tracker_top(year, "model", matchcard, page="model.html")))
    print(f"built {out} ({len(rows)} teams)")


def build_model_how(year, matchcard, outdir=None):
    """Render site/model-how.html: how the rating is computed.

    The scoreboard is written out here rather than measured live. Running a
    rolling-origin backtest over two finished seasons is seconds of work on
    every build to re-derive numbers that cannot move: 2024 and 2025 are
    over, and massey.py's constants were chosen from exactly these figures.
    They are in tests/test_massey.py as the fixture the model is pinned to,
    so a change that would make this page wrong fails the suite instead.
    """
    rows = [("2024", "13.96", "12.60", "1.24", "0.76", "1.72", "10", "12"),
            ("2025", "13.70", "12.43", "1.33", "0.77", "1.91", "9", "12")]
    body = "".join(
        f"<tr><th scope=row>{y}</th>"
        f"<td class=num>{a}</td><td class=num>{b}</td>"
        f"<td class=num><b>{g}</b></td>"
        f"<td class=num>{lo} to {hi}</td>"
        f"<td class=num>{w} of {n}</td></tr>"
        for y, a, b, g, lo, hi, w, n in rows)
    scoreboard = (
        "<div class=scorewrap><table class=scoretab>"
        "<thead><tr><th scope=col>season</th>"
        "<th scope=col>without</th><th scope=col>with</th>"
        "<th scope=col>improvement</th><th scope=col>95% interval</th>"
        "<th scope=col>weeks better</th></tr></thead>"
        f"<tbody>{body}</tbody></table></div>"
        "<p class=note>Average miss per game, in points \u2014 lower is "
        "better. The interval is a paired bootstrap over every prediction.</p>")
    out = os.path.join(outdir or SITE, "model-how.html")
    with open(out, "w") as f:
        f.write(MODEL_PAGE.format(
            base=BASE, how_css=HOW_CSS, model_css=MODEL_CSS,
            scoreboard=scoreboard,
            gain24="1.24", gain25="1.33",
            BOOT_THEME=BOOT_THEME, BOOT_CARDS=BOOT_CARDS,
            v_brand=asset_v("brand.css"), v_theme=asset_v("theme.js"),
            v_cards=asset_v("cards.js"), v_state=asset_v("state.js"),
            v_metrics=asset_v("metrics.js"),
            topbar=topbar("tiebreaker", year, BASE),
            footer=footer(),
            top=tracker_top(year, "model", matchcard,
                            page="model-how.html")))
    print(f"built {out}")


def build_explainer(year, matchcard, outdir=None):
    """Render site/how.html. The 2024 worked example is generated live by the
    rules engine from the frozen season data in history/."""
    games = json.load(open(os.path.join(HERE, "history", "games_2024.json")))
    groups = engine.placement_groups(games)
    order, log, resolved, _events = engine.break_tie(groups[0], games)
    assert resolved and order[0] == "Arizona State" and order[1] == "Iowa State", \
        "2024 worked example no longer matches the historical outcome"
    worked = "".join(
        f'    <li class=seeded>{esc(line)}</li>\n' if "seeded." in line
        else f"    <li>{esc(line)}</li>\n" for line in log)
    out = os.path.join(outdir or SITE, "how.html")
    with open(out, "w") as f:
        f.write(EXPLAINER.format(
            worked_2024=worked, base=BASE,
            how_css=HOW_CSS,
            BOOT_THEME=BOOT_THEME, BOOT_CARDS=BOOT_CARDS, BEACON=BEACON,
            v_brand=asset_v("brand.css"),
            v_theme=asset_v("theme.js"),
        v_cards=asset_v("cards.js"),
        v_state=asset_v("state.js"),
        v_metrics=asset_v("metrics.js"),
            topbar=topbar("tiebreaker", year, BASE),
            footer=footer(),
            top=tracker_top(year, "how", matchcard, page="how.html")))
    print(f"built {out}")


# A game is expected to be final about three and a half hours after kickoff.
# Before that there is nothing to learn; long after it, a game still without a
# result is not coming back, and asking again every twenty minutes for the
# rest of the season is how a quota disappears.
SETTLES_AFTER = datetime.timedelta(hours=3, minutes=30)
GIVE_UP_AFTER = datetime.timedelta(days=4)


def pending_results(games, now=None):
    """Games that should have finished by now and have no result on file.

    THIS IS WHAT MAKES A RUN FREE. The scores file changes only when a game
    ends, so a build already holding every finished result has nothing to ask
    the provider — and most builds are exactly that.

    It matters because the schedule cannot be trusted. Measured on this repo,
    GitHub fires a scheduled run a median 19 minutes late, 130 at the 90th
    percentile, and drops one slot in ten outright. The answer is to run far
    more often than needed and make the extra runs cost nothing, which only
    works if a run with nothing to learn is silent.

    Reading it the safe way round: this answers "could the answer have
    changed", not "has it". A kickoff we do not know — start_tbd carries a
    placeholder hour — counts as pending once that placeholder passes, which
    errs toward asking. Erring toward asking costs one call; erring toward
    silence costs a wrong scoreboard.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    due = []
    for g in games:
        # rules.has_score, and of all the places that test was written the short
        # way this is the one where it did real damage rather than merely
        # risking a crash. A row holding one score and a null satisfied the
        # old check, so this function called the game settled and skipped it —
        # meaning the single row whose result is provably incomplete was the
        # one row the build would never go back and ask about again. It stayed
        # half-scored until some later game in the same file happened to
        # trigger a fetch. That is precisely the "erring toward silence" the
        # docstring above rules out, arrived at by accident.
        if g.get("completed") and rules.has_score(g):
            continue
        start = g.get("start")
        if not start:
            continue
        try:
            t = datetime.datetime.fromisoformat(start.replace("Z", "+00:00"))
        except ValueError:
            continue
        if t + SETTLES_AFTER <= now <= t + GIVE_UP_AFTER:
            due.append(g)
    return due


# How far ahead an unannounced kickoff is worth a call. Windows are assigned
# twelve or six days out, and the six-day ones are the ones that are still
# open in game week, so this reaches the coming Saturday from the Sunday
# before it and no further. A game a fortnight away with no time is not news.
TBD_WINDOW = datetime.timedelta(days=7)


def unannounced_soon(games, now=None):
    """Games inside the coming week whose kickoff time is still a placeholder.

    THE HOLE pending_results LEAVES. That rule fetches when a game should
    have a result and does not, which is right for scores and blind to the
    other thing the provider changes: a kickoff time being announced. Windows
    held to the six-day selection are set after the previous Saturday's
    games, which is after the weekend's last final has already been fetched,
    so nothing was due and nothing asked until the Tuesday refresh. On
    2026-10-11 the slate read "Sat, Oct 17 · time TBD" for Utah at Colorado
    with ESPN printed beside it, and the provider had had 8:15 for hours.

    This only says which games are worth asking about. How often the build
    may act on it is load_games' business, and the answer there is once a
    day.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    soon = []
    for g in games:
        if g.get("completed") or not g.get("start_tbd") or not g.get("start"):
            continue
        try:
            t = datetime.datetime.fromisoformat(
                g["start"].replace("Z", "+00:00"))
        except ValueError:
            continue
        # The placeholder is midnight Eastern on game day, so a game is
        # still "ahead" for most of the day it is played on.
        if now - datetime.timedelta(days=1) <= t <= now + TBD_WINDOW:
            soon.append(g)
    return soon


# The week's ratings turn over at 07:00 UTC on Monday, which is midnight
# Pacific on Sunday night: every FBS game of the weekend is final by then,
# the late Hawaii kickoff included. They used to wait for the Tuesday
# refresh, a day and a half after the last result they depend on.
RATINGS_WEEKDAY, RATINGS_HOUR = 0, 7
# And how long after that a missed refit is still worth making. Past Friday
# night the next weekend has started, and a fit taken with half of Saturday
# played is worse than last Monday's.
RATINGS_WINDOW = datetime.timedelta(days=5)


def ratings_due(fitted, now=None):
    """Whether the ratings should be refitted on this run.

    A RULE ABOUT THE CLOCK, NOT ABOUT WHICH CRON FIRED. The refit used to
    belong to one scheduled slot a week, and this repo's own measurements say
    a slot arrives a median 19 minutes late and one in ten never arrives. So
    it is asked on every scheduled run instead and answered from the stamp on
    the file: due if the last fit is older than this week's Monday turnover
    and the turnover is less than five days gone. The first run after
    midnight Pacific does the work, every later one sees the new stamp and
    is free, and a dropped run costs an hour, not a week.

    `fitted` is fetcher.ratings_fitted(year). None, meaning no stamp at all,
    is due: a file that cannot say when it was fitted is not known to be
    fresh.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    turn = (now - datetime.timedelta(days=(now.weekday() - RATINGS_WEEKDAY) % 7)
            ).replace(hour=RATINGS_HOUR, minute=0, second=0, microsecond=0)
    if turn > now:
        turn -= datetime.timedelta(days=7)
    if now - turn > RATINGS_WINDOW:
        return False
    return fitted is None or fitted < turn


def _refit_ratings(year):
    """Refetch and refit, and never take the build down doing it: a spent
    quota or an outage leaves the committed ratings in place and says so."""
    try:
        fetcher.fetch_ratings(year)
    except Exception as e:
        warn = f"ratings refresh failed ({e}) — using committed ratings"
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::warning::{warn}")
        print(f"WARNING: {warn}")


def load_games(year, refetch=False, refresh=False, refresh_lines=False,
               refresh_ratings=False):
    """data/ is committed, so a build normally reads it and calls nothing.

    The CFBD key allows 1,000 calls a month. Only one thing changes on the
    hour — the live season's scores — so --fetch buys exactly that, one
    call. Ratings are published weekly; the first scheduled run after the
    Monday turnover picks those up (ratings_due: one call per system and one
    for our own fit, prior seasons from disk), and --refresh-ratings does it
    on demand. --refresh is the Tuesday run that opens the week: lines and
    media, forced, on a weekly cron and not every hour. Lines drift
    daily, and one call buys the whole season's market, so --refresh-lines
    spends exactly that call on the crons in between. Finished seasons and
    the team list are never refetched at all: they cannot change, and they
    are in the repo."""
    path = os.path.join(HERE, "data", f"games_{year}.json")
    asked_media = False
    if refetch:
        # THE RATINGS, on their own clock: see ratings_due. --refresh-ratings
        # is the manual run, which asks regardless. Scheduled runs come
        # through as --refresh-lines or --refresh and ask only when the week
        # has turned over, so a push or a Worker-dispatched deploy never
        # spends these calls. Here, ahead of the no-new-results return
        # below, for the same reason the lines are: Monday morning is
        # exactly when no game is due and the ratings are.
        if refresh_ratings or ((refresh_lines or refresh) and ratings_due(
                fetcher.ratings_fitted(year))):
            _refit_ratings(year)
        if refresh_lines and not refresh:
            # Before the no-new-results skip below, which returns without
            # reaching the main fetch: a Saturday morning with no game
            # finished since Thursday is exactly when the lines have moved
            # the most. Guarded the same way as the main fetch — stale
            # lines beat no site.
            try:
                fetcher.fetch_lines(year)
            except Exception as e:
                warn = f"lines refresh failed ({e}) — using committed lines"
                if os.environ.get("GITHUB_ACTIONS"):
                    print(f"::warning::{warn}")
                print(f"WARNING: {warn}")
            # Broadcasts ride along on the same runs, gated on their own
            # clock (fetcher.MEDIA_MIN_AGE_HOURS) so this costs one call a
            # day rather than one a run. They used to move only on the
            # Tuesday refresh, which is up to a week behind a rolling
            # 12-/6-day selection window. Guarded separately: a broadcast
            # is the least load-bearing thing on the card, and it must not
            # take the lines refresh down with it.
            #
            # WHETHER IT ASKED is remembered, because that is the clock the
            # kickoff check below runs on. A broadcast window and a kickoff
            # time are the same announcement, so the run that goes looking
            # for one is the run that may go looking for the other, and the
            # broadcast gate is already "once a day" with a stamp that
            # survives a CI checkout. A second stamp would be a second thing
            # to commit back and keep in step for no gain.
            try:
                asked_media = fetcher.media_due(year)
                fetcher.fetch_media(year)
            except Exception as e:
                asked_media = False
                print(f"WARNING: media refresh failed ({e}) — "
                      f"using committed broadcasts")
        # ASK ONLY WHEN THE ANSWER COULD HAVE MOVED. --refresh is exempt: the
        # weekly run also pulls ratings and lines, which change on their own
        # schedule rather than when a game ends, and it doubles as the
        # guaranteed periodic full refresh that catches a correction to a
        # game this would otherwise have stopped asking about.
        if not refresh and os.path.exists(path):
            try:
                have = json.load(open(path))
            except (OSError, ValueError):
                have = None
            if have is not None:
                due = pending_results(have)
                # Once a day at most, and only when the day's broadcast
                # check has just run: see unannounced_soon for the hole
                # this closes and the media fetch above for the clock.
                tbd = unannounced_soon(have) if asked_media else []
                if not due and not tbd:
                    print(f"{year}: no game has finished since the last "
                          f"fetch — no call made")
                    return fetcher.mark_ccg(have)
                if due:
                    names = ", ".join(f"{g['away']} at {g['home']}"
                                      for g in due[:3])
                    print(f"{year}: {len(due)} game(s) due a result "
                          f"({names}{'...' if len(due) > 3 else ''}) "
                          f"— fetching")
                else:
                    names = ", ".join(f"{g['away']} at {g['home']}"
                                      for g in tbd[:3])
                    print(f"{year}: {len(tbd)} kickoff(s) this week not "
                          f"announced ({names}{'...' if len(tbd) > 3 else ''})"
                          f" — fetching")
        try:
            # Explicit: --fetch is a request for fresh scores, and
            # fetch_season now reads its cache unless told otherwise.
            games = fetcher.fetch_season(year, force=True)
            if refresh:
                # The ratings are not refetched here any more. They turn
                # over on Monday (ratings_due, above), and this run has
                # already asked that question on its way in.
                # FORCED ONLY IF THIS IS THE RUN THAT OPENS THE WEEK. Two
                # refreshes can arrive on a Tuesday now: the one the Worker
                # dispatches on time, and pages.yml's own cron, which GitHub
                # has been delivering five to eight hours late. Whichever is
                # second finds the slate already on disk and has nothing to
                # freeze, so it takes the same age-gated path as any other
                # run and usually spends nothing. Unknown reads as not open:
                # forcing twice costs two calls, and skipping the check on
                # the run that does open the week costs the openers.
                try:
                    opened = pickem_mod.week_is_open(
                        year, fetcher.mark_ccg(games), load_lines(year))
                except Exception:
                    opened = False
                if opened:
                    print(f"{year}: the week is already open, so the lines "
                          f"and broadcasts are not forced")
                # force_cfbd: this is the run that publishes the slate, and
                # the openers it freezes into the page should be checked
                # rather than inherited from whenever the daily gate last
                # let a CFBD call through.
                fetcher.fetch_lines(year, force_cfbd=not opened)
                # Broadcast windows are announced about two weeks out and
                # move after that. Weekly is the right cadence: on the
                # hourly build it would be 300 calls a month to learn the
                # same thing the Tuesday run already knows.
                fetcher.fetch_media(year, force=not opened)
            if not os.path.exists(os.path.join(HERE, "data", "teams.json")):
                fetcher.fetch_teams()
            return fetcher.mark_ccg(games)
        except Exception as e:
            # A spent quota or an API outage must not take the whole domain
            # down with it — this build deploys the hub and the attendance
            # tracker too. data/ is committed, so fall back to it and say so
            # loudly. Stale scores beat no site.
            warn = f"live fetch failed ({e}) — building from committed data/"
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::warning::{warn}")
            print(f"WARNING: {warn}")
            if not os.path.exists(path):
                raise
    if not os.path.exists(path):
        return fetcher.mark_ccg(fetcher.fetch_season(year))
    # Repair on load rather than on fetch, so the seasons already committed
    # are correct without spending a call to re-pull them.
    return fetcher.mark_ccg(json.load(open(path)))


def build_season(year, games, outdir, base, feed=True, sched_outdir=None,
                 sched_base=None):
    """Write one season's whole page set. `base` is the relative path back to
    the shared assets — empty at the root, "../" inside an archived year."""
    global BASE, SEASON
    BASE = base
    SEASON = year
    os.makedirs(outdir, exist_ok=True)
    site_url = "https://big12ology.com/season/"
    canon = site_url if year == LIVE_YEAR else f"{site_url}{year}/"
    base = BASE

    page, ctx = render(year, games)
    with open(os.path.join(outdir, "lab.html"), "w") as f:
        f.write(page)

    overrides = rules.load_overrides()
    systems = load_ratings(year).get("systems", {})
    # render() has just run exactly this, off the same games, the same
    # ratings and a fixed seed, so a second run is guaranteed to produce the
    # same numbers at full price. That was a wasted three seconds when the
    # week cost one simulation; causal leverage buys two more per tracked
    # game, so on an eight-game Saturday the duplicate is most of a minute.
    sims = ctx.get("sims") or {}
    rows = engine.standings(games, overrides)
    display_rows = pad_standings(rows, games)

    yr = f"the {year} Big 12 season"
    pages = [
        ("race.html", "The Race", "race", build_race_page(ctx),
         f"Who is in, who is out and who controls their own fate in {yr} — "
         "clinch and elimination proofs, championship-game odds, and the "
         "Chaos Index.", ""),
        ("standings.html", "The Standings", "standings", ctx["standingspage"],
         "The Big 12 standings as the conference keeps them, with ties left "
         f"standing, next to the same {year} board with every tie broken — "
         "plus a week-by-week replay of how the season moved.",
         f'<script defer src="{base}{asset_v("pct.js")}"></script>'
         f'<script defer src="{base}{asset_v("why.js")}"></script>'
         f'<script defer src="{base}{asset_v("replay.js")}"></script>'),
        ("empire.html", "The Empire", "empire",
         empire_page(year, games, ctx["teams"]),
         f"The {yr} Big 12 imperialism map: every county in the lower 48 "
         "starts with its nearest Big 12 school, and every conference win "
         "takes everything the loser holds. Replayed week by week.",
         f'<script defer src="{base}{asset_v("empire.js")}"></script>'),
        ("schedule.html", "The Schedule", "schedule",
         build_schedule_page(games, ctx),
         f"This week's Big 12 games in {yr}: kickoff times, where they are "
         "played, the forecast, and a link to every preview.",
         # pickcon.js asks once for the whole week and fills whichever slate
         # cards have a split worth showing. Everything else on this page is
         # static, and stays static if it never answers.
         LOCAL_TIME_JS + (
             f'<script defer src="/season/{asset_v("gauge.js")}">'
             f'</script>'
             f'<script defer src="/season/{asset_v("pickcon.js")}">'
             f'</script>' if PICKEM_ENABLED else "")),
        ("matrix.html", "The Matrix", "matrix",
         build_matrix_page(ctx),
         f"The {yr} Big 12 head-to-head grid: who plays whom, home or away "
         "and in which week — and the third of the grid the draw never "
         "pairs at all.",
         ""),
        ("draw.html", "The Draw", "draw",
         build_draw_page(year, games, ctx["systems"], ctx["teams"]),
         f"What the unbalanced {yr} schedule was worth, in wins: every Big "
         "12 team's expected conference record on every other team's slate.",
         ""),
        ("rotation.html", "The Rotation", "rotation",
         build_rotation_page(year, games, ctx["teams"], ctx["series"]),
         f"Who each Big 12 team misses in {yr}, the last time they met as "
         "conference opponents, and every pairing's all-time conference "
         "record — 48 of the 120 pairings sit out a season.",
         ""),
    ]
    hist_frag = os.path.join(HERE, "history", "history_body.html")
    if os.path.exists(hist_frag):
        pages.append(("history.html", "The Archive", "history",
                      rebase(open(hist_frag).read()),
                      "Every Big 12 tie since 2017, what the tiebreakers "
                      "produced, and where a different reading of the rules "
                      "would have sent a different team to the title game.",
                      ""))
    lad_frag = os.path.join(HERE, "history", "ladder_body.html")
    if os.path.exists(lad_frag):
        pages.append(("ladder.html", "The Ladder", "ladder",
                      rebase(open(lad_frag).read()),
                      "How far down the Big 12 tiebreak ladder each tie has "
                      "actually walked — and why it matters that step six, a "
                      "proprietary rating nobody can inspect, has never "
                      "fired.",
                      ""))
    cut_frag = os.path.join(HERE, "history", "cutline_body.html")
    if os.path.exists(cut_frag):
        pages.append(("cutline.html", "The Cut Line", "cutline",
                      rebase(open(cut_frag).read()),
                      "What conference record it has actually taken to reach "
                      "the Big 12 championship game — and the three seasons a "
                      "team on the identical record stayed home.",
                      ""))
    # The PADDED board, so a team that has not played a conference game yet
    # still has a page in September; engine.standings alone has six rows
    # in week 3.
    clinch = engine.clinch_analyze(
        games, overrides,
        probs=engine.win_probs(games, systems) if systems else None)["teams"]
    pages.append(("teams.html", "The Teams", "teams",
                  teams_index_body(year, display_rows, sims, clinch),
                  f"Every Big 12 team in {yr}, one page each: record, "
                  "title-game odds, the schedule with the model's line, "
                  "what matters next, the draw, the gates and the history.",
                  ""))
    # Both lists below are the evergreen set and they are independent copies:
    # this one decides the canonical URL, the one in write_discovery decides
    # the sitemap. Updating one and not the other is the standing trap.
    evergreen = {"history.html", "how.html", "cutline.html",
                 "ladder.html"}
    sched_url = "https://big12ology.com/schedule/"
    sched_canon = sched_url if year == LIVE_YEAR else f"{sched_url}{year}/"
    if sched_outdir:
        os.makedirs(sched_outdir, exist_ok=True)

    # A page with a preview image of its own. The Empire's is the newest
    # weekly card, by its versioned name: a social site caches a preview by
    # URL, so an unversioned one would show whatever week it first saw.
    page_og = {}
    card = empire_card(year, games, ctx["teams"])
    if card:
        page_og["empire.html"] = (f"https://big12ology.com/season/{card}",
                                  1200, 630)
    for fname, title, active, body, desc, head in pages:
        schedule_page = fname in SCHEDULE_PAGES
        if schedule_page and not sched_outdir:
            continue
        # Seasons share the tie archive and the rules explainer verbatim, so
        # the archived copies point their canonical at the live one rather
        # than competing with it as duplicates.
        if schedule_page:
            # The schedule itself is the section's front page, so it is
            # written as index.html and its canonical carries no filename.
            index = fname == "schedule.html"
            out_name = "index.html" if index else fname
            if index:
                title = SECTIONS["schedule"]["title"]
            body = rebase_from(body, base, sched_base)
            target = sched_outdir
            cu = sched_canon if index else sched_canon + fname
            sect = "schedule"
            # A front page is addressed as a directory, so the year pills
            # carry no filename for it.
            pg = "" if index else fname
            BASE_was, globals()["BASE"] = BASE, sched_base
        else:
            target = outdir
            cu = (site_url + fname if fname in evergreen else canon + fname)
            sect = "tiebreaker"
            pg = fname
        try:
            with open(os.path.join(target,
                                   out_name if schedule_page else fname),
                      "w") as f:
                f.write(build_subpage(title, active, body, year,
                                      matchcard_for(fname, year, ctx),
                                      canon=cu, desc=desc,
                                      head=head, section=sect, page=pg,
                                      og=page_og.get(fname)))
        finally:
            if schedule_page:
                globals()["BASE"] = BASE_was
        if fname in MOVED_TO_SCHEDULE:
            # The old address keeps working. These pages were linked from
            # the tiebreaker nav for a day and are in the sitemap already.
            with open(os.path.join(outdir, fname), "w") as f:
                f.write(redirect_stub(cu, title))

    # A page per game, for the live season only. Archived seasons are read
    # for results, and the leverage a game page exists to show is settled
    # once a season is decided.
    if sched_outdir and year == LIVE_YEAR:
        gdir = os.path.join(sched_outdir, "game")
        os.makedirs(gdir, exist_ok=True)
        # One directory deeper than the schedule pages, so the climb goes on
        # the front: "../" + "../tiebreaker/". Appending it instead walks
        # out of the site root and every asset 404s in silence.
        BASE_was, globals()["BASE"] = BASE, "../" + sched_base
        try:
            for g in games:
                if not g.get("id"):
                    continue
                slug = game_slug(g)
                body = rebase_from(build_game_page(g, ctx), base, BASE)
                with open(os.path.join(gdir, slug), "w") as f:
                    f.write(build_subpage(
                        f"{g['away']} {joiner(g)} {g['home']}",
                        "schedule", body, year,
                        "", canon=f"{sched_canon}game/{slug}",
                        desc=game_desc(g, year),
                        # The only script on a game page, and the only place
                        # the schedule section touches /api/*. Deferred and
                        # entirely optional: it fills the consensus card or
                        # leaves it hidden.
                        # The same kickoff line as the slate, so it needs the
                        # same script. Without it a game page printed the
                        # venue's clock alone — "Sat 5:00 PM IST" on a page
                        # whose whole job is telling you when to watch, with
                        # the slate one click away answering it properly.
                        head=(LOCAL_TIME_JS
                              # gauge.js first: pickcon.js calls it, and defer
                              # runs them in document order.
                              + (f'<script defer '
                                 f'src="/season/{asset_v("gauge.js")}">'
                                 f'</script>'
                                 f'<script defer '
                                 f'src="/season/{asset_v("pickcon.js")}">'
                                 f'</script>' if PICKEM_ENABLED else "")
                              + game_jsonld(g, year,
                                            f"{sched_canon}game/{slug}")),
                        section="schedule", page="", up="../"))
        finally:
            globals()["BASE"] = BASE_was
        print(f"built {len(games)} game pages -> {gdir}")

        # Which game has a page, keyed by the id everything else here is
        # keyed by. The attendance tracker is the reader for this: it holds
        # the same games and the same ids, but nothing that could reproduce a
        # slug — the names in a slug are CFBD's spelling of them, and
        # "Texas A&M" becomes "texas-a-m" by a rule that lives in this file
        # and nowhere near that page. Publishing the answer beats publishing
        # the rule twice.
        #
        # Live season only, because that is when game pages exist. A season
        # roll therefore empties last year's entries out rather than leaving
        # a map to 120 pages that have been deleted.
        with open(os.path.join(gdir, "previews.json"), "w") as f:
            json.dump({"season": year,
                       "games": {str(g["id"]): game_slug(g)
                                 for g in sorted(games,
                                                 key=lambda g: g.get("id") or 0)
                                 if g.get("id")}},
                      f, separators=(",", ":"), sort_keys=True)

    write_team_pages(year, games, ctx, display_rows, clinch, outdir, base,
                     canon)

    build_explainer(year, matchcard_for("how.html", year, ctx), outdir)
    build_model_ratings(year, matchcard_for("model.html", year, ctx),
                        outdir)
    build_model_how(year, matchcard_for("model-how.html", year, ctx),
                    outdir)

    if feed:
        write_if_unchanged_skip(
            os.path.join(outdir, "feed.xml"),
            feed_mod.build_feed(games, year, systems, overrides),
            re.compile(r"<lastBuildDate>[^<]*</lastBuildDate>"))

    ccg = engine.championship(games, overrides)
    cl = engine.clinch_analyze(games, overrides)
    data = {
        "generated": datetime.datetime.now(datetime.timezone.utc)
            .isoformat(timespec="seconds"),
        "season": year,
        # THE PADDED BOARD, all sixteen. This published the engine's ranked
        # rows, which in September is a two-team payload beside a sixteen-row
        # page, and the two disagreed about rank as well as about length:
        # tools/verify-consistency.py compares standings.csv, data.json and
        # the table people read, and they are only one board if they come
        # from one list.
        "standings": [{k: v for k, v in r.items() if k != "log"}
                      for r in display_rows],
        "championship": ccg,
        # The single game that moves the title race most in the next week
        # that HAS a conference game — next_conf_week_ids already skips
        # ahead over a week with none, so this needs no calendar logic of
        # its own. Written here because write_hub runs after this file and
        # reads it; recomputing ten thousand seasons to put one game on the
        # front page would be a poor trade.
        "leverage_top": (lambda L: {
            "away": L[0]["away"], "home": L[0]["home"],
            "start": L[0]["game"].get("start"),
            # The week it is actually in. These games come from
            # next_conf_week_ids, which is the next week with unplayed
            # CONFERENCE games — not the current one. In August that is a
            # month away, and the hub used to introduce it as "this week".
            "week": L[0]["game"].get("week"),
            "total": L[0]["total"],
            "pair": {t: list(v) for t, v in (L[0].get("pair") or {}).items()},
        } if L else None)(leverage_of(sims)),
        "race": {t: {"status": i["status"], "destiny": i["destiny"],
                     "p_ccg": (sims.get(t, {}) or {}).get("p_ccg"),
                     "exp_conf_wins": (sims.get(t, {}) or {}).get("exp_w")}
                 for t, i in cl["teams"].items()},
    }
    write_if_unchanged_skip(
        os.path.join(outdir, "data.json"),
        json.dumps(data, indent=1),
        re.compile(r'"generated": "[^"]*"'))
    write_forecast(year, games, systems, sims)
    with open(os.path.join(outdir, "standings.csv"), "w") as f:
        # `tied` is true wherever a position is shared rather than won: the
        # unresolved remainder of a tie, where `rank` is only the alphabet,
        # and the teams with no conference game yet, who are level at 0-0.
        # The pages show both as "T1", and a consumer sorting on rank
        # deserves the same warning. Appended last so position-indexed
        # readers of the old shape keep working.
        #
        # display_rows, not rows, for the reason data.json publishes it: the
        # CSV is one of the three things verify-consistency holds against
        # each other, and a season three weeks old had two lines in it.
        f.write("rank,team,conf_w,conf_l,nonconf_w,nonconf_l,"
                "overall_w,overall_l,p_ccg,tied\n")
        ranks = display_ranks(display_rows)
        for r in display_rows:
            p = (sims.get(r["team"], {}) or {}).get("p_ccg", "")
            tied = "true" if ranks[r["team"]].startswith("T") else "false"
            f.write(f"{r['rank']},{r['team']},{r['conf_w']},{r['conf_l']},"
                    f"{r['nonconf_w']},{r['nonconf_l']},{r['overall_w']},"
                    f"{r['overall_l']},{p},{tied}\n")

    # The Brief is the front door of every season. index.html is its file
    # name, which is what MATCHCARD_PAGES names it by.
    brief = build_brief(year, games, overrides, systems, sims,
                        matchcard_for("index.html", year, ctx), canon=canon)
    with open(os.path.join(outdir, "index.html"), "w") as f:
        f.write(brief)
    # brief.html was the Brief's address before it moved to the front door
    with open(os.path.join(outdir, "brief.html"), "w") as f:
        f.write('<!doctype html><meta charset=utf-8>'
                '<meta http-equiv=refresh content="0; url=./">'
                f'<link rel=canonical href="{canon}">'
                '<title>The Brief</title><a href="./">The Brief</a>')
    BASE = ""
    print(f"built {year} -> {outdir}")


def alltime_h2h_card(year, games, teams, series=None):
    """Every pairing's all-time record as conference opponents.

    This grid belongs on the rotation page because the rotation is what
    shapes it: a format that leaves 48 of the 120 pairings unplayed every
    year produces a ledger full of 1-0s, blanks and lopsided one-game
    "series". It used to sit at the bottom of the tie archive, where the tie
    archive's own styles were the only thing holding it up.

    Same treatment as the current-season grid on the schedule page — one
    card, the site's win-percentage ramp, the same empty-cell marks — rather
    than a second look for the same kind of table.
    """
    seasons = fetcher.usable_seasons(range(2011, year))
    # Handed down from render() so fifteen seasons are read once a build.
    # Optional, because this card is legible on its own and the tests call it
    # that way; absent, it pays for itself.
    wl = series_records(year, teams, games) if series is None else series
    # In August the live season has no results in it, and dating the grid
    # through a season nobody has played yet is a claim about games that do
    # not exist.
    played = any(g["conference_game"] and not g.get("ccg") and g["completed"]
                 for g in games)
    through = year if played else max(seasons, default=year)
    order = sorted(teams)
    head = "".join(f"<th title='{esc(t)}'>{team_name(t, text=team_abbr(teams, t), logo=False)}</th>"
                   for t in order)
    body, never, once = [], 0, 0
    for a in order:
        cells = []
        for b in order:
            if a == b:
                cells.append("<td class=selfcell aria-hidden=true>&#9587;</td>")
                continue
            w, l = wl[a][b]
            n = w + l
            if not n:
                never += 1
                cells.append(f"<td class=nomeet title='{esc(a)} and {esc(b)} "
                             f"have never met as conference opponents'>"
                             f"&bull;</td>")
                continue
            if n == 1:
                once += 1
            cells.append(
                f"<td style='color:{winpct_color(w / n)}' title='{esc(a)} "
                f"{w}&ndash;{l} vs {esc(b)} in {n} conference "
                f"meeting{'' if n == 1 else 's'}'>{w}&ndash;{l}</td>")
        body.append(f"<tr><td class=teamcell>{team_name(a, 14)}</td>"
                    f"{''.join(cells)}</tr>")
    # Both counts walk the grid twice, once from each team's side.
    pairs = len(order) * (len(order) - 1) // 2
    never, once = never // 2, once // 2
    gap = (f"<b>{never}</b> of the {pairs} pairings "
           f"{'has' if never == 1 else 'have'} still never met in conference "
           f"play" if never else
           f"all {pairs} pairings have now happened at least once")

    # `through` is the last season with results in it, which between January
    # and September is not the season this page is for. Two year pills then
    # render a byte-identical grid, and a table that does not move when you
    # change the year reads as one that failed to load rather than as a
    # ledger nothing has been added to yet. The page already knows which it
    # is — `played`, above — and used to keep it to itself.
    pending = ("" if through == year else
               f" No {year} conference game has been played yet, so this is "
               f"where {through} left it and it matches the {through} page "
               f"exactly; it starts moving again with the first conference "
               f"Saturday.")

    return f"""<div class=card id=alltimeh2h>
<h2>All-time head-to-head</h2>
<p>Every pairing's record as conference opponents, 2011&#8211;{through}, read
across: the row team's wins first. {gap}, and <b>{once}</b> have met exactly
once — the whole series is one Saturday.{pending}</p>
<div class="tablescroll scrollbox"><table class=h2h>
<thead><tr><th></th>{head}</tr></thead>
<tbody>{''.join(body)}</tbody></table></div>
<p class=note>Conference meetings only, and membership as it was at the time —
the same games the table above counts, so a pairing's record and the year it
was last played never disagree. Championship-game rematches are left out,
because the schedule only granted that pairing once. 2020 is not counted, as
everywhere else on this site: teams played eight, nine and ten conference
games that season. Many of these pairs first met in 2023 or 2024 — that's
realignment for you.</p>
</div>"""


def build_rotation_page(year, games, teams, series=None):
    """Who each team misses, and when they last met in conference play.

    Nine games among sixteen teams leaves 48 of the 120 pairings unplayed
    every season — the permanent condition of this format, and the reason
    two teams on the same record did not face the same league."""
    rows, st = rotation_mod.report(
        games, teams, fetcher.usable_seasons(range(2011, year)))
    sitting = st["pairs_total"] - st["pairs_played"]

    def pair_line(a, b):
        return (f"{team_name(a)} <span class=dim>and</span> "
                f"{team_name(b)}")

    firsts = ""
    if st["firsts"]:
        items = "".join(f"<li>{pair_line(a, b)}</li>" for a, b in st["firsts"])
        remaining = st["pairs_total"] - st["pairs_ever"] - len(st["firsts"])
        firsts = f"""<div class=card id=firstmeet>
<h2>{'The last first meeting' if remaining == 0 and len(st['firsts']) == 1
     else 'Meeting for the first time'}</h2>
<ul class=firstlist>{items}</ul>
<p class=note>Of the {st['pairs_total']} pairings this conference contains,
{st['pairs_ever']} had already happened in conference play.
{'This is the last one that had not. After ' + str(year) +
 ', every pair in the Big 12 will have played as conference opponents.'
 if remaining == 0 and len(st['firsts']) == 1
 else f'{remaining} pairings will still be waiting after {year}.'}</p>
</div>"""

    body = []
    for r in rows:
        cells = "".join(
            f"<li>{logo_img(m['opponent'], 16)}"
            f"<span class=mabbr>"
            f"{team_name(m['opponent'], text=team_abbr(teams, m['opponent']), logo=False)}"
            f"</span>"
            + (f"<span class=myr>{m['last']}</span>" if m["last"]
               else "<span class='myr warnpill'>never</span>")
            + "</li>"
            for m in r["missing"])
        body.append(f"<tr><td class=teamcell>{team_name(r['team'])}</td>"
                    f"<td><ul class=misslist>{cells}</ul></td></tr>")

    return f"""{firsts}
<div class=card id=rotationcard>
<h2>Who you miss</h2>
<p>Nine conference games among sixteen teams. <b>{sitting}</b> of the
{st['pairs_total']} possible pairings sit out {year} entirely — more than a
third of the league each team never sees. The year beside each name is the
last season the two met <em>as conference opponents</em>.</p>
<div class="tablescroll scrollbox"><table class=rotationtable>
<tbody>{''.join(body)}</tbody></table></div>
<p class=note>Conference meetings only, and membership as it was at the
time: these programs have played each other in non-conference games and
bowls for decades, so "never" here is a fact about the league, not about the
two schools. A Utah–Baylor game in 2015 was not a Big 12 meeting — Utah was
in the Pac-12.</p>
</div>
{alltime_h2h_card(year, games, teams, series)}"""


def draw_color(d, span):
    """The site's win-percentage ramp, re-centerd on zero.

    Same red-to-green anchors every other number here uses, so the page does
    not introduce a second color language — but mapped so that 0 sits at the
    neutral middle, negative runs red and positive runs green. Green means an
    easier road than the same team would average, not a better team."""
    if not span:
        return winpct_color(0.5)
    return winpct_color(max(0.0, min(1.0, 0.5 + d / (2 * span))))


def svg_logo(team, x, y, size=16):
    """A team mark inside an SVG, the way the bump chart does it."""
    e = MARKS.get(team)
    if not e or e.get("usable") is False:
        return ""
    ext = (e.get("ext") or ".svg").lstrip(".")
    return (f'<image href="{BASE}logos/{e["key"]}.{ext}" x="{x:.1f}" '
            f'y="{y:.1f}" width="{size}" height="{size}"/>')


def draw_bars(rows, teams, span):
    """Diverging bars: the schedule column, and only the schedule column.

    Built to the same pattern as the bump chart — fixed geometry inside a
    scrolling wrapper rather than a scaling viewBox, marks via <image>, the
    same 11px type. A chart that sets its own type size is a second visual
    language on a site that has one."""
    # 940 is the bump chart's canvas width. Same width in the same card
    # means the same scale factor, which means 11px type renders at the same
    # apparent size as every other chart here. Drawn at 660 it scaled 1.67x
    # in a card this wide and the labels came out half again too big.
    W, rowH, gap = 940, 20, 6
    m = {"t": 10, "r": 26, "b": 26, "l": 190}
    H = m["t"] + len(rows) * (rowH + gap) + m["b"]
    iw = W - m["l"] - m["r"]
    mid = m["l"] + iw / 2
    # Leave room past the longest bar for its value, so the number sits with
    # the bar instead of in a column of its own.
    scale = ((iw / 2) - 34) / span if span else 0
    out = [f'<line x1="{mid:.1f}" x2="{mid:.1f}" y1="{m["t"] - 2}" '
           f'y2="{H - m["b"] + 2}" class=dgrid />']
    for i, r in enumerate(rows):
        y = m["t"] + i * (rowH + gap)
        cy = y + rowH / 2
        v = r["vs_average"]
        w = max(abs(v) * scale, 1.5)
        x = mid - w if v < 0 else mid
        col = draw_color(v, span)
        out.append(f'<g class=dteam><title>{esc(r["team"])}: {v:+.2f} '
                   f'expected wins vs its own average across all sixteen '
                   f'schedules</title>')
        out.append(svg_logo(r["team"], 8, cy - 8))
        out.append(f'<text x="30" y="{cy + 4:.1f}" class=dlabel>'
                   f'{esc(r["team"])}</text>')
        out.append(f'<rect x="{x:.1f}" y="{y + 3:.1f}" width="{w:.1f}" '
                   f'height="{rowH - 6}" rx="3" fill="{col}"/>')
        vx = (x - 6) if v < 0 else (x + w + 6)
        anchor = "end" if v < 0 else "start"
        out.append(f'<text x="{vx:.1f}" y="{cy + 4:.1f}" class=dval '
                   f'text-anchor="{anchor}" fill="{col}">{v:+.2f}</text>')
        out.append("</g>")
    out.append(f'<text x="{m["l"]}" y="{H - 8}" class=dtick>'
               f'&#8592; harder than this team\'s own average</text>')
    out.append(f'<text x="{W - m["r"]}" y="{H - 8}" text-anchor="end" '
               f'class=dtick>easier &#8594;</text>')
    return (f'<div class=drawwrap><svg class=drawchart viewBox="0 0 {W} {H}" '
            f'role="img" aria-label="Schedule difficulty by team, in expected '
            f'wins above or below what each team would average across all '
            f'sixteen schedules">{"".join(out)}</svg></div>')


def build_draw_page(year, games, systems, teams):
    """What the unbalanced schedule was worth, in wins.

    The page has one job that it originally failed at: making clear that two
    different quantities live in the same table. How many games a team is
    expected to win is mostly a fact about the team. How that compares to the
    same team on every other schedule is the only part that is about the
    schedule."""
    if not systems:
        return ("<div class=card><h2>The draw</h2><p class=note>This page "
                "needs the rating systems, and ratings are only fetched for "
                "the live season — an archived year has none, so there is "
                "nothing here to compute. See the live season for the "
                "current draw.</p></div>")
    m, rows = swap_mod.matrix(games, systems, list(teams))
    if not rows:
        return ("<div class=card><h2>The draw</h2><p class=note>No conference "
                "schedule yet.</p></div>")

    span = max(abs(r["vs_average"]) for r in rows) or 1.0
    spread = rows[-1]["vs_average"] - rows[0]["vs_average"]
    hardest, easiest = rows[0], rows[-1]
    most = max(rows, key=lambda r: r["own"])
    least = min(rows, key=lambda r: r["own"])
    n = round(1 / spread) if spread > 0.05 else 20
    every = ("a season" if n <= 1 else "every other season" if n == 2
             else f"every {n} seasons")

    summary = "".join(
        f"<tr><td class=teamcell>{team_name(r['team'])}</td>"
        f"<td class=num style='color:{draw_color(r['vs_average'], span)};"
        f"font-weight:700'>{r['vs_average']:+.2f}</td>"
        f"<td class=num>{r['own']:.1f}</td>"
        f"<td class=num>{r['hardest'][0]:.1f}</td>"
        f"<td class=dim>{esc(team_abbr(teams, r['hardest'][1]))}</td>"
        f"<td class=num>{r['easiest'][0]:.1f}</td>"
        f"<td class=dim>{esc(team_abbr(teams, r['easiest'][1]))}</td></tr>"
        for r in rows)

    head = "".join(f"<th title='{esc(t)}'>{team_name(t, text=team_abbr(teams, t), logo=False)}</th>"
                   for t in sorted(m))
    body = []
    for t in sorted(m):
        vals = [v for v in m[t].values() if v is not None]
        avg = sum(vals) / len(vals) if vals else 0
        # Color each cell against that team's OWN average, not against the
        # whole grid. Colored on raw wins the grid would just restate which
        # teams are good, in color, and the schedule question would vanish.
        cells = []
        for owner in sorted(m):
            v = m[t][owner]
            if v is None:
                cells.append("<td class=dim>&middot;</td>")
                continue
            own = " own" if owner == t else ""
            cells.append(
                f"<td class='dcell{own}' style='background:"
                f"{draw_color(v - avg, span)}' "
                f"title='{esc(t)} on {esc(owner)}&#39;s schedule: {v:.1f} "
                f"wins, {v - avg:+.1f} vs its own average'>{v:.1f}</td>")
        body.append(f"<tr><td class=teamcell>"
                    f"{team_name(t, text=team_abbr(teams, t))}</td>"
                    f"{''.join(cells)}</tr>")

    return f"""<div class=card id=drawlede>
<h2>What the draw was worth</h2>
<p>Sixteen teams play nine conference games out of a possible fifteen.
Nobody plays everybody, so two teams finishing 7&#8209;2 did not attempt the
same thing — and the standings cannot tell you which of them had the harder
road. This can.</p>
<p><b>{esc(hardest['team'])} drew the hardest schedule in the league and
{esc(easiest['team'])} drew the easiest.</b> Between them sits
<b>{spread:.2f}</b> of an expected win — worth about one game {every}, which is roughly the margin that decides a championship-game berth.</p>
{draw_bars(rows, teams, span)}
<p class=note>Each bar is that team's own schedule measured against what the
<em>same team</em> would average across all sixteen schedules. Same roster,
same strength, sixteen different roads: only the schedule changes, so only
the schedule is being measured.</p>
</div>

<div class=card id=drawsummary>
<h2>How to read the numbers</h2>
<p>Two different things live in the table below, and telling them apart is
the whole trick.</p>
<ul class=drawkey>
<li><b>vs average</b> is the schedule. A team's own draw minus what it would
average across all sixteen. Negative is a harder road than typical. <b>This
is the only column about scheduling</b>, and the one the table is sorted
by.</li>
<li><b>Own draw</b> is mostly the team. {esc(most['team'])} expects {most['own']:.1f}
conference wins and {esc(least['team'])} {least['own']:.1f}, and that gap is
about how good they are, not about who they play. Comparing this column down the page tells you very
little.</li>
<li><b>Hardest</b> and <b>easiest slate</b> are the extremes behind the first
column: the schedule that would cost this team the most wins, and the one
that would cost it least, with whose schedule it is.</li>
</ul>
<div class="tablescroll scrollbox"><table class=drawsum>
<thead><tr><th>Team</th><th>vs average</th><th>Own draw</th>
<th colspan=2>Hardest slate</th><th colspan=2>Easiest slate</th></tr></thead>
<tbody>{summary}</tbody></table></div>
</div>

<div class=card id=drawgrid>
<h2>Every team on every schedule</h2>
<div class="tablescroll scrollbox"><table class=drawgridtable>
<thead><tr><th></th>{head}</tr></thead>
<tbody>{''.join(body)}</tbody></table></div>
<p class=note>Read a row: that team's expected wins on each column's
schedule. Color is <em>within the row</em> — green where that schedule is
easier than the row's own average, red where it is harder. Coloring by raw
wins instead would have just restated which teams are good, in color, and
lost the question entirely. The outlined diagonal is the schedule each team
actually drew.</p>
<p class=note><b>A team cannot play itself.</b> Where a borrowed schedule
contains the borrower, it faces the team it borrowed from instead — Houston
on Texas Tech's slate still plays Texas Tech. Without that substitution,
borrowing the best team's schedule would quietly delete the best team from
your season and score it as an easier road; it inflated this spread by
roughly half a win. Win probabilities come from the same rating ensemble as
the championship odds.</p>
</div>"""


def redirect_stub(to, title):
    """A page that moved. Meta-refresh plus a canonical, and a real link for
    anything that honors neither."""
    return ('<!doctype html><meta charset=utf-8>'
            f'<meta http-equiv=refresh content="0; url={to}">'
            f'<link rel=canonical href="{to}">'
            '<meta name=robots content="noindex, follow">'
            f'<title>{esc(title)} — moved</title>'
            f'<p><a href="{to}">{esc(title)} has moved to {to}</a></p>')


def forecast_games(games, systems):
    """{game_id: what the model said}, for every game still to be played.

    The team odds are graded per season; these are graded per game, and a
    game is the unit a reader remembers. `margin` is the ensemble's expected
    home margin in points, the number the simulations draw around; `p_home`
    is the ensemble's home win probability; `spread` is the market's home
    line at the same moment, absent when no book had one. Each is signed
    the way its source signs it: a positive margin favors the home side, a
    negative spread does.

    `systems` is each system's own expected home margin, for the games it
    rates both sides of, which is what the scorecard grades: the per-system
    favorite as it stood before kickoff, not the one today's ratings would
    name after seeing the result.

    The team pages read these back to put the pre-kickoff line beside the
    result. Today's ratings cannot do that honestly once they have seen the
    game, which was the caveat the scorecard carried and this removes.
    """
    margins = engine.ensemble_margin(games, systems)
    probs = engine.win_probs(games, systems)
    out = {}
    for g in games:
        gid = g.get("id")
        if g["completed"] or g.get("ccg") or gid not in margins:
            continue
        rec = {"week": g["week"], "home": g["home"], "away": g["away"],
               "margin": round(margins[gid], 2),
               "p_home": round(probs.get(gid, 0.5), 3)}
        per_system = {}
        for name, s in systems.items():
            d = system_margin(s, g, strict=True)
            if d is not None:
                per_system[name] = round(d, 2)
        if per_system:
            rec["systems"] = per_system
        if g.get("neutral_site"):
            rec["neutral"] = True
        sp = (g.get("line") or {}).get("spread")
        if sp is not None:
            rec["spread"] = sp
        out[str(gid)] = rec
    return out


_FORECAST_GAMES = {}


def forecast_for(year, g):
    """What the model said about a game before it was played, from the
    forecast records, or None.

    The record for week N is written while N is the last week with a
    result in it, and stops being written the moment a week N+1 game has
    one. So the last state of week-(N).json is the last thing the build
    said before any week-(N+1) game had a result: for a week-W game, the
    week-(W-1) record is the pre-kickoff forecast, and that is the file
    this reads. A game the file does not hold, a kickoff moved between
    weeks, falls back to the latest earlier record that does.
    """
    if year not in _FORECAST_GAMES:
        by_week = {}
        d = os.path.join(HERE, "forecasts", str(year))
        for name in (os.listdir(d) if os.path.isdir(d) else []):
            if not name.startswith("week-") or not name.endswith(".json"):
                continue
            try:
                f = json.load(open(os.path.join(d, name)))
            except (OSError, ValueError):
                continue
            if f.get("games") and f.get("through_week") is not None:
                by_week[f["through_week"]] = f["games"]
        _FORECAST_GAMES[year] = by_week
    gid = str(g.get("id"))
    for tw in sorted(_FORECAST_GAMES[year], reverse=True):
        if tw < g["week"] and gid in _FORECAST_GAMES[year][tw]:
            return _FORECAST_GAMES[year][tw][gid]
    return None


def write_forecast(year, games, systems, sims):
    """Keep what we predicted, so it can be graded later.

    Odds are recomputed from scratch every build and thrown away, which is
    fine for serving a page and fatal for ever asking "was the model any
    good?". Nothing that produced a forecast survives the build: the ratings
    file is overwritten each fetch, and a rebuild in December cannot
    reconstruct what September believed. A week not written down here is
    gone for good, so this writes one file per week and nothing grades it
    yet — the grading needs seasons of these first.

    The model description matters as much as the number. A reliability curve
    over forecasts made by four different model configurations, with no
    record of which was which, measures nothing.
    """
    if not sims or year != LIVE_YEAR:
        return                       # archived seasons have nothing to predict
    done = [g for g in games if g["completed"] and not g.get("ccg")]
    week = max((g["week"] for g in done), default=0)
    out = os.path.join(HERE, "forecasts", str(year))
    os.makedirs(out, exist_ok=True)
    payload = {
        "season": year,
        "through_week": week,
        "games_complete": len(done),
        "generated": datetime.datetime.now(datetime.timezone.utc)
                             .replace(microsecond=0).isoformat(),
        "model": {
            "n_sims": engine.constants()["N_SIMS"],
            "rating_sigma": round(engine.rating_sigma(games), 3),
            "margin_sigma": engine.constants()["MARGIN_SIGMA"],
            "systems": {n: {"year": s.get("year"),
                            "regressed": s.get("regressed")}
                        for n, s in systems.items()},
        },
        # simulate() mixes bookkeeping into its return — "_n", and "_cond"
        # when leverage is tracked. Select on shape, not on a name blocklist
        # that the next key added would slip past.
        "teams": {t: {"p_ccg": round(v["p_ccg"], 4),
                      "exp_w": round(v["exp_w"], 3)}
                  for t, v in sims.items()
                  if isinstance(v, dict) and "p_ccg" in v},
        # Per game, for the same reason as per team. See forecast_games.
        "games": forecast_games(games, systems),
    }
    p = os.path.join(out, f"week-{week:02d}.json")
    # Overwritten within a week on purpose: the hourly build keeps refining
    # the same week, and what settles is that week's final state.
    #
    # But only when something actually moved. The odds are deterministic, so
    # between results the payload is identical apart from `generated` — and
    # rewriting it anyway would hand CI a one-line diff to commit on every
    # hourly build, roughly three hundred a month, every one of them saying
    # nothing. Compare without the timestamp and leave the file alone. The
    # market spreads in `games` move on the daily lines refresh, so a
    # rewrite a day is now the expected rate rather than one a week.
    if os.path.exists(p):
        try:
            old = json.load(open(p))
            if {k: v for k, v in old.items() if k != "generated"} == \
               {k: v for k, v in payload.items() if k != "generated"}:
                print(f"forecast: week {week} unchanged")
                return
        except (ValueError, OSError):
            pass                     # unreadable: fall through and rewrite
    with open(p, "w") as f:
        json.dump(payload, f, indent=1, sort_keys=True)
    print(f"forecast: week {week} -> {p}")


def _live_games_for_sitemap():
    """The live season's games, read straight off disk: write_discovery runs
    after the build and does not carry the season it just rendered."""
    p = os.path.join(HERE, "data", f"games_{LIVE_YEAR}.json")
    try:
        return [g for g in json.load(open(p)) if g.get("id")]
    except (OSError, ValueError):
        return []


# Every pick'em body is a shell. The parts that vary per viewer and per second
# are empty here and filled by app.js; the parts that are true for everybody —
# what the page is, what to do without JavaScript, where the data lives — are
# in the markup, so a reader with a dead network or a blocked script still gets
# a page that explains itself rather than a blank panel.
#
# The two live regions are separate on purpose. role=status is polite and
# carries save progress; role=alert is assertive and carries only the lock and
# a lost session. A lock is not a polite update, and "Saved" must never
# interrupt someone mid-sentence.
PICKEM_LIVE_REGIONS = """
<p id=savestate class=pk-savestate role=status aria-live=polite aria-atomic=true></p>
<p id=alertstate class=pk-alertstate role=alert></p>"""

PICKEM_NOSCRIPT = """
<noscript><p class=note><b>The picker needs JavaScript.</b> The rules and this
week's slate are readable without it:
<a href="/pools/pickem/rules.html">The Rules</a>, or
<a href="/api/slate">the slate as JSON</a>.</p></noscript>"""

PICKEM_SLATE_BODY = f"""
<div class=card id=lockcard hidden>
  <p class=pk-lockline>Locks at first kickoff &mdash;
    <time id=lockat datetime=""></time>
    <span id=cd class=pk-cd aria-hidden=true></span></p>
  <!-- Filled by app.js, and only when the week is not played on one day.
       "Locks at first kickoff" is the whole rule and is already true, but on a
       week that opens with a Thursday game it reads as though it applies to
       Thursday's games — and week 1 of 2026 opens exactly that way, with three
       Thursday non-conference games and eleven on Saturday. Somebody who
       assumes Saturday's card is still open on Friday has lost the week. -->
  <p class=pk-lockspan id=lockspan hidden></p>
  <p class=pk-slatecount id=slatecount></p>
  <!-- The other half of the deadline story: picks lock above, and the lines
       locked already — at publish, whose timestamp the slate carries. Said
       here so "frozen when the week is published" is a checkable time on
       the page that shows the numbers. -->
  <p class=pk-slatecount id=linefroze hidden></p>
</div>
<p class=pk-signedout id=signedout hidden><a href="/pools/account.html">Sign in</a>
  to make your picks.</p>
<p class=pk-signedout id=needsname hidden>Choose a display name before you can
  pick &mdash; <a href="/pools/account.html">it takes a moment</a>.</p>
<!-- The slate's card, the same anatomy as the survivor pick card: header
     with the title and the week selector, the standing facts (how picking
     works, who is in), the live regions, the status note, then the rows.
     Everything about the slate lives inside it — nothing on this site
     floats on the page background except the sign-in bars, which carry
     their own frame. The title flips to "Week N, before it opens" on a
     look-ahead and app.js owns the text; the selector hides until there is
     more than one week to offer. -->
<div class=card id=slatecard>
  <div class=pk-boardhead>
    <h2 id=slatecardtitle>This week's slate</h2>
    <label class=pk-wksel hidden>Week
      <select id=slatewk aria-label="Which week to look at"></select></label>
  </div>
  <p class=pk-hint id=signedin hidden>Picks save automatically and lock at
    kickoff.</p>
  <!-- Who is in this game: distinct people with at least one pick this
       season. initCounts fills it, past the same threshold the hub uses. -->
  <p class=note id=pkplayers hidden></p>
  {PICKEM_LIVE_REGIONS}
  <p class=note id=slateload>Loading this week's slate&hellip;</p>
  <form id=slateform>
    <div id=slate class=pk-slate></div>
  </form>
</div>
{PICKEM_NOSCRIPT}
<span class=sr-only role=status id=cdsr></span>"""

PICKEM_CARD_BODY = f"""
<div class="card pk-fitcard">
  <div class=pk-boardhead>
    <h2>Your card</h2>
    <label class=pk-wksel hidden>Week
      <select id=cardwk aria-label="Which week to show"></select>
    </label>
  </div>
  <p class=pk-cardseason id=cardseason hidden></p>
  <p class=note id=cardnote>Loading&hellip;</p>
  <div id=card></div>
  <!-- The split column explains itself here rather than in a tooltip on every
       row. A `title` is invisible on a phone, which is most of the people
       reading this, so "6 of 10" sitting in a narrow column was a number with
       nothing to attach it to. Said once, under the card, it covers every row
       including the ones showing a bar. -->
  <p class=note>Once a week locks, each row shows how the whole room split on
  that game. A handful of picks is not a room &mdash; three people leaning one
  way would draw the same bar as three hundred &mdash; so the split waits for
  ten and counts up to it until then.</p>
</div>
{PICKEM_NOSCRIPT}"""

PICKEM_BOARD_BODY = f"""
<div class=card id=roomcard hidden>
  <h2>The room</h2>
  <div id=roombody></div>
</div>
<div class=pk-duo>
  <div class=card>
    <div class=pk-boardhead>
      <h2>The Board</h2>
      <label class=pk-wksel>Week
        <select id=wksel aria-label="Which week to show"></select>
      </label>
    </div>
    <p class=note id=boardnote>Loading&hellip;</p>
    <div class=table-wrap><div class=table-scroll>
      <table id=board></table>
    </div></div>
  </div>
  <div class=card id=histcard hidden>
    <h2>Week by week</h2>
    <p class=note id=histnote></p>
    <div id=hist></div>
  </div>
</div>
{PICKEM_NOSCRIPT}"""

PICKEM_GRID_BODY = f"""
<div class=card id=gridcard>
  <div class=pk-boardhead>
    <h2>Every card, side by side</h2>
    <label class=pk-wksel hidden>Week
      <select id=gridwk aria-label="Which week to show"></select>
    </label>
  </div>
  <div class=table-wrap><div class=table-scroll>
    <table id=grid></table>
  </div></div>
  <p class=note id=gridnote>Loading&hellip;</p>
  <!-- The rule, on the page it is a rule about. The Board can be read at any
       hour because a record is not a position; a card is, and publishing one
       of these while the week was open would hand the last picker everybody
       else's homework. Said here rather than only in The Rules because this
       is the page where a reader notices the week they wanted is missing. -->
  <p class=note>A week appears here the moment it locks, and not a minute
  before. While anyone can still pick, nobody's card is public. Picks
  are colored once the game is graded: green beat the spread, red did not,
  grey pushed. A dash is a game that player left blank.</p>
</div>
{PICKEM_NOSCRIPT}"""

# One player, both games. Reached from every name the site prints, and the
# reason those names became links.
#
# It sits at /pools/ rather than inside either game, for the same reason the
# account page does: it spans both, and a page about a person filed under
# "pickem" would be lying about half of what is on it. Its nav is POOLS_NAV,
# so the way back is into either game rather than back to the board you came
# from. A player page is a leaf, and the browser's back button is what
# returns you to a row in a table.
#
# Every region is empty in the file and filled by app.js from the one request
# it makes. What is NOT here is any of the withholding: the server sends a
# locked week or nothing, so there is no state the page has to be trusted to
# hide.
PLAYER_BODY = f"""
<div class=card id=playercard>
  <div id=phead><h2>Loading&hellip;</h2></div>
  <p class=note id=perr></p>
</div>
<div class=card id=pcard hidden>
  <h2>The pick&rsquo;em, week by week</h2>
  <div id=pweeks></div>
  <p class=note id=pnote></p>
  <div id=pbody></div>
  <p class=note>Weeks appear here once they lock. Each row shows the side
  they took, the number it was frozen at, and how the room split on it.</p>
</div>
<div class=card id=pscard hidden>
  <h2>The survivor run</h2>
  <div id=psbody></div>
  <p class=note>A week joins the run once every game in it has kicked off,
  which is later than the pick&rsquo;em card: survivor picks lock game by
  game, so a week is still being played after its opener.</p>
</div>
{PICKEM_NOSCRIPT}"""

PICKEM_ACCOUNT_BODY = f"""
{PICKEM_LIVE_REGIONS}
<div class=card id=signin hidden>
  <h2>Sign in</h2>
  <p class=note>We ask your provider for one thing: that you are you. Not your
  email address, not your name, not your picture. What becomes public is the
  display name you choose and your record.
  <a href="/privacy">What we store</a>.</p>
  <!-- Every provider worker/src/oauth.js knows how to talk to, in the order
       it lists them. app.js asks /api/auth/providers and REMOVES the ones this
       deploy has no credentials for, so turning a provider on is
       `wrangler secret put` and nothing else — no edit here, no deploy, and no
       second list of names to drift out of step with the Worker's REGISTRY.

       Kept in the markup rather than built in script so a reader with no
       JavaScript still sees a way in. The cost is that such a reader may click
       a provider that is dark and get an error page; the alternative is that
       they see no sign-in at all, which is worse. -->
  <p class=pk-signins>
    <a class=wbtn data-provider=google href="/api/auth/login/google?return_to=/pools/pickem/">Continue with Google</a>
    <a class=wbtn data-provider=microsoft href="/api/auth/login/microsoft?return_to=/pools/pickem/">Continue with Microsoft</a>
    <a class=wbtn data-provider=github href="/api/auth/login/github?return_to=/pools/pickem/">Continue with GitHub</a>
    <a class=wbtn data-provider=amazon href="/api/auth/login/amazon?return_to=/pools/pickem/">Continue with Amazon</a>
  </p>
  <p class=note>Signing in sets one cookie. Nothing else.</p>
</div>
<div class=card id=welcome hidden>
  <h2>Two things before you can pick</h2>
  <ol class=pk-steps>
    <li><b>Choose a display name.</b> It is what everyone sees beside your
    record, and it has to be one nobody else has taken.</li>
    <li><b>Tell us who you follow.</b> Optional, and only used to pick out
    your own rows on your own screen.</li>
  </ol>
</div>
<div class=card id=named hidden>
  <h2>Display name</h2>
  <form id=nameform novalidate>
    <label for=dname>Display name</label>
    <input id=dname name=name type=text maxlength=20 required autocomplete=off
           spellcheck=false aria-describedby="dnamehelp dnameerr">
    <p id=dnamehelp class=note>2&ndash;20 characters. <b>This is public</b> &mdash;
    it is what everyone sees beside your record on The Board.</p>
    <p id=dnameerr class=pk-fielderr role=alert hidden></p>
    <button type=submit class=wbtn>Save name</button>
  </form>
</div>
<div class=card id=teamcard hidden>
  <h2>Your team</h2>
  <form id=teamform>
    <fieldset id=teampick class=pk-teamgrid>
      <legend>Who do you follow?</legend>
    </fieldset>
    <p class=note><b>This is public</b> &mdash; your team's mark appears
    beside your name on The Board, which is half the fun of reading it. It is
    not a pick and it does not affect scoring. Saved as soon as you choose
    one; you can change it whenever you like.</p>
    <noscript><button type=submit class=wbtn>Save team</button></noscript>
  </form>
  <p class=pk-onward id=onward hidden><a href="/pools/pickem/">Go to the slate
    &rarr;</a></p>
</div>
<div class=card id=acctinfo hidden>
  <h2>Signed in</h2>
  <div id=acctbody></div>
</div>
{PICKEM_NOSCRIPT}"""

PICKEM_RULES = """
<div class=card>
<h2>How it works</h2>
<p>Every game involving a Big 12 team is on the slate. Pick a side against the
spread. The whole week locks at the first kickoff, and what you picked becomes
public then — not before.</p>
<h3>The line does not move</h3>
<p>The spread is taken from the market when the week is published and written
down. Everyone plays the same number, and it is the number you are scored
against even if the market moves ten points afterwards. It is rounded to the
nearest half point, because a cross-book average sitting on an arbitrary tenth
is not a line anybody could have bet.</p>
<h3>Push</h3>
<p>Land exactly on the number and it is a push: not a win, not a loss, and
counted in neither half of your percentage. Whole-number lines are the only
ones that can do this. Over the 2025 season five of 120 games would have
pushed.</p>
<h3>Games you cannot pick</h3>
<p>A game with no posted line is shown and grayed out. So is one whose kickoff
has not been announced — the lock is the first kickoff, and a time nobody has
set cannot be part of that. If a line appears before the lock, the game opens
up.</p>
<h3>A game that is not played</h3>
<p>Cancelled or abandoned, it is void for everyone: no win, no loss, out of the
percentage entirely. A voided opener does not reopen a week that has already
locked.</p>
<h3>Weeks</h3>
<p>A pick'em week is a weekend, Tuesday to Monday. It is not the week number on
the tiebreaker or schedule pages: those follow the data provider, whose 2025
&ldquo;week&nbsp;1&rdquo; ran nine days and eighteen games. Opening week is the
one genuine exception here too, running Thursday to Labor Day.</p>
<h3>The board</h3>
<p>Ranked by wins, then by percentage. A new account is hidden from the public
board until it has completed one scored week &mdash; long enough that a
throwaway account is not worth making, short enough that a real player waits
once.</p>
<h3>The grid</h3>
<p>Where &ldquo;becomes public then&rdquo; actually happens: every card in the
week, side by side, a player to a row and a game to a column. It carries the
same weeks the board does and the same people: an account still waiting out
its first scored week is on neither. A week appears the moment it locks,
which is also the moment nobody can still be picking in it.</p>
<h3>The chalk</h3>
<p>The bottom row of the board, and <b>not a player</b>. It is what you would
have scored by taking the favorite in every single game, every week, without
thinking about any of them. It has nothing to do with what anybody picked.</p>
<p>It is there because finishing above the field only tells you the field had
a bad week. Finishing above the chalk means your picks knew something the
spread did not, which is the only version of this that is hard. Games with no
favorite &mdash; a line of exactly zero &mdash; are skipped, because there is
nothing for it to take.</p>
<h3>The room</h3>
<p>The other bottom row, and also not a player. It is the side <em>most people
took</em> on every game, scored as if one person had made all of those picks.
Where the chalk asks whether you beat the market, the room asks whether you
beat everybody else put together &mdash; which is a real question, because a
crowd is often better than the average person in it and occasionally much
worse.</p>
<p>Every card counts toward it, exactly as they count toward the split shown
on each game, so you can add up what you can see and arrive at this row. A game
where the picks land <b>exactly even</b> is left out: the room genuinely had no
opinion, and inventing one for it would just make this a worse copy of the
chalk.</p>
<h3>Signing in</h3>
<p>Google or GitHub, and we ask them for one thing: that you are you. No email
address, no name, no picture. What is public is the display name you choose and
your record. <a href="/privacy">What we store</a>.</p>
</div>"""


PICKEM_SOON_CSS = """
  .soonhero { text-align:center; padding:6px 0 2px }
  .soonkick { display:inline-block; font-size:var(--t-meta); letter-spacing:.08em;
    text-transform:uppercase; color:var(--accent); font-weight:700;
    border:1px solid var(--accent); border-radius:999px; padding:4px 13px }
  /* The section's own h2 is a small uppercase gray label, which is right for
     a card heading and wrong for the one line this page exists to say. */
  .soonhero h2 { font-size:clamp(25px,4.2vw,38px); line-height:1.14;
    margin:14px auto 10px; max-width:20ch; letter-spacing:-.01em;
    text-transform:none; color:var(--ink); font-weight:800 }
  .soonhero p { max-width:56ch; margin:0 auto; font-size:var(--t-body);
    color:var(--dim) }
  .soonwhen { margin-top:18px; font-size:var(--t-copy) }
  .soonwhen b { color:var(--ink) }
  .soonshot { margin:0; border:1px solid var(--line); border-radius:10px;
    overflow:hidden; background:var(--panel) }
  /* max-width, not width. The slate shot is 1008 wide and fills; the chart
     is 500 and would have been stretched to double its size, which on a 2x
     asset is exactly the point at which it stops being sharp. */
  .soonshot img { display:block; max-width:100%; height:auto; margin:0 auto }
  /* Above the fold on a phone, so it must not be lazy — but the tag is
     written once for all three, and the first is the one that matters. */
  .soonshot:first-child img { background:var(--bg) }
  .soonshot figcaption { padding:10px 14px; font-size:var(--t-row);
    color:var(--dim); border-top:1px solid var(--line) }
  .soonshot figcaption b { color:var(--ink); font-weight:600 }
  .soonrow { display:grid; gap:14px; margin:16px 0 }
  .soonwhat { display:grid; gap:14px; margin-top:4px;
    grid-template-columns:repeat(auto-fit,minmax(230px,1fr)) }
  .soonwhat h3 { font-size:var(--t-copy); margin:0 0 5px }
  .soonwhat p { margin:0; font-size:var(--t-label); color:var(--dim) }
  .soonfoot { text-align:center; color:var(--dim); font-size:var(--t-label);
    margin:22px 0 2px }
"""


# The survivor pool's one page. A shell like every pick'em body above: the
# picker, the run and the pool all arrive from /api/*, and what is baked in
# is only what is true for everybody. The rules live in the markup at the
# bottom of the page — they are static text, and a reader with no JavaScript
# should still come away knowing what the game is.
SURVIVOR_BODY = """
<div class="card" id=svlock hidden>
  <p class=pk-lockline>Week <span id=svweek></span> locks
    <time id=lockat datetime=""></time>
    <span class=pk-cd aria-hidden=true>&nbsp;&middot;&nbsp;<span id=cd></span></span>
    <span id=cdsr class=sr-only aria-live=polite></span>
  </p>
  <p class=pk-slatecount id=svstanding></p>
</div>

<div class="card pk-handicap" id=svhandicap hidden></div>

<p class=pk-signedout id=svsignedout hidden><a href="/pools/account.html">Sign
in</a> to play the survivor pool. The rules are one sentence: one team a week
to win its game outright, no team twice, and a loss or a forgotten week is the
end of your run.</p>
<p class=pk-signedout id=svneedsname hidden><a href="/pools/account.html">Choose
a display name</a> before picking &mdash; a run with nobody's name on it
cannot go on the board.</p>

<!-- Your run first. It is the context for the decision below it — which teams
     are gone and how the season has gone — and reading it after making the
     pick is reading it too late. -->
<div class=card id=svusedcard hidden>
  <h2>Your run</h2>
  <!-- How it ended, above the weeks rather than below them. A run that is
       over is the first thing to know about a run, and the list alone could
       not say it: a run killed by a missed week has no row for that week. -->
  <p id=svrunend class=pk-svend hidden></p>
  <ul class=pk-svrun id=svused></ul>
</div>

<!-- The week and the roster side by side, because they are one decision: what
     is on offer, and what you still hold to spend on it. They stack on a
     phone, roster underneath, which is the order you read them in anyway. -->
<div class="pk-duo pk-duo-pick">
  <div class=card>
    <!-- The same header shape the card page uses: the heading, and beside it
         the season made browsable — the open week plus every later one as a
         look-ahead. Hidden until app.js has more than one week to offer. -->
    <div class=pk-boardhead>
      <!-- The title flips with the mode: "This week's pick" for the live
           week, "Week N, before it opens" on a look-ahead — the same words
           the pick'em's preview card uses, so the two games read as one
           feature. app.js owns the text. -->
      <h2 id=svcardtitle>This week's pick</h2>
      <label class=pk-wksel hidden>Week
        <select id=svwk aria-label="Which week to look at"></select></label>
    </div>
    <!-- Who is in this pool: distinct people with at least one survivor
         pick this season, entry being your first pick. initCounts fills it,
         past the same threshold the hub uses. Inside the card with the live
         regions, because nothing on this site floats on the page
         background. -->
    <p class=note id=svplayers hidden></p>
    <p id=savestate class=pk-savestate role=status aria-live=polite aria-atomic=true></p>
    <p id=alertstate class=pk-alertstate role=alert></p>
    <p class=note id=svnote>Loading&hellip;</p>
    <form id=svform>
      <div id=svslate class=pk-slate></div>
    </form>
  </div>

  <div class=card id=svrostercard hidden>
    <h2>Available teams</h2>
    <p class=note id=svrosternote></p>
    <ul class=pk-roster id=svroster></ul>
  </div>
</div>

<!-- THE POOL TABLE USED TO BE HERE and is deliberately gone. It is the same
     #svboard the Pool page renders, and keeping two copies meant two callers
     of one renderer with different data behind them: this page passed the
     whole pool, that page passes the ranked subset, and both printed "N of M
     runs still alive" in identical words — so the site appeared to contradict
     itself, "1 still alive" above "0 of 10 runs still alive".
     The Pool page does this properly, with the standings, the graveyard and
     the unranked group, and the subnav reaches it in one click. What survives
     here is the one number worth having beside the picker — how many are left
     — and the rules, which belong next to the thing they govern. -->
<div class=card>
  <h2>How it works</h2>
  <p class=note id=svalive></p>
  <p class=note>One team a week, picked to win the game &mdash; the spread
  plays no part. A team can be used once a season; a canceled game hands it
  back. Lose, or let a week lock without a pick, and your run is over. Rank
  is wins, with the living above the dead on a tie. You can join any week:
  the weeks before your first pick simply never happened for you.</p>
  <p class=note><a href="pool.html">The Pool &rarr;</a> has the full
  standings, what went wrong, and the runs playing outside the leaderboard.</p>
</div>

<noscript><p class=note><b>The picker needs JavaScript.</b> The rules are in
the card above, and the pool stands as
<a href="/api/survivor/board">JSON</a>.</p></noscript>"""


# The pool as its own page, because a leaderboard buried under a picker is a
# leaderboard nobody reads — and because the standings are the thing a person
# who is NOT playing wants to look at. The picker keeps a short version; this
# is the full one, with the graveyard.
BRACKET_BODY = """
<div class=card id=bkcard>
  <h2>Your bracket</h2>
  <p class=pk-lockline>Locks at the first tip in Kansas City &mdash;
    <time id=bklock datetime=""></time>
    <span id=bkcd class=pk-cd aria-hidden=true></span></p>
  <p class=pk-signedout id=bksignedout hidden><a href="/pools/account.html">Sign
    in</a> to fill in a bracket.</p>
  <p class=note id=bkstatus role=status aria-live=polite></p>
  <div id=bkgrid class=bk-grid></div>
  <p class=note>Pick a winner in each game and the next round fills in from
  your picks. Change a pick and anything that depended on it clears. Saved as
  you go, and yours to change until the first tip.</p>
</div>
<div class=card id=bkboardcard>
  <h2>The board</h2>
  <div id=bkboard><p class=dim>Loading&hellip;</p></div>
</div>
"""

BRACKET_RULES = """
<div class=card>
  <h2>How the bracket challenge works</h2>
  <p>Once the regular season is over and the conference has its sixteen
  seeds, pick a winner in every game of the Big 12 tournament in Kansas City:
  fifteen games, from the first round to the final. Every pick has to be a
  team that can actually be in that game, so the bracket fills in from your
  own earlier picks.</p>
  <p>Brackets lock at the first tip of the first round. After that nothing
  can be changed, and every bracket is published on the board.</p>
  <h3>Scoring</h3>
  <ul>
    <li>First round: 1 point a game (four games)</li>
    <li>Second round: 2 points a game (four games)</li>
    <li>Quarterfinals: 4 points a game (four games)</li>
    <li>Semifinals: 8 points a game (two games)</li>
    <li>Final: 16 points</li>
  </ul>
  <p>A perfect bracket is 60. The board also shows what each bracket can
  still reach: the points of every game not yet played whose picked winner is
  still alive. Ties share a rank.</p>
  <p>Men's and women's are separate brackets with separate boards, one
  account for both.</p>
</div>
"""

SURVIVOR_POOL_BODY = """
<div class=card id=svsumcard hidden>
  <h2>Where it stands</h2>
  <div id=svsummary></div>
</div>

<div class=card>
  <h2>The Pool</h2>
  <p class=note id=svboardnote>Loading&hellip;</p>
  <div class=table-wrap><div class=table-scroll>
    <table id=svboard></table>
  </div></div>
  <p class=note>Everyone alive is above everyone who is out, and wins order
  each group &mdash; the last one standing wins a survivor pool, so a run that
  ended does not sit above one that has not. A run that ended shows the week it
  ended and the team that ended it. <a href="rules.html">The rules</a> explain
  the handicap that lets people join all season.</p>
</div>

<div class=card id=svlatecard hidden>
  <h2>Playing, not ranked</h2>
  <p class=note id=svlatenote></p>
  <div class=table-wrap><div class=table-scroll>
    <table id=svlate></table>
  </div></div>
</div>

<div class=card id=svgravecard hidden>
  <h2>What went wrong</h2>
  <p class=note>The teams that ended a run, and how many they took with
  them. A survivor pool is decided by these far more than by the wins.</p>
  <div id=svgrave></div>
</div>

<noscript><p class=note><b>This page needs JavaScript.</b> The pool stands as
<a href="/api/survivor/board">JSON</a>, and
<a href="rules.html">the rules are here</a>.</p></noscript>"""


SURVIVOR_RULES = """
<div class=card>
<h2>How it works</h2>
<p>Pick <b>one</b> team a week to <b>win its game outright</b>. Not to cover a
spread &mdash; to win. Get it right and you are through to next week. Get it
wrong and your run is over for the season.</p>
<p>The catch, and the whole game: <b>you may use a team once</b>. Spending
Texas Tech in September is a week you cannot spend them in November.</p>

<h3>Big 12 teams only</h3>
<p>The card shows every game a Big 12 team plays, opponent and all &mdash; but
the team you pick has to be <b>one of the sixteen</b>. The visitors are there
so you can see who your team is up against, not to be spent.</p>
<p>The reason is the only reason that matters here: a pick has to cost you
something. Spending BYU costs you BYU for the eleven other weeks they play.
Spending a non-conference visitor costs nothing, because they play a Big 12
team once all season and never appear again. Left open, the whole pool would
be survived on borrowed opponents, and nobody's roster would ever run
thin.</p>

<h3>The spread plays no part</h3>
<p>It is shown beside each game, because it is the best one-number guess at
who wins and by how much, and you would want to know. It has nothing to do
with whether your pick survives. A three-point favorite that wins by four is
exactly as good as a thirty-point favorite that wins by four &mdash; one of
those covered and one did not, and the pool does not care which.</p>

<h3>A team is used once a season</h3>
<p>Once a week locks with your pick on it, that team is spent whether it won
or lost. The one exception is a game that is never played: a canceled or
abandoned game is void, and a voided week hands the team back for you to use
again.</p>

<h3>Missing a week ends your run</h3>
<p>Once you have made your first pick you are in, and every week after that
needs one. A week that locks with no pick from you is the same as a loss.
There is no submit button &mdash; a pick saves the moment you choose it &mdash;
but there is no reminder either, so the week the slate locks while you are
away is the week it ends.</p>

<h3>You can join whenever you like</h3>
<p>Weeks before your first pick did not happen for you &mdash; there is no
catching up to do and nothing counted against you before you arrived. Two
things follow from joining late, and both are knowable before you sign up.</p>

<h3>Join late and the chalk is already spent</h3>
<p>A survivor pool gets hard in November for one reason: everyone burned the
safe teams in September. Somebody walking in at week six with a completely
fresh roster would not be playing the same game as the people who have been
picking around five spent teams since August.</p>
<p>So <b>you arrive having already spent the biggest favorite of every week
you missed</b>. Join at week six and the week one through five chalk is gone
from your board &mdash; the same teams the careful players spent first. If two
weeks shared a favorite, the second week costs you the next biggest instead,
so the handicap is always exactly one team per week missed.</p>
<p>It is worked out from the posted lines, which are frozen when the slate is
published and never change afterwards. That means you can see the exact price
before you join, and nobody can argue about it later.</p>

<h3>To play for the season, be in by week {RANKED_BY}</h3>
<p>Entry never closes, but the leaderboard does. Almost everybody is out by
December, so without a cutoff one person could join in the last week, win once,
be the only run still alive, and take the season on a single pick.</p>
<p>Enter by week {RANKED_BY} and you are on the leaderboard.
Enter after it and you play the same game under the same handicap, and the pool
shows your run &mdash; you are just not in the running for the season. Joining
in November is for the run, not the title.</p>
<p>This is about when you <b>entered</b>, not how long you lasted. Somebody who
started in August and lost in week two played the season and stays on the
board, at the bottom of it.</p>

<h3>A game with no line cannot be picked</h3>
<p>Same rule as the pick'em, for a plumbing reason worth stating: only games
with a posted line are graded, and a pick that can never be graded is a player
who can never be eliminated. If it is on the card, it is pickable.</p>

<h3>The lock</h3>
<p>The whole week locks at the first kickoff, exactly as the pick'em does
&mdash; not at each game's own start. One clock for the week, so nobody picks
on Saturday night knowing what happened at noon.</p>

<h3>Ranking</h3>
<p><b>Everyone still alive is above everyone who is out</b>, however deep the
ended runs went. That is what a survivor pool is: the last one standing wins
it. Wins order each group, so the longest live run leads the living and the
longest ended run leads the dead.</p>
<p>A run that ended keeps its wins &mdash; getting six weeks deep and losing is
a better season than getting two weeks deep and losing, and the board says
so.</p>

<h3>What is public</h3>
<p>The same as the pick'em: your display name, your record, and after a week
locks, the team you picked. Nothing before the lock &mdash; the pool cannot
show you what everyone else is on while you can still change your mind.
<a href="/privacy">Here is everything we store</a>.</p>
</div>"""
SURVIVOR_RULES = SURVIVOR_RULES.replace("{RANKED_BY}",
                                        str(SURVIVOR_RANKED_BY))


def season_opener(games):
    """The first kickoff of the season, for the teaser to name a date.

    Read out of the schedule rather than typed in, because a hardcoded date
    on a "coming soon" page is a promise that rots on its own.
    """
    live = [g for g in games
            if g.get("start") and not g.get("start_tbd")]
    if not live:
        return None
    first = min(live, key=lambda g: g["start"])
    try:
        t = datetime.datetime.fromisoformat(
            first["start"].replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.astimezone(datetime.timezone.utc)


def write_hub(year, games, lines, sims_race, lev_top=None):
    """The numbers the hand-written hub puts in its hero and on its cards.

    index.html is not generated — it is hand-written at the repo root and has
    been since before there was a build — and the argument for keeping it that
    way is that it is the one page with no data on it. That stopped being
    true the moment it was asked to show some.

    So the page stays hand-written and the FACTS come from here, filled into
    {{HUB_*}} tokens by tools/assemble.sh in exactly the way {{BUILD_STAMP}}
    already is. The markup where a person edits it, the numbers where the data
    is; neither has to know much about the other.

    Every value is derived from committed data, never from the clock. "The
    next game" is the first one with no result, not the first one after now —
    which is what keeps two assembles a minute apart byte-identical, and is
    the property tools/verify-deterministic.sh exists to hold. The one
    time-dependent thing on the page, the countdown, is computed in the
    browser from an ISO instant this writes down.
    """
    live = [g for g in games if g.get("start") and not g.get("start_tbd")]
    nxt = None
    for g in sorted(live, key=lambda x: (x["start"], x["id"])):
        if not g.get("completed"):
            nxt = g
            break

    hub = {"season": year}
    if nxt:
        sp = (lines.get(str(nxt["id"])) or {}).get("spread")
        hub["next"] = {
            "home": nxt["home"], "away": nxt["away"],
            "kickoff": nxt["start"],
            "tbd": bool(nxt.get("start_tbd")),
            # The home number, same convention as everywhere else: negative
            # means the home side is giving points. Rounded to the half at
            # which a line is actually quoted.
            "spread": (round(float(sp) * 2) / 2) if sp is not None else None,
            "neutral": bool(nxt.get("neutral_site")),
        }

    # Preseason there are no standings to project from, so the two most likely
    # to reach the title game IS the projection — it is what the simulator
    # says, and it is the same p_ccg the tracker prints on every team row.
    ranked = sorted(((t, (v or {}).get("p_ccg") or 0)
                     for t, v in (sims_race or {}).items()),
                    key=lambda x: (-x[1], x[0]))
    if len(ranked) >= 2 and ranked[0][1] > 0:
        hub["ccg"] = [{"team": t, "p": p} for t, p in ranked[:2]]

    final = title_game(games)
    if final:
        won = rules.winner(final)
        hub["champion"] = {
            "team": won,
            "over": final["away"] if won == final["home"] else final["home"],
            "score": sorted((final["home_points"], final["away_points"]),
                            reverse=True),
            "date": game_date(final),
        }

    hub["counts"] = {
        "teams": len(load_teams() or {}),
        "games": len(games),
        "scheduled": len(live),
    }

    # The attendance figures the hub card prints. Derived here rather than
    # typed into index.html, because they were typed in once and immediately
    # disagreed with the generated facts on the same page — the card counted
    # every row in the CSV and the fact counted the rows that carry a figure.
    # One definition, used by both: a home game this tracker has a crowd for.
    att = facts_mod.attendance_totals()
    if att:
        hub["attendance"] = att
    # No timestamp in it, so an unchanged season rewrites nothing at all.
    # The week's biggest game, drawn with the same component the section
    # pages use. Rendered here rather than in assemble.sh because the fork
    # needs team marks and team colours, and this is the only side that has
    # them — the shell script gets finished HTML and substitutes it.
    if lev_top and lev_top.get("pair") and len(lev_top["pair"]) == 2:
        # Read back through load_ratings, so `regressed` here means what it
        # means to the simulation — the flag regress_stale actually set, not
        # a second guess at staleness from the raw file.
        systems_ = load_ratings(year).get("systems", {})
        g = {"home": lev_top["home"], "away": lev_top["away"],
             "start": lev_top.get("start"), "neutral_site": False}
        lev = {"pair": {t: tuple(v) for t, v in lev_top["pair"].items()}}
        sims = {t: {"p_ccg": (v or {}).get("p_ccg")}
                for t, v in (sims_race or {}).items()}
        was, globals()["BASE"] = BASE, "/season/"
        try:
            fork = fork_block(g, lev, sims, load_teams())
        finally:
            globals()["BASE"] = was
        hub["spotlight"] = {
            "away": lev_top["away"], "home": lev_top["home"],
            "when": next((game_date(x) for x in games
                          if x["home"] == lev_top["home"]
                          and x["away"] == lev_top["away"]
                          and x.get("start") == lev_top.get("start")),
                         pretty_date(lev_top.get("start"))),
            "week": lev_top.get("week"),
            "total": round((lev_top.get("total") or 0) * 100),
            # WHERE THE ARROWS POINT FROM. Every cell in the fork prints a
            # move from today, and on the race page today is the list of
            # sixteen numbers sitting beside it. The hub has no such list —
            # its only probabilities are the top two in the hero, which are
            # rarely the two teams playing — so on the front page each arrow
            # was a delta from a figure that appeared nowhere on the page.
            "now": {t: round((sims.get(t) or {}).get("p_ccg") or 0.0, 4)
                    for t in (lev_top["home"], lev_top["away"])},
            # HOW MUCH OF THE ENSEMBLE IS THIS SEASON'S. In August most
            # systems have not published yet and load_ratings regresses last
            # year's finals toward the mean rather than trusting them — which
            # is the right handling and invisible from the front page, where
            # "an ensemble of four public rating models" reads as four
            # opinions about the 2026 teams. Counted rather than described,
            # so the sentence stops apologising on its own once they publish.
            "models": {"total": len(systems_), "stale": sum(
                1 for s in systems_.values() if s.get("regressed"))},
            "html": fork,
        }

    write_if_unchanged_skip(os.path.join(SITE, "hub.json"),
                            json.dumps(hub, indent=1, sort_keys=True))
    print(f"built hub numbers -> {SITE}/hub.json")


POOLS_HOME_BODY = """
<!-- One 2x2 grid, games on top: the games are what the page is FOR, so they
     get the first row; the account explainer and the invitation are the
     supporting act. Source order is the layout — grid auto-placement fills
     row one then row two — and it is also the reading order a screen reader
     and a phone (where the grid stacks) walk. -->
<div class=poolgrid>
  <a class="card poolcard" href="pickem/">
    <h2>Pickem</h2>
    <p>Pick <b>every</b> Big 12 game against the spread. One line for
    everyone, frozen when the week is published and never moved again. The
    whole slate locks at the first kickoff.</p>
    <p class=note>Scored week by week against the field, the chalk and the
    room.</p>
  </a>
  <a class="card poolcard" href="survivor/">
    <h2>Survivor</h2>
    <p>Pick <b>one</b> team a week to win, and never the same team twice. Get
    it wrong and you are out. The hard part is not this week &mdash; it is
    which teams you have left in November.</p>
    <p class=note>One pick, one life, the whole season.</p>
  </a>
  <div class=card>
    <h2>Two games, one account</h2>
    <p class=note><b>Play either one, or both.</b> They are separate games and
    neither needs the other &mdash; signing in gets you into whichever you
    want, whenever you want, and skipping one costs you nothing in the other.
    One display name, the same team beside it, one set of rules about what is
    public and when.</p>
    <!-- Filled by initCounts once enough people have signed up for the number
         to be an argument rather than an admission; same rule as the hub. -->
    <p class=note id=poolusers hidden></p>
  </div>
  <!-- Hidden until app.js reveals it. A button that needs JavaScript should
       not sit on a page whose JavaScript did not run — there is no invite
       code and no league to create, so with the script off the address bar is
       already the whole feature and a dead button would only be in the way.
       While it is hidden the account card holds the second row alone, which
       reads fine and lasts only as long as the script takes. -->
  <div class=card id=sharecard hidden>
    <h2>Bring somebody</h2>
    <p class=note>Everybody plays in the same pool. There is no league to make
    and no roster to keep &mdash; the link is the whole invitation.</p>
    <p><button class=wbtn type=button id=sharebtn>Share the pool</button>
    <span class=note id=sharemsg role=status aria-live=polite></span></p>
  </div>
</div>
"""

POOLS_HOME_CSS = """
  /* Two columns, declared — not auto-fit, which at page width happily laid
     all four cards in one row and made the games a quarter each. */
  .poolgrid { display:grid; gap:14px; grid-template-columns:1fr }
  @media (min-width: 720px) {
    .poolgrid { grid-template-columns:repeat(2, minmax(0, 1fr)) }
  }
  .poolcard { display:block; text-decoration:none; color:inherit }
  .poolcard h2 { color:var(--accent) }
  .poolcard:hover { border-color:var(--accent) }
  .poolcard p { margin:0 0 8px }
  .poolcard p:last-child { margin:0 }
"""


def build_pools_home(year):
    """The roof over the two games.

    It exists because /pools/ has to be somewhere real: it is in the nav, it
    is in the sitemap, and it is where a redirect from the old flat /pickem/
    would otherwise dead-end. What it says is the one thing neither game can
    say for itself — that they share an account.
    """
    global BASE
    prev, BASE = BASE, "../season/"
    os.makedirs(POOLS_SITE, exist_ok=True)
    head = (f'<link rel=stylesheet href="{asset_v("styles.css", POOLS_SITE)}">'
            f'<style>{POOLS_HOME_CSS}</style>'
            f'<script defer src="{asset_v("app.js", POOLS_SITE)}"></script>')
    html = build_subpage("Pools", "pools", POOLS_HOME_BODY, year, "",
                         canon="https://big12ology.com/pools/",
                         desc="Two season-long Big 12 games, one account: a "
                              "pick'em against the spread and a survivor "
                              "pool.",
                         head=head, section="pools", page="",
                         subnavon=False)
    with open(os.path.join(POOLS_SITE, "index.html"), "w") as f:
        f.write(html)
    BASE = prev
    print(f"built pools home -> {POOLS_SITE}/index.html")


def build_pools_preview(year, games):
    """The rest of the season, for looking at.

    Every week still holding an unplayed game gets a look-ahead file at
    /pools/preview/week-NN.json — the exact shape /api/slate serves, built
    from committed games and lines (no fetch; see the CFBD budget note in
    pages.yml) — and /pools/preview.json indexes them. app.js offers them
    behind a week selector with every control disabled: a published week is
    the API's to serve, an unpublished one is informational, and before the
    first publish that is the whole section. The lines in these files are
    today's market, not the frozen ones; the pages mark them ~ and say so,
    and preview: true is what the client keys the whole treatment off.

    survivor_weeks is the index filtered the way the Worker refuses
    non-weeks: fewer than two pickable conference teams is not a contest
    (MIN_SURVIVOR_TEAMS in worker/src/handicap.js). Week 0's lone Big 12
    game is why survivor's list starts a week after the pick'em's.
    """
    lines = load_lines(year)
    by_id = {g["id"]: g for g in games}
    outdir = os.path.join(POOLS_SITE, "preview")
    # From nothing every time. The directory is tracked, so a week that has been
    # played kept the file from its last build, and a preview of games long
    # since decided went on deploying beside an index that no longer named it.
    shutil.rmtree(outdir, ignore_errors=True)
    os.makedirs(outdir)

    pending = sorted({w for g in games
                      if not g.get("completed")
                      and (w := pickem_mod.week_of(g, year)) is not None})
    weeks, sv_weeks = [], []
    for wk in pending:
        s = pickem_mod.build_slate(year, games, lines, wk)
        if not s or not s["games"]:
            continue
        # Every row can point at its page on the schedule: the preview is a
        # shop window, and the game pages are the aisles.
        for e in s["games"]:
            g = by_id.get(e["game_id"])
            if g:
                e["preview"] = "/schedule/game/" + game_slug(g)
        s["preview"] = True
        with open(os.path.join(outdir, f"week-{wk:02d}.json"), "w") as f:
            json.dump(s, f, indent=1, sort_keys=True)
        weeks.append(wk)
        # Prospective, so no line condition: an August look at Week 9 has no
        # market yet, but the week will have one by the time it publishes,
        # and what decides whether survivor runs is who is playing.
        teams = set()
        for e in s["games"]:
            if e.get("b12") in ("home", "both"):
                teams.add(e["home"])
            if e.get("b12") in ("away", "both"):
                teams.add(e["away"])
        if len(teams) >= 2:
            sv_weeks.append(wk)
    with open(os.path.join(POOLS_SITE, "preview.json"), "w") as f:
        json.dump({"weeks": weeks, "survivor_weeks": sv_weeks},
                  f, indent=1, sort_keys=True)
    print(f"built pools preview -> weeks {weeks[:1]}..{weeks[-1:]}"
          f" ({len(weeks)} pickem, {len(sv_weeks)} survivor)")


def build_pools_soon(year, games):
    """The page that stands at /pickem/ until the real thing is switched on.

    It is generated, not hand-written, for the same reasons the rest of the
    section is: one chrome, one footer, the cache-busting, and a place in the
    required-file manifest. And the screenshots are real — captured from the
    running build against a real slate, real scoring and a real chart — which
    is the entire argument the page is making. Mock-ups on a coming-soon page
    are how a coming-soon page stops being believed.
    """
    global BASE
    prev, BASE = BASE, "../season/"
    os.makedirs(POOLS_SITE, exist_ok=True)

    # Two dates, and they are not the same one. The doors open two weeks
    # before there is anything to pick, which is deliberate: an account and a
    # display name are the two things nobody wants to be doing at 4:55 on the
    # Thursday the first slate locks.
    # The eyebrow carries the opening date, so this sentence carries the other
    # one. It deliberately does not say "week one": the pool numbers a week
    # zero, and the first kickoff of the season is in it.
    opener = season_opener(games)
    when = (f"Sign in from <b>{POOLS_OPEN.strftime('%A, %B %-d')}</b>. The "
            f"first slate locks with the season opener, <b>"
            f"{opener.strftime('%A, %B %-d')}</b>." if opener else
            f"Sign in from <b>{POOLS_OPEN.strftime('%A, %B %-d')}</b>.")

    # Real screenshots of the running build, at their real dimensions, so the
    # browser reserves the right space and nothing jumps as they load.
    #
    # MEASURED from the files, not typed in beside them. They were typed in,
    # and the day the chart was re-cropped from 444 to 421 only the slate's
    # number got updated — leaving the page reserving 23px it did not need and
    # jumping when the image landed, which is the exact failure these
    # attributes exist to prevent. A number that describes a file should be
    # read off the file.
    shots = [
        ("slate", "The Slate",
         "Every Big 12 game, one frozen line, and a clock. Pick a side and it "
         "saves as you go &mdash; there is no submit button to forget."),
        ("chart", "Week by week",
         "Your season against the shape of the field, drawn in your team's "
         "colors. <b>The chalk</b> is what taking every favorite would have "
         "scored, and it is harder to beat than it sounds."),
        ("room", "The room",
         "What everybody else picked, on every game, scored as if one person "
         "had made all of it. Beating the field is one thing; beating the "
         "field put together is another."),
    ]
    figs = []
    for k, t, c in shots:
        wh = png_size(os.path.join(POOLS_SITE, "shots", f"{k}.png"))
        if not wh:
            print(f"::warning::shots/{k}.png missing; teaser figure skipped")
            continue
        # Shot at 2x for retina, presented at half that.
        w, h = wh[0] // 2, wh[1] // 2
        figs.append(
            f'<figure class=soonshot><img src="shots/{k}.png" width={w} '
            f'height={h} loading="lazy" decoding="async" '
            f'alt="{esc(t)}, from the pick&rsquo;em under construction.">'
            f'<figcaption><b>{t}.</b> {c}</figcaption></figure>')
    figs = "".join(figs)

    body = f"""
<div class=card>
  <div class=soonhero>
    <span class=soonkick>Opens {POOLS_OPEN.strftime('%B %-d')}</span>
    <h2>Pick every Big 12 game against the spread.</h2>
    <p>One line for everyone, frozen the moment the week is published. The
    whole slate locks at the first kickoff, and what you picked becomes public
    then &mdash; not before.</p>
    <p class=soonwhen>{when}</p>
  </div>
</div>

<div class=soonrow>{figs}</div>

<div class=card>
  <h2>What makes it different</h2>
  <div class=soonwhat>
    <div>
      <h3>The line never moves</h3>
      <p>Taken from the market when the week goes up and written down.
      Everyone plays the same number, whatever the market does afterwards.</p>
    </div>
    <div>
      <h3>A push is a push</h3>
      <p>Land exactly on the number and it counts as neither a win nor a
      loss, and it stays out of your percentage entirely.</p>
    </div>
    <div>
      <h3>Two benchmarks, not just a rank</h3>
      <p>Beating the field only means the field had a bad week. The board
      also shows the chalk and the room, which are harder.</p>
    </div>
  </div>
</div>

<p class=soonfoot>No account needed to look. When it opens, signing in asks
your provider for one thing &mdash; that you are you. No email address, no
name, no picture. <a href="/privacy">What we store</a>.</p>
"""

    html = build_subpage("Pools", "pools", body, year, "",
                         canon="https://big12ology.com/pools/",
                         desc="A weekly Big 12 pick'em against the spread, "
                              "coming soon: one frozen line for everyone, and "
                              "a board that shows the chalk and the crowd.",
                         head=f"<style>{PICKEM_SOON_CSS}</style>",
                         section="pools", page="", subnavon=False)
    with open(os.path.join(POOLS_SITE, "soon.html"), "w") as f:
        f.write(html)
    BASE = prev
    print(f"built pools teaser -> {POOLS_SITE}/soon.html")


def build_pickem(year):
    """The five pick'em shells.

    Nothing here knows a score, a spread or a player. The body of each page is
    an empty target that pickem/app.js fills from /api/*, which is the whole
    reason this section is generated rather than rendered: the deploy runs on
    the tiebreaker's clock — driven by the CFBD quota, not by this game — and
    a slate baked in at build time would be wrong the moment anyone signed in
    or a lock elapsed.

    What generation does buy is everything around that body. One chrome, one
    footer, the content-hash cache busting, and a place in assemble.sh's
    required-file manifest. Hand-writing these would have made the fifth copy
    of a masthead this project deliberately consolidated into one.
    """
    global BASE
    # Two levels down now (/pools/pickem/x.html), so the shared assets are two
    # levels up. This is the whole cost of nesting the games under one roof.
    prev, BASE = BASE, "../../season/"
    os.makedirs(PICKEM_SITE, exist_ok=True)
    os.makedirs(POOLS_SITE, exist_ok=True)

    # styles.css after the inherited BRIEF_CSS so it can override; app.js is
    # one classic script with no imports, so this hash is the whole truth
    # about the code version. pct.js comes from the tiebreaker for the shared
    # color ramp rather than a second copy of the same curve.
    # The stylesheet and the client live at /pools/, not inside either game:
    # both games share them, and a second copy is a second thing to keep in
    # step. POOLS_UP walks back out of the game's directory to reach them.
    head = (f'<link rel=stylesheet '
            f'href="{POOLS_UP}{asset_v("styles.css", POOLS_SITE)}">'
            f'<script defer src="{BASE}{asset_v("pct.js")}"></script>'
            # And gauge.js, shared the same way and for the same reason: the
            # consensus gauge is drawn identically here and on the schedule,
            # so it is one file rather than a copy per section. Before app.js,
            # which calls it; defer runs them in document order.
            f'<script defer src="{BASE}{asset_v("gauge.js")}"></script>'
            f'<script defer '
            f'src="{POOLS_UP}{asset_v("app.js", POOLS_SITE)}"></script>')

    # Color, mark and abbreviation for every team the site knows, written as
    # a real file rather than served from /api/*. The build already has all of
    # it, it never changes between deploys, and a page that must ask the Worker
    # before it can draw a logo is a page that loses its logos when the Worker
    # is down. Paths carry the pick'em's BASE, so they resolve to
    # ../tiebreaker/logos/ exactly as the stylesheet does.
    marks = {}
    for t, e in (MARKS or {}).items():
        if e.get("usable") is False:
            continue
        ext = (e.get("ext") or ".svg").lstrip(".")
        marks[t] = f"{BASE}logos/{e['key']}.{ext}"
    tmeta = load_teams()
    meta = {}
    for t in set(list(marks) + list(tmeta)):
        row = {}
        if marks.get(t):
            row["logo"] = marks[t]
        if tmeta.get(t, {}).get("color"):
            row["color"] = tmeta[t]["color"]
        ab = team_abbr(tmeta, t) if t in tmeta else None
        if ab:
            row["abbr"] = ab
        # Which of the 63 are actually in the conference. The account page
        # offers those sixteen and nothing else: data/teams.json is the
        # membership list, and the rest are here only because they turn up on
        # a schedule.
        if t in tmeta:
            row["b12"] = True
        if row:
            meta[t] = row
    with open(os.path.join(POOLS_SITE, "teams.json"), "w") as f:
        json.dump(meta, f, sort_keys=True, indent=1)

    canon = "https://big12ology.com/pools/pickem/"
    pages = [
        ("index.html", "slate", "The Slate", PICKEM_SLATE_BODY,
         canon, "Pick every Big 12 game against the spread. One frozen line "
                "for everyone; the slate locks at the first kickoff.", True),
        ("card.html", "card", "The Card", PICKEM_CARD_BODY,
         None, None, False),
        ("grid.html", "grid", "The Grid", PICKEM_GRID_BODY,
         canon + "grid.html", "Every Big 12 pick'em card side by side: what "
                              "each player picked in each game, week by week.",
         True),
        ("board.html", "board", "The Board", PICKEM_BOARD_BODY,
         canon + "board.html", "The Big 12 pick'em leaderboard: every "
                               "player's record against the spread.", True),
        ("rules.html", "rules", "The Rules", PICKEM_RULES,
         canon + "rules.html", "How the Big 12 pick'em works: frozen lines, "
                               "pushes, voids, and when the week locks.", True),
    ]
    for fname, active, title, body, url, desc, indexed in pages:
        html = build_subpage(title, active, body, year, "", canon=url,
                             desc=desc, head=head, section="pickem",
                             page=fname if fname != "index.html" else "")
        if not indexed:
            # Your own card and your own account are per-viewer and empty to
            # anyone else. Same directive redirect_stub already uses.
            html = html.replace("<meta charset=utf-8>",
                                "<meta charset=utf-8>"
                                '<meta name=robots content="noindex, follow">')
        with open(os.path.join(PICKEM_SITE, fname), "w") as f:
            f.write(html)

    # The survivor pool. Same depth as the pick'em pages, so it shares their
    # head verbatim, and its own section so its nav is its own three pages.
    os.makedirs(SURVIVOR_SITE, exist_ok=True)
    svcanon = "https://big12ology.com/pools/survivor/"
    for fname, active, title, body, url, desc in [
        ("index.html", "survivor", "The Pick", SURVIVOR_BODY, svcanon,
         "The Big 12 survivor pool: one team a week to win outright, "
         "no team twice, last streak standing."),
        ("pool.html", "svpool", "The Pool", SURVIVOR_POOL_BODY,
         svcanon + "pool.html",
         "The Big 12 survivor pool standings: who is still alive, who went "
         "out and on which team."),
        ("rules.html", "svrules", "The Rules", SURVIVOR_RULES,
         svcanon + "rules.html",
         "How the Big 12 survivor pool works: one team a week to win "
         "outright, no team twice, and what happens if you miss a week."),
    ]:
        sv = build_subpage(title, active, body, year, "", canon=url,
                           desc=desc, head=head, section="survivor",
                           page=fname if fname != "index.html" else "survivor")
        with open(os.path.join(SURVIVOR_SITE, fname), "w") as f:
            f.write(sv)

    # The bracket challenge: same depth and the same head again. Basketball's
    # alone; the page is told its league by the address.
    os.makedirs(BRACKET_SITE, exist_ok=True)
    bkcanon = "https://big12ology.com/pools/bracket/"
    for fname, active, title, body, url, desc in [
        ("index.html", "bracket", "The Bracket", BRACKET_BODY, bkcanon,
         "The Big 12 basketball bracket challenge: pick every game of the "
         "conference tournament in Kansas City before the first tip."),
        ("rules.html", "bkrules", "The Rules", BRACKET_RULES,
         bkcanon + "rules.html",
         "How the Big 12 bracket challenge works: fifteen games, 1 to 16 "
         "points a round, locked at the first tip."),
    ]:
        bk = build_subpage(title, active, body, year, "", canon=url,
                           desc=desc, head=head, section="bracket",
                           page=fname if fname != "index.html" else "bracket")
        with open(os.path.join(BRACKET_SITE, fname), "w") as f:
            f.write(bk)

    # One account for both games, so it sits above them rather than inside
    # one. Written with the pools' own BASE, being a level shallower.
    BASE = "../season/"
    acct_head = (f'<link rel=stylesheet '
                 f'href="{asset_v("styles.css", POOLS_SITE)}">'
                 f'<script defer src="{BASE}{asset_v("pct.js")}"></script>'
                 f'<script defer src="{asset_v("app.js", POOLS_SITE)}"></script>')
    acct = build_subpage("Your account", "account", PICKEM_ACCOUNT_BODY, year,
                         "", desc=None, head=acct_head, section="pools",
                         page="account.html")
    acct = acct.replace("<meta charset=utf-8>",
                        "<meta charset=utf-8>"
                        '<meta name=robots content="noindex, follow">')
    with open(os.path.join(POOLS_SITE, "account.html"), "w") as f:
        f.write(acct)

    # The player page, same depth and the same head. NOINDEX, and not for the
    # account page's reason: this one is public and identical for every
    # reader. It is one file serving every player through ?u=, so a crawler
    # would index a single URL whose title and content are whichever player
    # it happened to fetch, and the thing it would be indexing is a list of
    # real people's names against a search engine's idea of a canonical page.
    # The boards it is reached from are indexed and are the right entry.
    # NOT acct_head: this page draws the consensus gauge on every row of the
    # week it shows, and gauge.js is not on the account page because the
    # account page has no rows. Before app.js, which calls it; defer runs
    # them in document order.
    player_head = acct_head.replace(
        "<script defer src=",
        f'<script defer src="{BASE}{asset_v("gauge.js")}">'
                              "</script><script defer src=", 1)
    player = build_subpage("Player", "~player", PLAYER_BODY, year, "",
                           desc=None, head=player_head, section="pools",
                           page="player.html")
    player = player.replace("<meta charset=utf-8>",
                            "<meta charset=utf-8>"
                            '<meta name=robots content="noindex, follow">')
    with open(os.path.join(POOLS_SITE, "player.html"), "w") as f:
        f.write(player)

    BASE = prev
    print(f"built pools -> {POOLS_SITE}")


def write_if_unchanged_skip(path, text, ignore=None):
    """Write `text` to `path`, unless the only difference is a timestamp.

    The same argument write_forecast() makes for its own file, applied to the
    two others that carry a clock: a build that rewrites a file whose content
    did not change hands CI a diff to commit on every hourly run — three
    hundred a month, every one of them saying nothing — and buries the one
    build that did change something.

    `ignore` is a compiled regex whose matches are blanked before comparing,
    so the timestamp is excluded from the question without being excluded from
    the file.
    """
    if os.path.exists(path):
        try:
            old = open(path, encoding="utf-8").read()
            a, b = (old, text) if ignore is None else \
                   (ignore.sub("", old), ignore.sub("", text))
            if a == b:
                return False
        except OSError:
            pass                     # unreadable: fall through and rewrite
    with open(path, "w") as f:
        f.write(text)
    return True


def write_discovery(years):
    """A sitemap. Without one a crawler has to guess that
    the archived seasons exist at all — nothing links to 2024 except the
    year pills, and the pages carry no dated signal of their own."""
    site = "https://big12ology.com/season/"
    sched = "https://big12ology.com/schedule/"
    subs = ["", "lab.html", "race.html", "standings.html", "model.html",
            "teams.html", "empire.html"]
    # One per team per season. Built for every season, so listed for every
    # season; a finished year's page is its record, not its odds.
    subs += [f"team/{team_slug(t)}" for t in sorted(load_teams())]
    sched_subs = ["", "matrix.html", "draw.html", "rotation.html"]
    # Listed once, under the live season — every year serves the same bytes.
    evergreen = ["how.html", "history.html", "cutline.html",
                 "ladder.html", "model-how.html"]
    today = datetime.date.today().isoformat()
    urls = []
    for y in years:
        base = site if y == LIVE_YEAR else f"{site}{y}/"
        for p in subs + (evergreen if y == LIVE_YEAR else []):
            # A finished season never changes again; the live one changes
            # after every game.
            freq = "weekly" if y == LIVE_YEAR else "yearly"
            pri = "1.0" if (y == LIVE_YEAR and not p) else (
                "0.8" if y == LIVE_YEAR else "0.5")
            urls.append(f"  <url><loc>{base}{p}</loc>"
                        f"<lastmod>{today}</lastmod>"
                        f"<changefreq>{freq}</changefreq>"
                        f"<priority>{pri}</priority></url>")
    # The schedule section gets its own sitemap at its own root, because a
    # sitemap only speaks for the path it is served from.
    sched_urls = []
    for y in years:
        base = sched if y == LIVE_YEAR else f"{sched}{y}/"
        for p in sched_subs:
            freq = "weekly" if y == LIVE_YEAR else "yearly"
            pri = "0.9" if (y == LIVE_YEAR and not p) else (
                "0.7" if y == LIVE_YEAR else "0.4")
            sched_urls.append(f"  <url><loc>{base}{p}</loc>"
                              f"<lastmod>{today}</lastmod>"
                              f"<changefreq>{freq}</changefreq>"
                              f"<priority>{pri}</priority></url>")
    # A page per game of the live season. They are real pages with real
    # content, and nothing links to most of them once the week turns over,
    # so the sitemap is how they are found at all.
    for g in _live_games_for_sitemap():
        sched_urls.append(
            f"  <url><loc>{sched}game/{game_slug(g)}</loc>"
            f"<lastmod>{today}</lastmod><changefreq>weekly</changefreq>"
            f"<priority>0.5</priority></url>")

    def write_map(path, entries):
        with open(path, "w") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                    + "\n".join(entries) + "\n</urlset>\n")

    write_map(os.path.join(SITE, "sitemap.xml"), urls)
    os.makedirs(SCHEDULE_SITE, exist_ok=True)
    write_map(os.path.join(SCHEDULE_SITE, "sitemap.xml"), sched_urls)

    # A third, for the same reason as the second: a sitemap only speaks for
    # the path it is served from. Only the three pages that say the same thing
    # to everyone are listed — The Card and the account page are per-viewer
    # and carry noindex. The Rules is the section's real indexable content,
    # since it is the one page whose body is in the file rather than fetched.
    pool = "https://big12ology.com/pools/"
    pick_urls = [
        f'  <url><loc>{pool}</loc><lastmod>{today}</lastmod>'
        f'<changefreq>daily</changefreq><priority>0.8</priority></url>',
        f'  <url><loc>{pool}pickem/</loc><lastmod>{today}</lastmod>'
        f'<changefreq>daily</changefreq><priority>0.8</priority></url>',
        f'  <url><loc>{pool}pickem/rules.html</loc><lastmod>{today}</lastmod>'
        f'<changefreq>monthly</changefreq><priority>0.7</priority></url>',
        f'  <url><loc>{pool}pickem/board.html</loc><lastmod>{today}</lastmod>'
        f'<changefreq>weekly</changefreq><priority>0.6</priority></url>',
        f'  <url><loc>{pool}pickem/grid.html</loc><lastmod>{today}</lastmod>'
        f'<changefreq>weekly</changefreq><priority>0.6</priority></url>',
        f'  <url><loc>{pool}survivor/</loc><lastmod>{today}</lastmod>'
        f'<changefreq>daily</changefreq><priority>0.8</priority></url>',
        f'  <url><loc>{pool}survivor/rules.html</loc><lastmod>{today}</lastmod>'
        f'<changefreq>monthly</changefreq><priority>0.7</priority></url>',
        f'  <url><loc>{pool}survivor/pool.html</loc><lastmod>{today}</lastmod>'
        f'<changefreq>weekly</changefreq><priority>0.6</priority></url>',
        f'  <url><loc>{pool}bracket/</loc><lastmod>{today}</lastmod>'
        f'<changefreq>weekly</changefreq><priority>0.6</priority></url>',
        f'  <url><loc>{pool}bracket/rules.html</loc><lastmod>{today}</lastmod>'
        f'<changefreq>monthly</changefreq><priority>0.5</priority></url>',
    ]
    os.makedirs(POOLS_SITE, exist_ok=True)
    if PICKEM_ENABLED:
        write_map(os.path.join(POOLS_SITE, "sitemap.xml"), pick_urls)
    else:
        # Dark, the only thing at /pools/ is the teaser, so it is the only
        # thing worth listing.
        write_map(os.path.join(POOLS_SITE, "sitemap.xml"), pick_urls[:1])
        pick_urls = pick_urls[:1]
    # No robots.txt here on purpose: crawlers only read it at the origin
    # root, and this is a project site under /tiebreaker/. The real one
    # lives at the repo root and points at this sitemap.
    print(f"built sitemap.xml ({len(urls)} tiebreaker, "
          f"{len(sched_urls)} schedule, {len(pick_urls)} pickem)")


def main():
    global LIVE_YEAR
    argv = [a for a in sys.argv[1:] if not a.startswith("--")]
    year = int(argv[0]) if argv else default_season()
    LIVE_YEAR = year
    games = load_games(year, refetch="--fetch" in sys.argv,
                       refresh="--refresh" in sys.argv,
                       refresh_lines="--refresh-lines" in sys.argv,
                       refresh_ratings="--refresh-ratings" in sys.argv)
    build_season(year, games, SITE, "", sched_outdir=SCHEDULE_SITE,
                 sched_base="../season/")

    # The hub's numbers, read back out of the season that was just written
    # rather than recomputed here — the simulator is the expensive part of
    # this build and running it twice to put two team names on the front page
    # would be a poor trade.
    try:
        with open(os.path.join(SITE, "data.json"), encoding="utf-8") as f:
            blob = json.load(f)
            write_hub(year, games, load_lines(year), blob.get("race"),
                      blob.get("leverage_top"))
    except OSError as e:
        print(f"::warning::hub numbers not written: {e}")

    # And a few hundred true things about the four sections, for the hub to
    # rotate through. Generated on every build for the reason the rest of this
    # file is: a hand-written list of interesting facts goes quietly stale a
    # season after it is written.
    try:
        counts = facts_mod.build(
            year, {y: load_games(y) for y in
                   range(facts_mod.TB_FIRST, facts_mod.TB_LAST + 1)}
                  | {year: games},
            load_teams(), load_lines(year), rotation_mod,
            os.path.join(SITE, "facts.json"))
        print("built facts -> " + ", ".join(
            f"{k} {v}" for k, v in sorted(counts.items())))
    except Exception as e:                       # never fatal to a deploy
        print(f"::warning::facts not written: {e}")

    # The pick'em, which is the one part of this build that writes down a fact
    # instead of deriving one. The slate is published on the runs that have
    # just fetched the market — the weekly refresh and the lines-only crons
    # between it — and frozen there. The scores file is rewritten every
    # build, because that is what grades it.
    if year == LIVE_YEAR:
        if PICKEM_ENABLED:
            if ("--refresh" in sys.argv or "--refresh-lines" in sys.argv
                    or "--republish" in sys.argv):
                # --refresh is the Tuesday cron, and it is the only schedule
                # that may OPEN a week: that write freezes the lines the
                # season is scored against and opens the pick'em and survivor
                # to picks. The daily lines runs still come through here, to
                # merge in lines that had not posted when the week opened.
                pickem_mod.publish_slate(
                    year, games, load_lines(year),
                    republish="--republish" in sys.argv,
                    may_open="--refresh" in sys.argv)
            pickem_mod.write_scores(year, games,
                                    os.path.join(SITE, "pickem-scores.json"))
            build_pickem(year)
            build_pools_home(year)
            build_pools_preview(year, games)
        # Built either way. It is what stands at /pickem/ while the section
        # is dark, and building it on every run means it cannot rot into
        # something that no longer compiles by the time it is needed.
        build_pools_soon(year, games)
        # /pickem/ shipped and was indexed before the games were grouped, so
        # it does not get to disappear. Meta-refresh plus a canonical, which
        # is all a static host can offer and is what the tiebreaker's own
        # moved pages already use.
        #
        # Where it points depends on what is actually built. Dark, the only
        # thing under /pools/ is the teaser, so a stub aimed at
        # /pools/pickem/ bounced every reader of the old URL into a 404 —
        # which is what production has been doing since the section was
        # grouped, because nothing checked that a redirect lands on a page
        # that exists.
        os.makedirs(os.path.join(POOLS_SITE, "_moved"), exist_ok=True)
        with open(os.path.join(POOLS_SITE, "_moved", "pickem.html"), "w") as f:
            f.write(redirect_stub(
                "/pools/pickem/" if PICKEM_ENABLED else "/pools/", "Pickem"))
    # Finished seasons are rebuilt from cached results — no API calls, and
    # their output is deterministic, so a rebuild is a no-op unless something
    # that feeds it changed. So it is only done when something has: 2024 and
    # 2025 cost 9 seconds of a 26 second build, every build, to write the
    # bytes that were already on disk.
    #
    # NOT a plain "build once and never again". The archive pages share this
    # site's templates, its inlined CSS and its asset hashes, so a change to
    # brand.css or to a template changes their bytes too — and a skip that
    # ignored that would leave two seasons quietly rendering last month's
    # design while everything around them moved. The stamp is a digest of
    # everything that can reach the output, so the skip proves itself and a
    # miss costs a rebuild rather than a wrong page.
    if "--no-archive" not in sys.argv:
        for y in ARCHIVE_YEARS:
            if y == year:
                continue
            want = _archive_digest(y)
            stamp = os.path.join(SITE, str(y), ".inputs")
            try:
                with open(stamp, encoding="utf-8") as f:
                    have = f.read().strip()
            except OSError:
                have = None
            if have == want and os.path.exists(
                    os.path.join(SITE, str(y), "index.html")):
                print(f"{y}: inputs unchanged, kept")
                continue
            build_season(y, load_games(y), os.path.join(SITE, str(y)), "../",
                         feed=False,
                         sched_outdir=os.path.join(SCHEDULE_SITE, str(y)),
                         sched_base="../../season/")
            with open(stamp, "w", encoding="utf-8") as f:
                f.write(want + "\n")
    write_discovery([year] + [y for y in ARCHIVE_YEARS if y != year])


if __name__ == "__main__":
    main()
