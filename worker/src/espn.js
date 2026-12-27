/**
 * Finals from ESPN, for the gap between a game ending and CFBD saying so.
 *
 * WHY THIS EXISTS. The board grades from pickem-scores.json, which build.py
 * writes from CFBD and a GitHub workflow publishes. CFBD does catch up -- the
 * 2026 week 1 Thursday games were in games_2026.json within an hour of the
 * last one ending -- so this is not a correctness backstop. It is a latency
 * one. The delay that shows on the site is mostly the publisher's clock, not
 * CFBD's ingest: on 2026-09-05 three games finished around 23:00 UTC and were
 * still ungraded at 23:32, because the run that would have fetched them was
 * not due yet and GitHub's cron had been dropping runs all day.
 *
 * ESPN's scoreboard answers in about a second, needs no key, has no quota, and
 * carries the same ESPN game ids the slate is keyed by. Measured against
 * games_2026.json on 2026-09-05: agreement on all thirteen games the repo had,
 * plus three finals it did not have yet.
 *
 * CFBD REMAINS THE RECORD. Nothing here overwrites a completed CFBD result,
 * ever. These entries only fill games the published file has not graded, so
 * the worst a bad ESPN read can do is grade a game early -- and the next
 * publish, which is authoritative, corrects it through the ordinary revision
 * path with a row in results_history to show for it.
 *
 * AND THEY ARE KEPT, not applied once. A final that only lived in one sweep
 * would be lost the moment the publisher wrote a file that still lacked it,
 * and a game that goes back to ungraded is a game the void clock can reach
 * thirty-six hours after kickoff. So the finals accumulate in KV and are
 * overlaid on every grading pass until CFBD carries them itself.
 */

import { DEFAULT } from "./league.js";

const SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football"
                 + "/college-football/scoreboard";

// FBS. Every Big 12 slate game appears here even when the opponent does not
// play in it: an FCS visitor is still on the FBS team's scoreboard, which is
// why Bethune-Cookman, Long Island, SEMO, Nicholls and Abilene Christian all
// resolved in the week 1 check.
const GROUPS = 80;

// Basketball's, men's and women's: the Big 12's own scoreboard (group 8),
// which carries every game a member plays, non-conference ones too. Checked
// for both on the 2026 tournament's quarterfinal and semifinal days.
const BOARDS = {
  cfb: [SCOREBOARD, GROUPS],
  mbb: ["https://site.api.espn.com/apis/site/v2/sports/basketball"
        + "/mens-college-basketball/scoreboard", 8],
  wbb: ["https://site.api.espn.com/apis/site/v2/sports/basketball"
        + "/womens-college-basketball/scoreboard", 8],
};

// Long enough that a game asked about is almost certainly over, short enough
// to beat the publisher. Nothing breaks if it is asked early; an unfinished
// game simply is not completed yet and nothing is written.
const SETTLE = 3 * 3600;

// A correction is a correction, not a reschedule. A placeholder hour is wrong
// by hours; a game that has genuinely moved to another date has almost
// certainly changed week with it, and re-weeking a game is the publisher's
// business and slate_game_unique's, not something a scoreboard read decides
// unattended. Anything further out is left alone and counted, so the cron says
// it happened rather than swallowing it.
const RESCHEDULE = 36 * 3600;

// Far enough ahead to cover the week the publisher has written and the next
// one it writes once the lines land. It exists to bound the date range the
// scoreboard is asked for: without it one stray far-future row would turn a
// single call into a request for half a season.
const HORIZON = 14 * 86400;
// Basketball plays most nights, so two weeks of it is sixteen dates and
// sixteen requests, for each of two leagues, in one tick. It is swept daily,
// and a week ahead is every game several times over before it tips.
const HOOPS_HORIZON = 7 * 86400;

/** Where a league's kept finals live in KV. Football keeps the key it had. */
export function espnKey(season, league = DEFAULT) {
  return league === DEFAULT ? `espn:${season}` : `espn:${league}:${season}`;
}

function yyyymmdd(ts) {
  return new Date(ts * 1000).toISOString().slice(0, 10).replace(/-/g, "");
}

const DAY = 86400;

/** Every date from a day before `from` to a day after `to`, as YYYYMMDD. */
function spanDays(from, to) {
  const out = [];
  for (let t = from - DAY; t <= to + DAY; t += DAY) out.push(yyyymmdd(t));
  const last = yyyymmdd(to + DAY);
  if (out[out.length - 1] !== last) out.push(last);
  return out;
}

/**
 * The dates worth asking about for a set of kickoffs: each kickoff's own date
 * and the one either side of it, and nothing in between. The kickoff sweep
 * looks two weeks ahead, and walking every day of that span would be sixteen
 * requests where four or five game days need asking about.
 */
export function daysAround(kicks) {
  const days = new Set();
  for (const k of kicks) {
    for (const t of [k - DAY, k, k + DAY]) days.add(yyyymmdd(t));
  }
  return [...days].sort();
}

/**
 * The scoreboard's events for a list of dates, one request per date.
 *
 * DATES RATHER THAN WEEKS. ESPN's week numbering has no week 0 --
 * `week=0&seasontype=2` returns an empty event list, and the 2026 opener in
 * Dublin is a week 0 game -- while a date finds it. A day of slack on each
 * side of every kickoff covers the difference between the UTC timestamps the
 * slate is stored in and the Eastern dates ESPN files games under: a 01:00
 * UTC kickoff is the previous evening's game to them.
 *
 * ONE DATE PER REQUEST, NOT A RANGE. This asked for `dates=A-B` until
 * 2026-10-14, when ESPN began answering every range with a 400, "Failed to
 * get events endpoint", while a single date still worked. The noon sweep
 * logged espn_400 and both the kickoff corrections and the finals backstop
 * went dark. Per-day costs a few more requests a sweep, from a host with no
 * key and no quota, and does not depend on a feature ESPN never documented.
 *
 * A date that fails is skipped and the rest are still used: one bad day must
 * not blind the sweep to the others. Only when every date fails does this
 * throw, with the first failure, so the cron log still says what ESPN said.
 */
async function scoreboard(days, fetchImpl, league = DEFAULT) {
  const [base, group] = BOARDS[league] || BOARDS[DEFAULT];
  const events = new Map();
  let firstError = null, answered = 0;
  for (const d of days) {
    const url = `${base}?dates=${d}&groups=${group}&limit=400`;
    try {
      const r = await fetchImpl(url, { headers: { Accept: "application/json" } });
      if (!r.ok) throw new Error(`espn_${r.status}`);
      const doc = await r.json();
      answered++;
      // A game near midnight Eastern can be listed under two of the dates
      // asked about. The id is the same either way.
      for (const e of doc.events || []) events.set(String(e.id), e);
    } catch (e) {
      firstError = firstError || e;
    }
  }
  if (!answered && firstError) throw firstError;
  return { events: [...events.values()] };
}

export async function fetchEspn(from, to, fetchImpl = fetch,
                                days = spanDays(from, to), league = DEFAULT) {
  const doc = await scoreboard(days, fetchImpl, league);
  const out = {};
  for (const e of doc.events || []) {
    const c = (e.competitions || [])[0];
    if (!c || !c.status || !c.status.type || !c.status.type.completed) continue;
    let home = null, away = null;
    for (const t of c.competitors || []) {
      // Scores arrive as strings. Number("") is 0, which would post a shutout
      // for a game whose score has not been filled in, so the empty case is
      // rejected before it can be parsed into a plausible lie.
      const raw = t.score;
      const v = raw === "" || raw == null ? null : Number(raw);
      if (!Number.isInteger(v)) continue;
      if (t.homeAway === "home") home = v;
      else if (t.homeAway === "away") away = v;
    }
    if (home == null || away == null) continue;
    out[String(e.id)] = [home, away, true];
  }
  return out;
}

/**
 * The scoreboard's SCHEDULED kickoffs, as {game_id: epoch_seconds}.
 *
 * e.date is the scheduled time and stays the scheduled time: a game that ends
 * up delayed still carries the hour it was meant to start, which is the right
 * thing for a lock to key off. Completion is irrelevant here and not read.
 */
export async function fetchEspnSchedule(from, to, fetchImpl = fetch,
                                        days = spanDays(from, to),
                                        league = DEFAULT) {
  const doc = await scoreboard(days, fetchImpl, league);
  const out = {};
  for (const e of doc.events || []) {
    // timeValid false is ESPN saying the window is not announced yet, and the
    // date it carries is then its own placeholder: 04:00Z, midnight Eastern,
    // the very same hour CFBD invents for the very same games. Week 4 on
    // 2026-09-13 had seven of eight reading false, all at 04:00Z, matching the
    // slate exactly. Taking one would swap a placeholder for a placeholder,
    // and if the two ever drifted it would write a fake hour into the column
    // whose whole job is to say when the game starts. Checked strictly, so a
    // scoreboard that stops sending the field is read as before rather than
    // going silent.
    const c = (e.competitions || [])[0];
    if (c && c.timeValid === false) continue;
    const t = Date.parse(e.date);
    // A date that does not parse is dropped rather than becoming NaN and then
    // a NOT NULL violation four statements later.
    if (Number.isFinite(t)) out[String(e.id)] = Math.floor(t / 1000);
  }
  return out;
}

/**
 * Correct slate kickoffs that have not happened yet, from ESPN.
 *
 * WHY THIS EXISTS. kickoff_at reaches the slate from CFBD, and CFBD gets it
 * wrong in two different ways. An unannounced window arrives as a placeholder
 * hour with start_tbd set, which is why pickem.py publishes such a game
 * unpickable: locking at an hour nobody set is not a thing to sell. When the
 * window is announced the game gets a line and goes playable, and the
 * placeholder was its kickoff. Separately a time can just be wrong with
 * start_tbd false, which is 2026 week 2's Oklahoma State at Oregon: the slate
 * said 16:00Z, ESPN said 17:30Z, and the first snap came at 17:28Z.
 *
 * The same scoreboard the finals come from carries the scheduled time under
 * the same ids, with no key and no quota. Checked against all fifteen week 2
 * games: twelve exact, and in the three that differed ESPN was the one that
 * matched the snap.
 *
 * ONLY BEFORE THE GAME. That is 0013's rule and slate_games_frozen enforces
 * it: a kickoff that has passed is what the card locked on, and moving it
 * later would reopen picking on a game being played.
 */
export async function sweepKickoffs(env, season,
                                    now = Math.floor(Date.now() / 1000),
                                    league = DEFAULT) {
  const { results: games } = await env.DB.prepare(
    `SELECT game_id, week, kickoff_at FROM slate_games
      WHERE league = ? AND season = ? AND kickoff_at > ? AND kickoff_at < ?`)
    .bind(league, season, now,
          now + (league === DEFAULT ? HORIZON : HOOPS_HORIZON)).all();
  if (!games || !games.length) return { skipped: "nothing_upcoming" };

  const kicks = games.map((g) => g.kickoff_at);
  const sched = await fetchEspnSchedule(Math.min(...kicks), Math.max(...kicks),
                                        env.ESPN_FETCH || fetch,
                                        daysAround(kicks), league);

  const moved = [];
  let far = 0;
  for (const g of games) {
    const at = sched[String(g.game_id)];
    if (at == null || at === g.kickoff_at) continue;
    // Both sides in the future, the same test the trigger applies. A
    // scoreboard claiming a game we have not started yet kicked an hour ago
    // is not something to act on unattended.
    if (at <= now) continue;
    if (Math.abs(at - g.kickoff_at) > RESCHEDULE) { far++; continue; }
    moved.push({ game_id: g.game_id, week: g.week, to: at });
  }
  if (!moved.length) return { checked: games.length, moved: 0, far };

  const stmts = moved.map((m) => env.DB.prepare(
    // The guards are inside the statement rather than around it. Between the
    // SELECT above and this write the old kickoff can pass, and a row that
    // falls out of the window has to become a no-op here: as a bare UPDATE it
    // would trip slate_games_frozen and take the whole batch with it.
    `UPDATE slate_games SET kickoff_at = ?
      WHERE league = ? AND season = ? AND game_id = ?
        AND kickoff_at > unixepoch() AND ? > unixepoch()`)
    .bind(m.to, league, season, m.game_id, m.to));

  // lock_at is the first kickoff of a playable game, so correcting one can
  // move it, and a stale lock_at is what /api answers `locked` from. Earlier
  // only: weeks_lock_monotonic refuses later and is right to, because a lock
  // that moves out reopens a card. A week whose earliest game moved later
  // simply locks sooner than it strictly has to, which is the safe half.
  for (const week of new Set(moved.map((m) => m.week))) {
    stmts.push(env.DB.prepare(
      `UPDATE weeks SET lock_at = (SELECT MIN(kickoff_at) FROM slate_games
                                    WHERE league = ? AND season = ? AND week = ?
                                      AND spread_x2 IS NOT NULL)
        WHERE league = ? AND season = ? AND week = ?
          AND lock_at > (SELECT MIN(kickoff_at) FROM slate_games
                          WHERE league = ? AND season = ? AND week = ?
                            AND spread_x2 IS NOT NULL)`)
      .bind(league, season, week, league, season, week, league, season, week));
  }

  await env.DB.batch(stmts);
  return { checked: games.length, moved: moved.length, far, games: moved };
}

/**
 * Ask ESPN about slate games the published file has not graded, and keep what
 * comes back. Returns a small report; the cron logs it.
 */
export async function sweepEspn(env, season, base,
                                now = Math.floor(Date.now() / 1000),
                                league = DEFAULT) {
  // Same guard withEspn carries. Without the binding there is nowhere to keep
  // a final, and a fetch whose answer cannot be kept is just a slower way of
  // grading nothing.
  if (!env.SCORES) return { skipped: "no_kv" };
  const { results: games } = await env.DB.prepare(
    `SELECT game_id, kickoff_at FROM slate_games
      WHERE league = ? AND season = ?`)
    .bind(league, season).all();

  const published = (base && base.games) || {};
  const pending = (games || []).filter((g) => {
    if (g.kickoff_at == null || g.kickoff_at + SETTLE > now) return false;
    const v = published[String(g.game_id)];
    // Completed with both scores is the only shape that counts as graded, and
    // it is the same test scoreWeek applies. A [null, null, false] entry is
    // the publisher saying nothing, which is exactly what this is here for.
    return !(Array.isArray(v) && v[2] && v[0] != null && v[1] != null);
  });
  if (!pending.length) return { skipped: "nothing_pending" };

  const kicks = pending.map((g) => g.kickoff_at);
  const found = await fetchEspn(Math.min(...kicks), Math.max(...kicks),
                               env.ESPN_FETCH || fetch, daysAround(kicks),
                               league);

  // Slate games only. The scoreboard carries the whole of FBS and none of the
  // rest of it is any of this Worker's business.
  const wanted = new Set(pending.map((g) => String(g.game_id)));
  const held = (await env.SCORES.get(espnKey(season, league), "json")) ||
    { games: {} };
  let added = 0;
  for (const [id, triple] of Object.entries(found)) {
    if (!wanted.has(id)) continue;
    const was = held.games[id];
    if (was && was[0] === triple[0] && was[1] === triple[1]) continue;
    held.games[id] = triple;
    added++;
  }
  // KV writes are capped at a thousand a day on this plan and the sweep runs
  // hourly all season, so a quiet pass must not write. Only a new final does.
  if (added) await env.SCORES.put(espnKey(season, league), JSON.stringify(held));
  return { pending: pending.length, found: Object.keys(found).length, added };
}

/**
 * The published file with kept ESPN finals filling its gaps.
 *
 * Applied at grading time rather than at publish time, so it covers both ways
 * scores reach the grader: the ingest endpoint handing over a fresh file, and
 * the cron reading the last one out of KV.
 */
export async function withEspn(env, season, base, league = DEFAULT) {
  if (!env.SCORES) return base;
  const held = await env.SCORES.get(espnKey(season, league), "json");
  if (!held || !held.games) return base;
  const games = { ...(base.games || {}) };
  let filled = 0;
  for (const [id, triple] of Object.entries(held.games)) {
    const v = games[id];
    if (Array.isArray(v) && v[2] && v[0] != null && v[1] != null) continue;
    games[id] = triple;
    filled++;
  }
  if (filled) console.log(`espn: filled ${filled} game(s) the publisher lacks`);
  return { ...base, games };
}
