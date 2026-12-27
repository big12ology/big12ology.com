// Getting a week out of git and into D1, and reading it back out again.
//
// The published slate is a committed file — tiebreaker/pickem/<year>/week-NN.json,
// written by the Tuesday build and deployed with the site. That is the durable
// record, and D1 is a serving cache of it. Stated as a property: losing the
// database entirely costs the picks and nothing else, because every line, every
// kickoff and every lock time can be re-imported from the repository.
//
// The file is fetched from the repo's RAW view, not from big12ology.com and
// not from the Pages origin. The apex is behind our own Worker route and the
// edge caches it, so a subrequest there is a loop through ourselves reading a
// possibly ten-minute-old answer. The Pages origin is worse: it answers
// nothing. GitHub routes Pages by Host header, and a project site's content
// exists only under Host: big12ology.com; a fetch to big12ology.github.io
// sends the github.io Host and gets GitHub's 404 for every path. (cert-watch
// and compare-live reach the Pages servers with curl --connect-to, which
// keeps the custom-domain Host. A Worker fetch cannot do that.) The raw view
// serves the committed file, which is the durable record this comment's first
// paragraph names, and pages.yml commits it minutes before Pages serves it.

import { ats } from "./ats.js";
import { DEFAULT, perGame } from "./league.js";

/** The committed slate, as raw.githubusercontent.com serves the repo.
 * Football's lives beside its builder; basketball's under basketball/pickem/
 * by league (the pools spec). */
export function slateUrl(env, season, week, league = DEFAULT) {
  const nn = String(week).padStart(2, "0");
  if (league !== DEFAULT) {
    return `${env.RAW_ORIGIN}/basketball/pickem/${league}/${season}/week-${nn}.json`;
  }
  return `${env.RAW_ORIGIN}/tiebreaker/pickem/${season}/week-${nn}.json`;
}

export function scoresUrl(env, season, league = DEFAULT) {
  if (league !== DEFAULT) {
    return `${env.RAW_ORIGIN}/basketball/pickem/${league}/${season}/scores.json`;
  }
  return `${env.RAW_ORIGIN}/tiebreaker/site/pickem-scores.json`;
}

async function sha256Hex(text) {
  const buf = await crypto.subtle.digest("SHA-256",
                                         new TextEncoder().encode(text));
  return [...new Uint8Array(buf)]
    .map((b) => b.toString(16).padStart(2, "0")).join("");
}

/**
 * Import a published week.
 *
 * Insert-only for the games, by design. The frozen-line trigger will abort any
 * attempt to move a spread that already has one, so this does not need to be
 * careful — it needs to be honest, and let the database refuse. The updates it
 * does perform are the transitions the trigger explicitly permits: filling a
 * NULL spread in, which is a game published on Tuesday with no market becoming
 * playable on Thursday, and correcting a kickoff that has not happened yet
 * (0013).
 *
 * Returns what changed, so the cron log says something useful.
 */
export async function importWeek(env, season, week, league = DEFAULT) {
  const r = await fetch(slateUrl(env, season, week, league), {
    headers: { Accept: "application/json" },
    cf: { cacheTtl: 0 },
  });
  if (!r.ok) return { ok: false, reason: `fetch_${r.status}` };
  const text = await r.text();
  const hash = await sha256Hex(text);

  let slate;
  try { slate = JSON.parse(text); } catch { return { ok: false, reason: "bad_json" }; }
  if (!slate || !Array.isArray(slate.games)) {
    return { ok: false, reason: "bad_shape" };
  }

  const existing = await env.DB.prepare(
    `SELECT source_sha256, lock_at FROM weeks
      WHERE league = ? AND season = ? AND week = ?`)
    .bind(league, season, week).first();
  if (existing && existing.source_sha256 === hash) {
    return { ok: true, unchanged: true, games: 0 };
  }

  const now = Math.floor(Date.now() / 1000);
  const stmts = [];

  // The week row. A lock only ever moves earlier, so a file whose lock is
  // later than ours keeps ours, as bracket.js does. It must not be written as
  // an honest attempt for weeks_lock_monotonic to refuse: sweepKickoffs pulls
  // a lock earlier than the file knows about, and from then on every changed
  // file would abort its whole batch and the week's new lines never arrive.
  stmts.push(env.DB.prepare(
    `INSERT INTO weeks (league, season, week, status, published_at, lock_at,
                        game_count, pickable_count, source_sha256)
     VALUES (?, ?, ?, 'published', ?, ?, ?, ?, ?)
     ON CONFLICT(league, season, week) DO UPDATE SET
       lock_at        = CASE
         WHEN weeks.lock_at IS NULL THEN excluded.lock_at
         WHEN excluded.lock_at IS NULL THEN weeks.lock_at
         ELSE MIN(weeks.lock_at, excluded.lock_at) END,
       game_count     = excluded.game_count,
       pickable_count = excluded.pickable_count,
       source_sha256  = excluded.source_sha256`)
    .bind(league, season, week, now, slate.lock_at ?? null,
          slate.game_count ?? slate.games.length,
          slate.pickable_count ??
            slate.games.filter((g) => g.spread_x2 != null).length,
          hash));

  for (const g of slate.games) {
    stmts.push(env.DB.prepare(
      `INSERT INTO slate_games (league, season, week, game_id, home, away,
                                kickoff_at, spread_x2, spread_raw, books, b12,
                                neutral, frozen_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(league, season, week, game_id) DO UPDATE SET
         -- The COALESCE argument order is the whole behavior here, so:
         --
         --   ours NULL, theirs 5   -> 5, and the trigger stays quiet because
         --                            nobody could have acted on a line that
         --                            did not exist. This is the Tuesday-
         --                            with-no-market game becoming playable.
         --   ours -13, theirs -13  -> unchanged, so a re-import is a no-op.
         --   ours -13, theirs -20  -> the write is attempted and
         --                            slate_games_frozen ABORTS THE BATCH.
         --                            Written this way round on purpose: with
         --                            the arguments reversed, ours won
         --                            silently and a republished file that
         --                            disagreed about the number produced no
         --                            signal at all. The line was safe and
         --                            the disagreement was invisible, which
         --                            is the half of the property that
         --                            actually needed the trigger.
         --   ours -13, theirs NULL -> ours, quietly. An upstream that drops a
         --                            line must not wedge the cron into
         --                            failing the same import every hour.
         spread_x2  = COALESCE(excluded.spread_x2, slate_games.spread_x2),
         -- A kickoff that has not happened yet may be corrected; see 0013 for
         -- what a wrong one costs. Guarded here as well as in the trigger, and
         -- deliberately not written as an honest attempt that lets the
         -- database refuse: an upstream file that disagrees about a kickoff
         -- already in the past would abort this batch every hour for the rest
         -- of the week, which is the wedge the NULL-line case above is written
         -- to avoid. So the unsafe direction keeps ours, quietly, and the
         -- trigger stays as the thing that stops anyone else moving it.
         kickoff_at = CASE WHEN slate_games.kickoff_at > unixepoch()
                            AND excluded.kickoff_at   > unixepoch()
                           THEN excluded.kickoff_at
                           ELSE slate_games.kickoff_at END,
         -- Audit columns keep what they first saw: spread_raw is the
         -- un-rounded mean that PRODUCED the frozen number, and it drifts
         -- between fetches even when the rounded line does not.
         spread_raw = COALESCE(slate_games.spread_raw, excluded.spread_raw),
         books      = COALESCE(slate_games.books, excluded.books),
         -- Not COALESCEd toward what we already have: conference membership
         -- is a fact about the world, and a row imported before the publisher
         -- carried it has NULL here and must be allowed to learn.
         b12        = COALESCE(excluded.b12, slate_games.b12),
         -- Same reasoning as b12, and the same direction: where the game is
         -- played is a fact about the world, and a row imported before the
         -- publisher carried it reads NULL — "not neutral" — and must be
         -- allowed to learn otherwise.
         neutral    = COALESCE(excluded.neutral, slate_games.neutral)`)
      .bind(league, season, week, g.game_id, g.home, g.away, g.kickoff_at,
            g.spread_x2 ?? null, g.spread_raw ?? null, g.books ?? null,
            g.b12 ?? null, g.neutral == null ? null : (g.neutral ? 1 : 0),
            now));
  }

  // A D1 batch is one implicit transaction: a trigger abort rolls back
  // everything, so a bad file cannot half-import a week.
  try {
    await env.DB.batch(stmts);
  } catch (e) {
    return { ok: false, reason: String(e.message || e) };
  }
  return { ok: true, games: slate.games.length, hash };
}

// How long after its last kickoff a scored week is still fetched again.
const SETTLED_AFTER = 7 * 86400;

/**
 * The weeks an import can skip: scored, and a week past their last kickoff.
 *
 * Every sweep used to fetch every week of the season to learn that its hash
 * had not changed. By February the noon tick, which sweeps all three leagues,
 * would have spent most of an invocation's subrequest allowance on finished
 * weeks, with football and the heartbeat last in line for what was left.
 */
export async function settledWeeks(env, season, league = DEFAULT,
                                   now = Math.floor(Date.now() / 1000)) {
  const { results } = await env.DB.prepare(
    `SELECT w.week FROM weeks w
      WHERE w.league = ? AND w.season = ? AND w.scored_at IS NOT NULL
        AND (SELECT MAX(g.kickoff_at) FROM slate_games g
              WHERE g.league = w.league AND g.season = w.season
                AND g.week = w.week) < ?`)
    .bind(league, season, now - SETTLED_AFTER).all();
  return new Set((results || []).map((r) => r.week));
}

export function isLocked(week, now = Math.floor(Date.now() / 1000)) {
  // Coerced, because this is serialised straight into the API as `locked`.
  // Without it a missing week — /api/survivor?week=99 — answered
  // `"locked": null` on a field every caller reads as a boolean, and a client
  // testing `locked === false` would have been quietly wrong.
  return !!(week && week.lock_at != null && week.lock_at <= now);
}

/**
 * The week a reader should see by default: the earliest published week that
 * has not finished, else the latest there is.
 */
export async function currentWeek(env, season, league = DEFAULT) {
  // Basketball locks game by game, so a week is current until its LAST tip:
  // judged by its first, the week would be "over" on Tuesday night with
  // Saturday's games still to pick.
  if (perGame(league)) {
    const open = await env.DB.prepare(
      `SELECT w.week FROM weeks w
        WHERE w.league = ? AND w.season = ?
          AND (SELECT MAX(g.kickoff_at) FROM slate_games g
                WHERE g.league = w.league AND g.season = w.season
                  AND g.week = w.week) > ?
        ORDER BY w.week LIMIT 1`)
      .bind(league, season, Math.floor(Date.now() / 1000)).first();
    if (open) return open.week;
    const last = await env.DB.prepare(
      `SELECT week FROM weeks WHERE league = ? AND season = ?
        ORDER BY week DESC LIMIT 1`)
      .bind(league, season).first();
    return last ? last.week : null;
  }
  const soon = await env.DB.prepare(
    `SELECT week FROM weeks
      WHERE league = ? AND season = ? AND (lock_at IS NULL OR lock_at > ?)
      ORDER BY week LIMIT 1`)
    .bind(league, season, Math.floor(Date.now() / 1000)).first();
  if (soon) return soon.week;
  const last = await env.DB.prepare(
    `SELECT week FROM weeks WHERE league = ? AND season = ?
      ORDER BY week DESC LIMIT 1`)
    .bind(league, season).first();
  return last ? last.week : null;
}

/**
 * A week, shaped exactly as tiebreaker/site_pools/app.js expects it.
 *
 * The consensus is attached HERE and only when the week is locked. It is the
 * one number on the site that would change how people play if it leaked
 * early: a late picker could simply follow the room, and the whole reason the
 * slate locks at once is that nobody picks on more information than anybody
 * else. Withholding it in the client would not be withholding it.
 */
export async function readSlate(env, season, week, league = DEFAULT) {
  const w = await env.DB.prepare(
    `SELECT * FROM weeks WHERE league = ? AND season = ? AND week = ?`)
    .bind(league, season, week).first();
  if (!w) return null;

  const { results: games } = await env.DB.prepare(
    `SELECT g.game_id, g.home, g.away, g.kickoff_at, g.spread_x2, g.b12,
            g.neutral,
            r.home_points, r.away_points, r.status AS rstatus, r.ats
       FROM slate_games g
       LEFT JOIN results r
         ON r.league = g.league AND r.season = g.season AND r.week = g.week
        AND r.game_id = g.game_id
      WHERE g.league = ? AND g.season = ? AND g.week = ?
      ORDER BY g.kickoff_at, g.game_id`).bind(league, season, week).all();

  // Football: the whole card at its first kickoff. Basketball: each game at
  // its own tip, so a game's room is revealed when IT starts, and the week
  // counts as locked only once every game has.
  const now = Math.floor(Date.now() / 1000);
  const each = perGame(league);
  const started = (g) => g.kickoff_at != null && g.kickoff_at <= now;
  const locked = each ? (games || []).length > 0 && (games || []).every(started)
                      : isLocked(w);
  let consensus = {};
  if (locked || (each && (games || []).some(started))) {
    const { results } = await env.DB.prepare(
      `SELECT game_id,
              SUM(side = 'home') AS home,
              SUM(side = 'away') AS away
         FROM picks WHERE league = ? AND season = ? AND week = ?
        GROUP BY game_id`).bind(league, season, week).all();
    for (const c of results || []) {
      consensus[c.game_id] = { home: c.home || 0, away: c.away || 0 };
    }
  }

  return {
    season, week: w.week, status: w.status, lock_at: w.lock_at, locked,
    // When the lines froze: the import stamped this as the week arrived,
    // and the page states it so "frozen when the week is published" is a
    // checkable time rather than a slogan.
    published_at: w.published_at,
    game_count: w.game_count, pickable_count: w.pickable_count,
    games: (games || []).map((g) => {
      const out = {
        game_id: g.game_id, home: g.home, away: g.away,
        // Which side the survivor pool will accept. The pick'em ignores it;
        // both sides of a game are equally pickable there.
        b12: g.b12 || null,
        // Whether the game has a host, which decides whether the row reads
        // "away at home" or "away vs home". NULL predates the column and
        // reads as false, which is right for all but a few games a season.
        neutral: g.neutral === 1,
        kickoff: new Date(g.kickoff_at * 1000).toISOString(),
        kickoff_at: g.kickoff_at,
        spread_x2: g.spread_x2,
      };
      if (g.spread_x2 == null) out.unpickable = "no_line";
      if (g.rstatus === "final" || g.rstatus === "void") {
        out.result = { home_points: g.home_points, away_points: g.away_points,
                       ats: g.ats };
      }
      if (each) out.started = started(g);
      if ((each ? started(g) : locked) && consensus[g.game_id]) {
        out.consensus = consensus[g.game_id];
      }
      return out;
    }),
  };
}

/** Grade one game without touching the database. Used by scoring and tests. */
export function grade(homePoints, awayPoints, spreadX2) {
  if (spreadX2 == null) return "void";
  return ats(homePoints, awayPoints, spreadX2);
}
