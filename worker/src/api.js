// The handlers. One file, because they share a small amount of context and
// splitting eight of them across eight files buys nothing but imports.
//
// Every response shape here is fixed by tiebreaker/site_pickem/app.js, which
// was built and verified against a stub of exactly these endpoints. Where a
// field looks redundant it is usually because the client reads it — `weeks` on
// the leaderboard is the count to enumerate, distinct from `week`, which is
// the one this response is for.

import { normalize, validate } from "./names.js";
import { ulid, hmac } from "./crypto.js";
import * as session from "./session.js";
import * as ratelimit from "./ratelimit.js";
import { currentWeek, isLocked, readSlate } from "./slate.js";
import { chalk, history, room } from "./scoring.js";
import * as handicap from "./handicap.js";
import { rankedEntryBy } from "./scoring.js";
import * as L from "./league.js";

export const json = (data, status = 200, headers = {}) =>
  new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      // Everything here is per-viewer or per-second. The one exception sets
      // its own header below.
      "Cache-Control": "no-store",
      Vary: "Cookie",
      // None of this belongs in an index. The pages that describe the game
      // are static and indexable; the JSON behind them is not.
      "X-Robots-Tag": "noindex",
      ...headers,
    },
  });

export const fail = (error, status = 400, extra = {}) =>
  json({ error, ...extra }, status);

const RENAME_DAYS = 30;

function season(env) {
  return L.seasonOf(env, L.DEFAULT);
}

/** A week from the query string, or the current one. */
async function weekParam(env, url, s, lg = L.DEFAULT) {
  const raw = url.searchParams.get("week");
  if (raw != null && raw !== "") {
    const n = Number(raw);
    // 0 is a real week, not a missing one: see the cron's note in index.js.
    if (!Number.isInteger(n) || n < 0 || n > 25) return null;
    return n;
  }
  return currentWeek(env, s, lg);
}

// ------------------------------------------------------------------- me

export async function getMe(env, user) {
  if (!user) return fail("unauthenticated", 401);
  const row = await env.DB.prepare(
    `SELECT id, display_name, status, team FROM users WHERE id = ?`)
    .bind(user.userId).first();
  if (!row) return fail("unauthenticated", 401);
  const { results } = await env.DB.prepare(
    `SELECT provider, linked_at FROM identities WHERE user_id = ?`)
    .bind(user.userId).all();
  return json({
    user_id: row.id,
    display_name: row.display_name,
    // The client shows the name form on this alone, so it must be a boolean
    // about the account rather than about this request.
    needs_name: !row.display_name,
    status: row.status,
    team: row.team || null,
    identities: results || [],
  });
}

export async function patchMe(env, user, body) {
  if (!user) return fail("unauthenticated", 401);
  // index.js refuses a body that failed to parse; this refuses one that
  // parsed to something other than an object. `"team" in "a string"` throws,
  // and that TypeError was a 500 for a request that was simply malformed.
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return fail("bad_json", 400);
  }

  // Team is a display preference, not an identity: no cooldown, no history,
  // no uniqueness. It only tints your own rows.
  //
  // Metered anyway, and it was not. This branch returns before the rename
  // limiter below it, which made it the only write on the Worker that anybody
  // signed in could repeat without bound — picks are 30/hr, renames 5/day,
  // sign-ins 20/hr, and this was unlimited UPDATEs against a D1 whose daily
  // write allowance is shared with the picks that are the actual product. The
  // cost of abusing it was one sign-in.
  //
  // Its own bucket rather than borrowing "rename": a person genuinely does
  // change their team a few times while looking at the colors, and spending
  // the five-a-day rename budget on that would refuse them a NAME. Generous
  // enough that nobody legitimate meets it, small enough that it is not a
  // write amplifier.
  if ("team" in body && !("display_name" in body)) {
    const t = body.team == null || body.team === "" ? null : String(body.team);
    if (t && t.length > 60) return fail("team_unknown", 400);
    const trl = await ratelimit.take(env, "team", user.userId);
    if (!trl.ok) return fail("rate_limited", 429, { retry_after: trl.retryAfter });
    await env.DB.prepare(`UPDATE users SET team = ? WHERE id = ?`)
      .bind(t, user.userId).run();
    return json({ team: t });
  }

  const v = validate(body.display_name);
  if (!v.ok) return fail(v.error, 400);

  const row = await env.DB.prepare(
    `SELECT display_name, name_changed_at FROM users WHERE id = ?`)
    .bind(user.userId).first();
  const now = Math.floor(Date.now() / 1000);

  // The cooldown applies to a CHANGE, never to choosing a name for the first
  // time — an account that cannot be named is an account that cannot play.
  if (row && row.display_name && row.name_changed_at &&
      now - row.name_changed_at < RENAME_DAYS * 86400) {
    return fail("rename_cooldown", 429,
                { retry_after: row.name_changed_at + RENAME_DAYS * 86400 - now });
  }

  const rl = await ratelimit.take(env, "rename", user.userId, now);
  if (!rl.ok) return fail("rename_cooldown", 429, { retry_after: rl.retryAfter });

  try {
    await env.DB.batch([
      env.DB.prepare(
        `UPDATE users SET display_name = ?, display_norm = ?,
                          name_changed_at = ? WHERE id = ?`)
        .bind(v.display, v.norm, now, user.userId),
      // The trail, so a banned name cannot be laundered through a rename and
      // quietly reclaimed later.
      env.DB.prepare(
        `INSERT OR REPLACE INTO name_history
           (user_id, display_norm, display_name, set_at)
         VALUES (?, ?, ?, ?)`).bind(user.userId, v.norm, v.display, now),
    ]);
  } catch (e) {
    // The unique index on display_norm is what actually decides this, not a
    // SELECT beforehand — two people can pass the same check at the same
    // time and both see the name free.
    //
    // Matched on the column SQLite actually names — "UNIQUE constraint
    // failed: users.display_norm" — and not on /constraint/ at large. The
    // broad version reported "name taken" for every constraint in the batch,
    // which is how a NOT NULL failure elsewhere in the same statement spent
    // a while convincingly impersonating a collision.
    if (/UNIQUE.*users\.display_norm/i.test(String(e.message || e))) {
      return fail("name_taken", 409);
    }
    throw e;
  }
  return json({ display_name: v.display });
}

/**
 * Delete an account.
 *
 * Identities and sessions go; the picks stay, attached to a user renamed
 * `deleted-<suffix>`. A public board that develops holes where people left is
 * worse than one with pseudonymous rows, and every other player's rank depends
 * on those games having been picked. This is a real limit on erasure and it is
 * stated plainly in privacy.html rather than left to be discovered.
 *
 * The sessions' own address hashes are cleared too, and that was missing. This
 * function has always cleared users.signup_ip_hash — the one privacy.html
 * names — while sessions carried up to thirty days of their own, keyed to a
 * user_id that deliberately survives with its picks. "What is deleted is every
 * link between those picks and you" has to include that one.
 */
export async function deleteMe(env, user) {
  if (!user) return fail("unauthenticated", 401);
  const now = Math.floor(Date.now() / 1000);
  const anon = `deleted-${user.userId.slice(-6).toLowerCase()}`;
  await env.DB.batch([
    env.DB.prepare(`DELETE FROM identities WHERE user_id = ?`).bind(user.userId),
    env.DB.prepare(
      // A ban outlives the account. This set everybody to 'active', which put a
      // banned player's picks back on the public boards for pressing delete.
      `UPDATE users SET display_name = ?, display_norm = ?,
                        status = CASE WHEN status IN ('banned', 'shadowbanned')
                                      THEN status ELSE 'active' END,
                        signup_ip_hash = NULL, signup_asn = NULL
        WHERE id = ?`).bind(anon, anon, user.userId),
    // Every name they went by, which was the link left standing: the rows are
    // keyed to the same id the kept picks are.
    env.DB.prepare(`DELETE FROM name_history WHERE user_id = ?`)
      .bind(user.userId),
    env.DB.prepare(
      `UPDATE sessions SET ip_hash = NULL, ua_hash = NULL WHERE user_id = ?`)
      .bind(user.userId),
    env.DB.prepare(
      `INSERT INTO audit_log (at, actor, action, subject)
       VALUES (?, ?, 'account_deleted', ?)`)
      .bind(now, user.userId, user.userId),
  ]);
  await session.revokeAll(env, user.userId);
  return json({ deleted: true, display_name: anon });
}

// ---------------------------------------------------------------- slate

export async function getSlate(env, url) {
  const lg = L.fromUrl(url);
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const week = await weekParam(env, url, s, lg);
  if (week == null) return fail("no_slate", 404);
  const slate = await readSlate(env, s, week, lg);
  if (!slate) return fail("no_slate", 404);
  return json(slate);
}

// ---------------------------------------------------------------- picks

export async function getPicks(env, user, url) {
  if (!user) return fail("unauthenticated", 401);
  const lg = L.fromUrl(url);
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const week = await weekParam(env, url, s, lg);
  if (week == null) return fail("no_slate", 404);

  const w = await env.DB.prepare(
    `SELECT lock_at FROM weeks WHERE league = ? AND season = ? AND week = ?`)
    .bind(lg, s, week).first();
  const { results } = await env.DB.prepare(
    `SELECT game_id, side FROM picks
      WHERE league = ? AND user_id = ? AND season = ? AND week = ?`)
    .bind(lg, user.userId, s, week).all();

  const picks = {};
  for (const r of results || []) picks[r.game_id] = r.side;
  if (!L.perGame(lg)) {
    return json({ season: s, week, locked: isLocked(w),
                  lock_at: w ? w.lock_at : null, picks });
  }
  // Basketball: each game locks at its own tip, so the card says which have.
  const ko = await env.DB.prepare(
    `SELECT game_id, kickoff_at FROM slate_games
      WHERE league = ? AND season = ? AND week = ?`)
    .bind(lg, s, week).all();
  const now = Math.floor(Date.now() / 1000);
  const all = ko.results || [];
  const started = all.filter((g) => g.kickoff_at <= now).map((g) => g.game_id);
  return json({ season: s, week, lock_at: w ? w.lock_at : null, picks,
                locked: all.length > 0 && started.length === all.length,
                per_game: true, started });
}

/**
 * Replace the whole card, in one transaction.
 *
 * Not a per-game PATCH, and the difference matters more than it looks. A
 * whole-slate replace is idempotent, it cannot leave half a card saved when
 * the lock lands mid-request, and "what did you submit" is a single row-set
 * rather than a sequence to be reconstructed.
 *
 * The lock is checked twice on purpose: cheaply here, so the ordinary case is
 * a clean 409 before anything is touched, and again by the triggers inside the
 * batch, which is what catches a request that crosses the boundary in flight.
 */
export async function putPicks(env, user, body) {
  if (!user) return fail("unauthenticated", 401);

  // A pick is only worth storing if it can appear on the board with a name
  // beside it, and the board is the whole product. Enforced here rather than
  // trusted to the client, which is the half of it that can be skipped.
  const who = await env.DB.prepare(
    `SELECT display_name FROM users WHERE id = ?`).bind(user.userId).first();
  if (!who || !who.display_name) return fail("no_display_name", 403);

  const lg = L.parse(body.league);
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const week = Number(body.week);
  if (!Number.isInteger(week)) return fail("bad_week", 400);
  if (body.season != null && Number(body.season) !== s) {
    return fail("bad_season", 400);
  }
  const picks = body.picks;
  if (!picks || typeof picks !== "object" || Array.isArray(picks)) {
    return fail("bad_picks", 400);
  }
  if (Object.keys(picks).length > 40) return fail("too_many_picks", 400);

  const rl = await ratelimit.take(env, "picks", user.userId);
  if (!rl.ok) return fail("rate_limited", 429, { retry_after: rl.retryAfter });

  const w = await env.DB.prepare(
    `SELECT lock_at FROM weeks WHERE league = ? AND season = ? AND week = ?`)
    .bind(lg, s, week).first();
  if (!w) return fail("no_slate", 404);
  const each = L.perGame(lg);
  if (!each && isLocked(w)) return lockedNow(env, user, s, week, lg);

  const now = Math.floor(Date.now() / 1000);
  const { results: games } = await env.DB.prepare(
    `SELECT game_id, spread_x2, kickoff_at FROM slate_games
      WHERE league = ? AND season = ? AND week = ? AND spread_x2 IS NOT NULL`)
    .bind(lg, s, week).all();
  // Basketball replaces only the games still to tip: a pick on a game under
  // way is a finished fact, kept as it was whatever this card says about it.
  // Football's whole card locks at once, so for it every game is open here.
  const open = (games || []).filter((g) => !each || g.kickoff_at > now);
  if (each && !open.length) return lockedNow(env, user, s, week, lg);
  const line = new Map(open.map((g) => [String(g.game_id), g.spread_x2]));

  const holes = open.map(() => "?").join(",");
  const stmts = [env.DB.prepare(
    `DELETE FROM picks
      WHERE league = ? AND user_id = ? AND season = ? AND week = ?` +
    (each ? ` AND game_id IN (${holes})` : ""))
    .bind(lg, user.userId, s, week,
          ...(each ? open.map((g) => g.game_id) : []))];

  for (const [gid, side] of Object.entries(picks)) {
    if (side !== "home" && side !== "away") return fail("bad_side", 400);
    // A game with no line is not an error to send — the client renders the
    // whole slate — but it is never stored.
    if (!line.has(gid)) continue;
    stmts.push(env.DB.prepare(
      `INSERT INTO picks (league, user_id, season, week, game_id, side,
                          spread_x2, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`)
      .bind(lg, user.userId, s, week, Number(gid), side, line.get(gid), now,
            now));
  }

  try {
    await env.DB.batch(stmts);
  } catch (e) {
    const msg = String(e.message || e);
    // The triggers speak in these words. Mapping them back to 409 rather than
    // letting them surface as a 500 is what makes the client's "the week
    // locked while you were picking" path work.
    if (/week_locked|game_started/.test(msg)) {
      return lockedNow(env, user, s, week, lg);
    }
    if (/unpickable_or_stale_line/.test(msg)) return fail("stale_line", 409);
    throw e;
  }
  return json({ saved: true, count: stmts.length - 1 });
}

/**
 * The 409 the client is written to handle: it repaints every radio from
 * `picks` here, because its own optimistic state is now a lie.
 */
async function lockedNow(env, user, s, week, lg = L.DEFAULT) {
  const { results } = await env.DB.prepare(
    `SELECT game_id, side FROM picks
      WHERE league = ? AND user_id = ? AND season = ? AND week = ?`)
    .bind(lg, user.userId, s, week).all();
  const picks = {};
  for (const r of results || []) picks[r.game_id] = r.side;
  return fail("locked", 409, { picks });
}

// ------------------------------------------------------------- survivor

/**
 * Your whole survivor season in one response: this week's pick, every team
 * you have spent, and where you stand. The client draws the entire page
 * from this plus /api/slate, which it is already fetching.
 *
 * `standing` is the materialised row and can lag a brand-new entrant by one
 * scoring run; `used` is live. The client treats no-standing-yet as "in".
 */
export async function getSurvivor(env, user, url) {
  if (!user) return fail("unauthenticated", 401);
  const lg = L.fromUrl(url);
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const week = await weekParam(env, url, s, lg);
  if (week == null) return fail("no_slate", 404);

  const w = await env.DB.prepare(
    `SELECT lock_at FROM weeks WHERE league = ? AND season = ? AND week = ?`)
    .bind(lg, s, week).first();

  const pick = await env.DB.prepare(
    `SELECT game_id, team FROM survivor_picks
      WHERE league = ? AND user_id = ? AND season = ? AND week = ?`)
    .bind(lg, user.userId, s, week).first();

  // Every pick of the season with its outcome, the ungraded ones NULL. This
  // is what disables spent teams on the picker, so it must come from the
  // picks themselves rather than the board — a pick made ten seconds ago is
  // already a team you cannot pick again.
  const { results: used } = await env.DB.prepare(
    `SELECT p.week, p.game_id, p.team, s.outcome
       FROM survivor_picks p
       LEFT JOIN survivor_scores s
         ON s.league = p.league AND s.user_id = p.user_id
        AND s.season = p.season AND s.week = p.week
      WHERE p.league = ? AND p.user_id = ? AND p.season = ?
      ORDER BY p.week`).bind(lg, user.userId, s).all();

  const standing = await env.DB.prepare(
    `SELECT wins, alive, entered_week, out_week, out_reason, rank
       FROM survivor_board WHERE league = ? AND season = ? AND user_id = ?`)
    .bind(lg, s, user.userId).first();

  // The chalk a late joiner starts without, and whether joining is still a
  // game at all. Live like `used`, and for the same reason: it decides what
  // the picker grays out, so it cannot come from a materialised row.
  const roster = await handicap.rosterFor(env, s, user.userId, week, lg);

  // Whether this week is a contest at all — the same answer for everybody, and
  // the client needs it to explain an empty picker rather than render one that
  // refuses. See MIN_SURVIVOR_TEAMS.
  const choices = await handicap.pickableCount(env, s, week, lg);

  return json({
    season: s, week,
    // SURVIVOR'S OWN LOCK, which is not the card's. isLocked(w) is the first
    // kickoff and shuts the pick'em; survivor stays open game by game until
    // the last one starts, so reporting the card's deadline here would grey
    // out games a player can still legally pick.
    locked: await survivorWeekClosed(env, s, week, lg),
    lock_at: w ? w.lock_at : null,
    pickable_teams: choices,
    no_contest: choices < handicap.MIN_SURVIVOR_TEAMS,
    min_teams: handicap.MIN_SURVIVOR_TEAMS,
    pick: pick || null,
    used: used || [],
    standing: standing || null,
    entered_week: roster.entered_week,
    joining: roster.joining,
    burned: roster.burned,
    join_closed: roster.closed,
    ranked: roster.entered_week <= rankedEntryBy(env),
    ranked_entry_by: rankedEntryBy(env),
  });
}

/**
 * Set (or clear) the week's one pick. `{week, game_id, team}` to pick,
 * `{week, team: null}` to withdraw before the lock.
 *
 * Same shape as putPicks: the cheap checks run here for clean errors, and
 * the triggers inside the write are what actually hold the line — the lock,
 * team-in-game, and no-reuse are all enforced by 0003 whatever this code
 * does. Elimination is the one rule refused here alone, because it is a
 * derived fact the recompute owns; a pick that slips through the staleness
 * window is ignored by the walk, not resurrected by it.
 */
export async function putSurvivorPick(env, user, body) {
  if (!user) return fail("unauthenticated", 401);

  const who = await env.DB.prepare(
    `SELECT display_name FROM users WHERE id = ?`).bind(user.userId).first();
  if (!who || !who.display_name) return fail("no_display_name", 403);

  const lg = L.parse(body.league);
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const week = Number(body.week);
  if (!Number.isInteger(week)) return fail("bad_week", 400);
  if (body.season != null && Number(body.season) !== s) {
    return fail("bad_season", 400);
  }

  const rl = await ratelimit.take(env, "picks", user.userId);
  if (!rl.ok) return fail("rate_limited", 429, { retry_after: rl.retryAfter });

  const w = await env.DB.prepare(
    `SELECT lock_at FROM weeks WHERE league = ? AND season = ? AND week = ?`)
    .bind(lg, s, week).first();
  if (!w) return fail("no_slate", 404);
  // NOT isLocked(w). That is the pick'em's deadline — the first kickoff of the
  // week — and survivor no longer shares it: a game that has not started is
  // still pickable however long ago the week's opener kicked. What closes the
  // week here is its LAST kickoff, and past that there is nothing left to
  // choose between.
  if (await survivorWeekClosed(env, s, week, lg)) {
    return survivorLockedNow(env, user, s, week, lg);
  }

  // A week with one legal team is not a survivor week, and taking a pick on it
  // would cost a team for a choice that was never offered. Refused here rather
  // than by a trigger because the reason has to reach the player: the database
  // has no way to say "this week is not a contest, and sitting it out costs
  // you nothing".
  //
  // Nothing else has to change for the week to disappear. entered_week is
  // MIN(week) over a player's own picks and the scoring walk only visits weeks
  // at or after it, so a week nobody can pick in is a week nobody is judged
  // on — no miss, no elimination, no special case in the recompute.
  const choices = await handicap.pickableCount(env, s, week, lg);
  if (choices < handicap.MIN_SURVIVOR_TEAMS) {
    return fail("no_contest", 409,
                { pickable_teams: choices,
                  min_teams: handicap.MIN_SURVIVOR_TEAMS });
  }

  const standing = await env.DB.prepare(
    `SELECT alive, out_week, out_reason FROM survivor_board
      WHERE league = ? AND season = ? AND user_id = ?`)
    .bind(lg, s, user.userId).first();
  if (standing && !standing.alive) {
    return fail("eliminated", 409,
                { out_week: standing.out_week, out_reason: standing.out_reason });
  }

  const now = Math.floor(Date.now() / 1000);

  if (body.team == null || body.team === "") {
    try {
      await env.DB.prepare(
        `DELETE FROM survivor_picks
          WHERE league = ? AND user_id = ? AND season = ? AND week = ?`)
        .bind(lg, user.userId, s, week).run();
    } catch (e) {
      const m = String(e.message || e);
      if (/game_started|week_locked/.test(m)) {
        return survivorLockedNow(env, user, s, week, lg);
      }
      throw e;
    }
    return json({ saved: true, pick: null });
  }

  const gameId = Number(body.game_id);
  const team = String(body.team);
  if (!Number.isInteger(gameId)) return fail("bad_game", 400);

  // The friendly version of survivor_in_game: a 400 with a reason beats a
  // trigger message, and reading the slate row first also confirms the game
  // belongs to this week rather than to some other slate.
  const g = await env.DB.prepare(
    `SELECT home, away, spread_x2, b12, kickoff_at FROM slate_games
      WHERE league = ? AND season = ? AND week = ? AND game_id = ?`)
    .bind(lg, s, week, gameId).first();
  if (!g) return fail("no_such_game", 400);
  // NO LINE REQUIRED HERE, unlike the pick'em above. A survivor pick is a team
  // to win outright, so the number is not part of it; the rules page has said
  // the card shows every game a Big 12 team plays since the pool opened, and
  // this line was quietly making that untrue for FCS visitors. 0012 dropped
  // the matching condition from survivor_in_game_insert/_update.
  // This game specifically. survivor_locked_insert would refuse it anyway, but
  // a trigger cannot say WHICH game had already kicked off, and with per-game
  // locks that is the only thing the player needs to hear.
  if (g.kickoff_at != null && g.kickoff_at <= now) {
    return fail("game_started", 409,
                { game_id: gameId, kickoff_at: g.kickoff_at });
  }
  if (team !== g.home && team !== g.away) return fail("not_in_game", 400);
  // Conference teams only. A visiting non-conference side plays a Big 12 team
  // once all season, so spending one would cost nothing and the pool would be
  // survived on borrowed opponents rather than on a roster.
  if (!handicap.isPickable(g, team)) return fail("not_in_conference", 400);

  // The handicap. Checked here rather than in a trigger because it depends on
  // the whole prior slate rather than on the row being written, and because
  // the refusal has to name the teams — "you joined at week six, so the chalk
  // of weeks one to five is already spent" is the entire point of it.
  const roster = await handicap.rosterFor(env, s, user.userId, week, lg);
  if (roster.joining && roster.closed) {
    return fail("join_closed", 409,
                { usable: roster.usable, min_usable: handicap.MIN_USABLE });
  }
  if (roster.burned.some((b) => b.team === team)) {
    return fail("team_spent_before_entry", 409, {
      entered_week: roster.entered_week,
      burned: roster.burned.map((b) => b.team),
    });
  }

  try {
    await env.DB.prepare(
      `INSERT INTO survivor_picks
         (league, user_id, season, week, game_id, team, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(league, user_id, season, week) DO UPDATE SET
         game_id = excluded.game_id,
         team = excluded.team,
         updated_at = excluded.updated_at`)
      .bind(lg, user.userId, s, week, gameId, team, now, now).run();
  } catch (e) {
    const msg = String(e.message || e);
    // 0010 renamed these from week_locked to game_started. Both are matched:
    // the string is what a database emits, not what this code chose, and a
    // deploy that lands before its migration would otherwise 500.
    if (/game_started/.test(msg)) return fail("game_started", 409, { game_id: gameId });
    if (/week_locked/.test(msg)) return survivorLockedNow(env, user, s, week, lg);
    if (/survivor_team_reused/.test(msg)) return fail("team_used", 409);
    if (/survivor_not_in_game/.test(msg)) return fail("not_in_game", 400);
    throw e;
  }
  return json({ saved: true, pick: { game_id: gameId, team } });
}

/** The survivor 409: what the database recorded at the lock, for repainting. */
async function survivorLockedNow(env, user, s, week, lg = L.DEFAULT) {
  const pick = await env.DB.prepare(
    `SELECT game_id, team FROM survivor_picks
      WHERE league = ? AND user_id = ? AND season = ? AND week = ?`)
    .bind(lg, user.userId, s, week).first();
  return fail("locked", 409, { pick: pick || null });
}

/**
 * When every pickable game of a week has kicked off.
 *
 * The moment nobody can still be choosing — which is what survivor reveal and
 * the missed-week judgement both hang on now that picks lock per game rather
 * than per week. isLocked() answers a different question: whether the FIRST
 * game has started, which is when the pick'em card closes.
 */
async function survivorWeekClosed(env, season_, week, lg = L.DEFAULT) {
  const row = await env.DB.prepare(
    `SELECT MAX(kickoff_at) AS last FROM slate_games
      WHERE league = ? AND season = ? AND week = ?`)
    .bind(lg, season_, week).first();
  return !!(row && row.last != null &&
            row.last <= Math.floor(Date.now() / 1000));
}

/**
 * The survivor board. Public and cacheable, same regime as the leaderboard:
 * active accounts only, recomputed by the cron, identical for every reader.
 *
 * Each row carries the player's pick for the current week ONLY once EVERY game
 * of it has kicked off — before that, somebody's survivor pick is exactly the
 * information withholding exists for, doubly so here where a team can only be
 * spent once.
 *
 * THE LAST KICKOFF, NOT THE FIRST, and the difference became load-bearing with
 * 0010. Picks lock per game now, so a player holding an open Friday game is
 * still choosing on Thursday night; revealing the field at the first kickoff
 * would hand them the one thing worth knowing — which teams are already spent
 * — while they could still act on it.
 */
export async function getSurvivorBoard(env, url = null) {
  const lg = url ? L.fromUrl(url) : L.DEFAULT;
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const week = await currentWeek(env, s, lg);

  const { results } = await env.DB.prepare(
    `SELECT b.rank, b.ranked, b.user_id, u.display_name, u.team,
            b.wins, b.alive, b.entered_week, b.out_week, b.out_reason
       FROM survivor_board b JOIN users u ON u.id = b.user_id
      WHERE b.league = ? AND b.season = ? AND u.status = 'active'
      ORDER BY b.ranked DESC, b.rank, u.display_name LIMIT 500`)
    .bind(lg, s).all();

  const rows = results || [];
  let picks = new Map();
  if (week != null) {
    if (await survivorWeekClosed(env, s, week, lg)) {
      const { results: wk } = await env.DB.prepare(
        `SELECT p.user_id, p.team, s2.outcome
           FROM survivor_picks p
           LEFT JOIN survivor_scores s2
             ON s2.league = p.league AND s2.user_id = p.user_id
            AND s2.season = p.season AND s2.week = p.week
          WHERE p.league = ? AND p.season = ? AND p.week = ?`)
        .bind(lg, s, week).all();
      picks = new Map((wk || []).map((r) => [r.user_id, r]));
    }
  }

  // Which team ended each run, and the tally of them. In a survivor pool the
  // upsets are the story — a board that says twelve people went out in week
  // four without saying who beat them is withholding the interesting half.
  const { results: outs } = await env.DB.prepare(
    `SELECT p.user_id, p.team, p.week
       FROM survivor_picks p
       JOIN survivor_board b ON b.league = p.league AND b.season = p.season
                            AND b.user_id = p.user_id
      WHERE p.league = ? AND p.season = ? AND b.alive = 0
        AND b.out_week = p.week AND b.out_reason = 'loss'`)
    .bind(lg, s).all();
  const outTeam = new Map((outs || []).map((r) => [r.user_id, r.team]));

  const tally = new Map();
  for (const r of outs || []) {
    const k = `${r.week}|${r.team}`;
    tally.set(k, (tally.get(k) || 0) + 1);
  }
  const graveyard = [...tally.entries()]
    .map(([k, n]) => ({ week: Number(k.split("|")[0]),
                        team: k.split("|")[1], ended: n }))
    .sort((a, b) => b.ended - a.ended || a.week - b.week);

  // Every team each entrant has spent, in the order they spent it.
  //
  // WHAT A SURVIVOR POOL IS ACTUALLY ABOUT. Which teams your rivals have
  // already burned is the information late-season decisions turn on, and every
  // pool that runs this game publishes it. Withholding it made this the only
  // survivor pool where you could not see the board you were playing against.
  //
  // CLOSED WEEKS ONLY, which is the same rule that governs `pick` above: a
  // week is public once nobody can still be choosing in it. Joining the two
  // would be the leak — an open week's picks appearing here a column away from
  // the ones deliberately withheld.
  const { results: history } = await env.DB.prepare(
    `WITH closed AS (
       SELECT w.week FROM weeks w
        WHERE w.league = ? AND w.season = ?
          AND (SELECT MAX(g.kickoff_at) FROM slate_games g
                WHERE g.league = w.league AND g.season = w.season
                  AND g.week = w.week) <= ?)
     SELECT p.user_id, p.week, p.team
       FROM survivor_picks p JOIN closed c ON c.week = p.week
      WHERE p.league = ? AND p.season = ?
      ORDER BY p.user_id, p.week`)
    .bind(lg, s, Math.floor(Date.now() / 1000), lg, s).all();
  const used = new Map();
  for (const h of history || []) {
    if (!used.has(h.user_id)) used.set(h.user_id, []);
    used.get(h.user_id).push({ week: h.week, team: h.team });
  }

  let alive = 0, missed = 0, unranked = 0;
  for (const r of rows) {
    if (r.alive) alive++;
    else if (r.out_reason === "missed") missed++;
    if (!r.ranked) unranked++;
  }
  return json({
    season: s, week,
    entrants: rows.length, alive, missed, unranked,
    ranked_entry_by: rankedEntryBy(env),
    graveyard,
    computed_at: Math.floor(Date.now() / 1000),
    rows: rows.map((r) => {
      const p = picks.get(r.user_id);
      return { ...r, out_team: outTeam.get(r.user_id) || null,
               used: used.get(r.user_id) || [],
               pick: p ? { team: p.team, outcome: p.outcome } : null };
    }),
  }, 200, {
    "Cache-Control": "public, max-age=0, s-maxage=60",
    Vary: "",
  });
}

// ---------------------------------------------------------- leaderboard

export async function getBoard(env, url) {
  const lg = L.fromUrl(url);
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const raw = url.searchParams.get("week");
  const week = raw ? Number(raw) : null;
  if (raw && !Number.isInteger(week)) return fail("bad_week", 400);

  const table = week == null ? "leaderboard_season" : "leaderboard_week";
  const where = week == null ? `b.league = ? AND b.season = ?`
                             : `b.league = ? AND b.season = ? AND b.week = ?`;
  const bind = week == null ? [lg, s] : [lg, s, week];

  const { results } = await env.DB.prepare(
    `SELECT b.rank, b.user_id, u.display_name, u.team,
            b.w, b.l, b.p, b.v, b.pct
       FROM ${table} b JOIN users u ON u.id = b.user_id
      WHERE ${where}
      -- Ties share a rank, so the name is what makes the order among them
      -- stable across requests rather than whatever the planner returns.
      ORDER BY b.rank, u.display_name LIMIT 500`).bind(...bind).all();

  // How many weeks there are to CHOOSE from, which is not the same as which
  // one this response is for. The season view is for no week at all, and a
  // client reading `week` there has nothing to enumerate.
  const wk = await env.DB.prepare(
    `SELECT GROUP_CONCAT(week) AS list FROM
       (SELECT DISTINCT week FROM leaderboard_week
         WHERE league = ? AND season = ? ORDER BY week)`)
    .bind(lg, s).first();

  return json({
    // The weeks that HAVE a board, rather than a count of them. A count only
    // works if the numbering starts at one and has no gaps, and this season
    // starts at zero.
    season: s, week,
    weeks: wk && wk.list ? wk.list.split(",").map(Number) : [],
    computed_at: Math.floor(Date.now() / 1000),
    chalk: await chalk(env, s, week, lg),
    room: await room(env, s, week, lg),
    rows: results || [],
  }, 200, {
    // The one cacheable endpoint on the API: identical for every reader, and
    // recomputed on a cron rather than on demand.
    "Cache-Control": "public, max-age=0, s-maxage=60",
    Vary: "",
  });
}

// ------------------------------------------------------------ consensus

/**
 * What the room did — and only once nobody can act on it.
 *
 * Served for public pages (a game preview, the schedule cards), so the
 * unlocked case must return nothing at all rather than an empty-looking
 * something. The SQL filters on the week's lock, not on the caller.
 */
export async function getConsensus(env, url) {
  const lg = L.fromUrl(url);
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const ids = (url.searchParams.get("games") || "")
    .split(",").map((x) => Number(x.trim()))
    .filter((n) => Number.isInteger(n) && n > 0).slice(0, 40);
  if (!ids.length) return json({ games: {} });

  const now = Math.floor(Date.now() / 1000);
  const holes = ids.map(() => "?").join(",");
  const { results } = await env.DB.prepare(
    `SELECT p.game_id,
            SUM(p.side = 'home') AS home,
            SUM(p.side = 'away') AS away
       FROM picks p
       JOIN weeks w ON w.league = p.league AND w.season = p.season
                   AND w.week = p.week
       JOIN slate_games g ON g.league = p.league AND g.season = p.season
                         AND g.week = p.week AND g.game_id = p.game_id
      WHERE p.league = ? AND p.season = ?
        -- Football's room opens at the week's lock, basketball's game by game.
        AND ${L.perGame(lg) ? "g.kickoff_at <= ?"
                            : "w.lock_at IS NOT NULL AND w.lock_at <= ?"}
        AND p.game_id IN (${holes})
      GROUP BY p.game_id`).bind(lg, s, now, ...ids).all();

  const games = {};
  for (const r of results || []) {
    games[r.game_id] = { home: r.home || 0, away: r.away || 0 };
  }
  return json({ games }, 200, {
    "Cache-Control": "public, max-age=0, s-maxage=120", Vary: "",
  });
}

// ------------------------------------------------------------ public odds

export async function getUserPicks(env, url, userId) {
  const lg = L.fromUrl(url);
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const raw = url.searchParams.get("week");
  const week = raw ? Number(raw) : await currentWeek(env, s, lg);
  if (!Number.isInteger(week)) return fail("bad_week", 400);

  const w = await env.DB.prepare(
    `SELECT lock_at FROM weeks WHERE league = ? AND season = ? AND week = ?`)
    .bind(lg, s, week).first();
  // Before the lock, one player's card is exactly the information the lock
  // exists to withhold. Basketball's first tip is the week's lock_at, so the
  // same test opens the card there, and the query below then shows only the
  // games that have tipped.
  if (!isLocked(w)) return fail("not_yet_public", 403);
  const tipped = L.perGame(lg)
    ? ` AND p.game_id IN (SELECT game_id FROM slate_games
                           WHERE league = p.league AND season = p.season
                             AND week = p.week AND kickoff_at <= unixepoch())`
    : "";

  const u = await env.DB.prepare(
    `SELECT display_name, status FROM users WHERE id = ?`).bind(userId).first();
  if (!u || u.status === "banned") return fail("no_such_user", 404);

  const { results } = await env.DB.prepare(
    `SELECT p.game_id, p.side, p.spread_x2, s.outcome
       FROM picks p
       LEFT JOIN pick_scores s ON s.league = p.league AND s.user_id = p.user_id
                              AND s.season = p.season AND s.week = p.week
                              AND s.game_id = p.game_id
      WHERE p.league = ? AND p.user_id = ? AND p.season = ? AND p.week = ?` +
    tipped).bind(lg, userId, s, week).all();

  return json({ user_id: userId, display_name: u.display_name,
                season: s, week, picks: results || [] });
}

/**
 * Everybody's card for one week, side by side.
 *
 * The plural of getUserPicks above, and it is a separate handler rather than a
 * loop over that one because a grid of thirty players would otherwise be
 * thirty requests, each re-asking the same lock question about the same week.
 *
 * SAME GATE, AND IT IS THE ONLY ONE THAT MATTERS HERE. The pick'em freezes the
 * whole slate at its first kickoff, so past the lock nobody can still be
 * choosing and every pick in the week is a finished fact. Before it, this page
 * is precisely what the lock exists to withhold, and worse than the
 * consensus, which at least anonymises the room. Survivor's closed-week rule
 * is a different question and deliberately not reused: picks lock per game
 * there, so its week is still open after the first kickoff. This one is not.
 *
 * THE DEFAULT WEEK IS THE LATEST CLOSED ONE, not the current one. A grid is by
 * definition about weeks that have finished being picked, so answering "the
 * week in play" with a 403 every Wednesday would make the page's own front
 * door an error. An explicit ?week= on an open week still gets the 403: asking
 * for it is a different act from landing on the page.
 *
 * ACTIVE ACCOUNTS ONLY, the same population as the leaderboard and the
 * survivor board. A provisional account's picks are scored and counted and are
 * not published until it has completed a scored week; letting them appear here
 * with a name beside them would make this the way around a rule the board
 * spends a paragraph explaining.
 *
 * NO OUTCOMES. The client already holds the slate, since it needs the
 * kickoffs, the lines and the results to draw the columns at all, and a pick's
 * outcome is its side read against that game's `ats`. Sending pick_scores as
 * well would be a second copy of the same judgement, free to disagree with the
 * first on a week that has locked but not yet been scored.
 */
export async function getGrid(env, url) {
  const lg = L.fromUrl(url);
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const now = Math.floor(Date.now() / 1000);

  // The weeks that have closed, which is both the answer to "which week is
  // this page about" and the list the week selector is built from. Asked once
  // and used twice; a client that had to infer it from the leaderboard would
  // get the SCORED weeks, which is a different and later set: a week is
  // readable here the moment it locks, hours before anything is graded.
  const { results: shut } = await env.DB.prepare(
    `SELECT week FROM weeks
      WHERE league = ? AND season = ? AND lock_at IS NOT NULL AND lock_at <= ?
      ORDER BY week`).bind(lg, s, now).all();
  const weeks = (shut || []).map((r) => r.week);

  const raw = url.searchParams.get("week");
  const week = raw ? Number(raw)
                   : (weeks.length ? weeks[weeks.length - 1] : null);
  if (raw && !Number.isInteger(week)) return fail("bad_week", 400);
  // Nothing has closed yet: the season has not started, or its first week is
  // still open. The selector list rides along so the page can say which weeks
  // there will be rather than merely failing.
  if (week == null) return fail("not_yet_public", 403, { weeks });

  const w = await env.DB.prepare(
    `SELECT lock_at FROM weeks WHERE league = ? AND season = ? AND week = ?`)
    .bind(lg, s, week).first();
  if (!w) return fail("no_slate", 404);
  if (!isLocked(w)) return fail("not_yet_public", 403, { weeks });

  // Basketball reveals game by game: only picks on games that have tipped.
  const tipped = L.perGame(lg)
    ? ` AND p.game_id IN (SELECT game_id FROM slate_games
                           WHERE league = p.league AND season = p.season
                             AND week = p.week AND kickoff_at <= unixepoch())`
    : "";

  // Everyone with at least one pick in the week, ranked if the week has been
  // scored and alphabetical until it has. A player who sat the week out is
  // left off rather than drawn as a row of dashes: a card nobody filled in is
  // not a reading of what they picked, and the board already reports who is
  // playing the season.
  const { results: players } = await env.DB.prepare(
    `SELECT u.id AS user_id, u.display_name, u.team,
            b.rank, b.w, b.l, b.p, b.pct
       FROM users u
       LEFT JOIN leaderboard_week b
         ON b.league = ? AND b.user_id = u.id AND b.season = ? AND b.week = ?
      WHERE u.status = 'active'
        AND EXISTS (SELECT 1 FROM picks p
                     WHERE p.league = ? AND p.user_id = u.id
                       AND p.season = ? AND p.week = ?${tipped})
      -- Unscored weeks sort last as a block rather than interleaving with
      -- the ranked ones, which is what ordering on b.rank alone does to NULLs.
      ORDER BY b.rank IS NULL, b.rank, u.display_name
      LIMIT 500`).bind(lg, s, week, lg, s, week).all();

  const by = new Map();
  for (const p of players || []) {
    p.picks = {};
    by.set(p.user_id, p);
  }

  // One week of picks is one row per player per game, a few hundred at the
  // sizes this pool runs at. Not itself capped at 500, because the cap belongs
  // to the field above and a pick belonging to nobody in it is dropped here
  // rather than served.
  const { results: picks } = await env.DB.prepare(
    `SELECT p.user_id, p.game_id, p.side
       FROM picks p JOIN users u ON u.id = p.user_id
      WHERE p.league = ? AND p.season = ? AND p.week = ? AND u.status = 'active'` +
    tipped).bind(lg, s, week).all();
  for (const r of picks || []) {
    const p = by.get(r.user_id);
    if (p) p.picks[r.game_id] = r.side;
  }

  return json({ season: s, week, weeks, players: players || [] }, 200, {
    // Public, identical for every reader, and about a week nobody can change.
    // Same regime as the leaderboard.
    "Cache-Control": "public, max-age=0, s-maxage=60",
    Vary: "",
  });
}

/**
 * One player, both games, everything about them that is already public.
 *
 * Reached by clicking a name on The Board, The Grid or The Pool, so the
 * subject is always somebody the site has already named in public. What it
 * adds is the assembly: their season, their week-by-week pick'em card, and the
 * survivor run underneath it, which until now were spread across three pages
 * and readable for nobody but the player themselves.
 *
 * TWO GAMES, TWO REVEAL RULES, AND THEY ARE NOT THE SAME RULE. Getting this
 * wrong is the only way this handler can do harm, so both are stated:
 *
 *   * The pick'em card is public once the week has LOCKED, which is its first
 *     kickoff. The whole slate locks at once, so past that nobody can still be
 *     picking in it and every pick is a finished fact.
 *   * The survivor pick is public once the week has CLOSED, which is its last
 *     kickoff. Picks lock per game there since 0010, so a player holding an
 *     open Friday game is still choosing on Thursday night, and revealing the
 *     field at the first kickoff would hand them the one thing worth knowing.
 *
 * The two are separate queries against separate definitions on purpose. Joined
 * under one week list, the looser rule would quietly govern both.
 *
 * ACTIVE ACCOUNTS ONLY. A provisional account is not on any public board, so
 * it has no page either; a shadowbanned or banned one gets the same answer as
 * a name that was never real. The distinction between them is not this
 * endpoint's to publish.
 *
 * NOTHING PER-VIEWER. A player looking at their own page sees exactly what
 * everybody else sees, including the withholding: their own open week lives on
 * The Card, which is theirs. That is what lets this be cached at the edge.
 */
export async function getUser(env, url, userId) {
  const lg = L.fromUrl(url);
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const now = Math.floor(Date.now() / 1000);

  const u = await env.DB.prepare(
    `SELECT id, display_name, team, status, created_at FROM users WHERE id = ?`)
    .bind(userId).first();
  if (!u || u.status !== "active") return fail("no_such_user", 404);

  // The pick'em's weeks: locked, so the card is finished being played.
  const { results: shut } = await env.DB.prepare(
    `SELECT week FROM weeks
      WHERE league = ? AND season = ? AND lock_at IS NOT NULL AND lock_at <= ?
      ORDER BY week`).bind(lg, s, now).all();
  const weeks = (shut || []).map((r) => r.week);

  const season_ = await env.DB.prepare(
    `SELECT w, l, p, v, pct, rank, weeks_played FROM leaderboard_season
      WHERE league = ? AND season = ? AND user_id = ?`)
    .bind(lg, s, userId).first();

  // Every pick they have made in a week that has locked, with the grade beside
  // it. pick_scores rather than a re-derivation: this endpoint has no slate in
  // hand to derive from, the client draws each week's games from /api/slate
  // anyway, and a week that has locked but not been scored simply has no row
  // here, which is the honest answer for a Saturday afternoon.
  const { results: picks } = weeks.length ? await env.DB.prepare(
    `SELECT p.week, p.game_id, p.side, p.spread_x2, sc.outcome
       FROM picks p
       JOIN weeks w ON w.league = p.league AND w.season = p.season
                   AND w.week = p.week
       LEFT JOIN pick_scores sc
         ON sc.league = p.league AND sc.user_id = p.user_id
        AND sc.season = p.season AND sc.week = p.week
        AND sc.game_id = p.game_id
      WHERE p.league = ? AND p.user_id = ? AND p.season = ?
        AND w.lock_at IS NOT NULL AND w.lock_at <= ?` +
    (L.perGame(lg)
      ? ` AND p.game_id IN (SELECT game_id FROM slate_games
                             WHERE league = p.league AND season = p.season
                               AND week = p.week AND kickoff_at <= unixepoch())`
      : "") + `
      ORDER BY p.week, p.game_id`).bind(lg, userId, s, now).all()
    : { results: [] };

  const { results: wkrec } = await env.DB.prepare(
    `SELECT week, w, l, p, pct, rank FROM leaderboard_week
      WHERE league = ? AND season = ? AND user_id = ? ORDER BY week`)
    .bind(lg, s, userId).all();
  const rec = new Map((wkrec || []).map((r) => [r.week, r]));

  const byWeek = new Map();
  for (const p of picks || []) {
    if (!byWeek.has(p.week)) {
      const r = rec.get(p.week) || {};
      byWeek.set(p.week, {
        week: p.week,
        w: r.w == null ? null : r.w, l: r.l == null ? null : r.l,
        p: r.p == null ? null : r.p, pct: r.pct == null ? null : r.pct,
        rank: r.rank == null ? null : r.rank,
        picks: {}, lines: {},
      });
    }
    const wk = byWeek.get(p.week);
    wk.picks[p.game_id] = p.side;
    // The number they played it at, carried from the pick's own receipt rather
    // than looked up on the slate. They are the same today; if a line ever did
    // move, this is the copy that says what was on screen.
    wk.lines[p.game_id] = { spread_x2: p.spread_x2,
                            outcome: p.outcome || null };
  }
  // Newest first. A season's worth of weeks is a page you scroll, and the week
  // somebody wants is nearly always the one that just finished.
  const pickem = [...byWeek.values()].sort((a, b) => b.week - a.week);

  // ------------------------------------------------------------- survivor

  const sv = await env.DB.prepare(
    `SELECT wins, alive, entered_week, out_week, out_reason, rank
       FROM survivor_board WHERE league = ? AND season = ? AND user_id = ?`)
    .bind(lg, s, userId).first();

  // CLOSED weeks, by the last kickoff. Not the `weeks` list above: that one is
  // the pick'em's, and it turns true at the FIRST kickoff of a week whose
  // survivor games are mostly still to come.
  const { results: run } = await env.DB.prepare(
    `WITH closed AS (
       SELECT w.week FROM weeks w
        WHERE w.league = ? AND w.season = ?
          AND (SELECT MAX(g.kickoff_at) FROM slate_games g
                WHERE g.league = w.league AND g.season = w.season
                  AND g.week = w.week) <= ?)
     SELECT p.week, p.team, sc.outcome
       FROM survivor_picks p
       JOIN closed c ON c.week = p.week
       LEFT JOIN survivor_scores sc
         ON sc.league = p.league AND sc.user_id = p.user_id
        AND sc.season = p.season AND sc.week = p.week
      WHERE p.league = ? AND p.user_id = ? AND p.season = ?
      ORDER BY p.week`).bind(lg, s, now, lg, userId, s).all();

  return json({
    user_id: u.id,
    display_name: u.display_name,
    team: u.team || null,
    since: u.created_at,
    season: s,
    weeks,
    pickem: {
      season: season_ || null,
      weeks: pickem,
    },
    // NULL MEANS "NOT IN THE POOL", and it has to be distinguishable from
    // "in the pool with nothing to show yet" or the page draws an empty
    // survivor card for the whole pick'em-only half of the field. A board row
    // is not the test: the recompute writes those, so a player who entered
    // this week has a run and no row until the cron next runs, and keying off
    // the row alone dropped their picks on the floor.
    survivor: (sv || (run || []).length) ? {
      wins: sv ? sv.wins : null,
      alive: sv ? sv.alive : null,
      entered_week: sv ? sv.entered_week : null,
      out_week: sv ? sv.out_week : null,
      out_reason: sv ? sv.out_reason : null,
      rank: sv ? sv.rank : null,
      picks: run || [],
    } : null,
  }, 200, {
    // Public and identical for every reader, same regime as the boards.
    "Cache-Control": "public, max-age=0, s-maxage=60",
    Vary: "",
  });
}

/**
 * Where you stood after each week, against the shape of the field.
 *
 * Signed out it still answers — the band, the leader and the room are public
 * the moment a week is scored, and there is no reason to make somebody sign
 * in to see how the season has gone.
 */
export async function getHistory(env, user, url = null) {
  const lg = url ? L.fromUrl(url) : L.DEFAULT;
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  const h = await history(env, s, lg);
  if (!h) return json({ season: s, weeks: [], field: [], you: null,
                        leader: null, room: [] });
  const line = h._line;
  delete h._line;
  return json({ ...h, you: user ? line(user.userId) : null });
}

export async function getSeasonCurrent(env, url = null) {
  const lg = url ? L.fromUrl(url) : L.DEFAULT;
  if (!lg) return fail("bad_league", 400);
  const s = L.seasonOf(env, lg);
  return json({ season: s, week: await currentWeek(env, s, lg) });
}

/** Enough to tell a deploy from an outage, and nothing a probe can mine. */
/**
 * Whether this is working, not merely answering.
 *
 * "The database replied to SELECT 1" was the whole of it, and that is true of
 * a Worker whose cron has been dead for a week — the API keeps serving, the
 * boards quietly stop moving, and nothing says so until somebody notices the
 * scores are Saturday's. The failure that matters here is silent by nature: a
 * revoked token, a Pages origin that started 404ing, the D1 write allowance
 * spent.
 *
 * So it reports the one fact that cannot look healthy while the cron is
 * stopped: a week whose deadline has passed and which has never been scored.
 * In the offseason nothing is locked and the answer is zero, which is why it
 * is measured this way rather than from the age of the last scoring run —
 * scoreWeek deliberately does not touch scored_at when nothing changed, so a
 * quiet week legitimately looks old.
 *
 * Everything here is already public: how many weeks exist and whether they
 * have been graded is on the board.
 */
export async function getHealth(env) {
  let db = "down";
  let stats = null;
  try {
    const s = season(env);
    const now = Math.floor(Date.now() / 1000);
    stats = await env.DB.prepare(
      `SELECT
         -- Football's, by name: these say whether the football grading
         -- loop is alive, and a basketball week must not stand in for it.
         (SELECT COUNT(*) FROM weeks
           WHERE league = 'cfb' AND season = ?) AS weeks,
         (SELECT COUNT(*) FROM weeks
           WHERE league = 'cfb' AND season = ?
             AND lock_at IS NOT NULL AND lock_at <= ?
             AND scored_at IS NULL) AS unscored,
         (SELECT MIN(lock_at) FROM weeks
           WHERE league = 'cfb' AND season = ?
             AND lock_at IS NOT NULL AND lock_at <= ?
             AND scored_at IS NULL) AS oldest,
         (SELECT MAX(scored_at) FROM weeks
           WHERE league = 'cfb' AND season = ?) AS last_scored,
         (SELECT COUNT(*) FROM users WHERE status = 'active') AS players,
         -- Signed up, whether or not a week has been scored yet. 'active' is
         -- earned by completing a scored week, so through launch week the
         -- players figure reads zero however many people are in; this is the
         -- number the pools splash quotes. Banned and shadowbanned stay out
         -- of every public count.
         (SELECT COUNT(*) FROM users
           WHERE status IN ('provisional','active')) AS registered,
         -- Participation per game: at least one pick this season. Joined to
         -- users so a banned account's picks do not inflate a public number.
         (SELECT COUNT(DISTINCT p.user_id) FROM picks p
           JOIN users u ON u.id = p.user_id
           WHERE p.league = 'cfb' AND p.season = ?
             AND u.status IN ('provisional','active')) AS pickem_players,
         (SELECT COUNT(DISTINCT p.user_id) FROM survivor_picks p
           JOIN users u ON u.id = p.user_id
           WHERE p.league = 'cfb' AND p.season = ?
             AND u.status IN ('provisional','active')) AS survivor_players`)
      .bind(s, s, now, s, now, s, s, s).first();
    db = "ok";
  } catch { /* reported as down */ }

  // The last cron tick that had a job, as index.js's recordTick wrote it.
  // Read on its own and allowed to fail on its own: it is the newest thing
  // here and must not be what takes the counts above down with it.
  let tick = null;
  try {
    tick = await env.DB.prepare(
      `SELECT at, subject, detail FROM audit_log
        WHERE action = 'cron.tick' ORDER BY id DESC LIMIT 1`).first();
  } catch { /* reported as null */ }
  let tickDetail = null;
  try { tickDetail = tick && tick.detail ? JSON.parse(tick.detail) : null; }
  catch { /* a detail that will not parse is reported as null */ }

  const now = Math.floor(Date.now() / 1000);
  const waiting = stats && stats.oldest != null ? now - stats.oldest : 0;
  return json({
    ok: db === "ok",
    db,
    at: now,
    season: season(env),
    weeks: stats ? stats.weeks : null,
    // Locked and never graded. Anything above zero for more than an hour or
    // two means the cron is not running.
    unscored: stats ? stats.unscored : null,
    waiting_s: waiting,
    last_scored_at: stats ? stats.last_scored : null,
    // When the cron last ran a job, which slot that was, how late Cloudflare
    // started it, and what it did. Null until the first tick after a deploy.
    // This is the one account of the schedule that can be read from outside:
    // the tail log needs the dashboard.
    last_tick_at: tick ? tick.at : null,
    last_tick: tick ? { slot: tick.subject, ...(tickDetail || {}) } : null,
    // Counts, and only counts. The board already names everyone playing, so
    // none of these discloses anything new; they exist so the hub and the
    // pools pages can say how many people are in without fetching the whole
    // leaderboard to find out. players: completed a scored week. registered:
    // signed up. pickem_players / survivor_players: picked at least once
    // this season in that game.
    players: stats ? stats.players : null,
    registered: stats ? stats.registered : null,
    pickem_players: stats ? stats.pickem_players : null,
    survivor_players: stats ? stats.survivor_players : null,
  });
}

// ------------------------------------------------------------- accounts

/**
 * Find or make the account behind a verified subject hash.
 *
 * The interesting case is `mode: "link"`: an authenticated player adding a
 * second provider. If that identity already belongs to somebody else it is a
 * 409, and a merge is offered ONLY when the other account has no picks.
 * Merging two accounts that have both played is not a hard problem, it is an
 * unanswerable one — you would have to choose whose week survives, and the
 * public board rests on not having to.
 */
export async function resolveIdentity(env, provider, subjectHash,
                                      { linkTo = null, ip = null } = {}) {
  const now = Math.floor(Date.now() / 1000);
  const found = await env.DB.prepare(
    `SELECT user_id FROM identities WHERE provider = ? AND subject_hash = ?`)
    .bind(provider, subjectHash).first();

  if (linkTo) {
    if (found && found.user_id !== linkTo) {
      // "Has played" means either game, in any league: no league filter on
      // purpose. Deleting the found account cascades its survivor picks
      // exactly as it would its card, so absorbing a survivor-only account,
      // or a basketball-only one, would erase a season the same way.
      const other = await env.DB.prepare(
        `SELECT (SELECT COUNT(*) FROM picks WHERE user_id = ?)
              + (SELECT COUNT(*) FROM survivor_picks WHERE user_id = ?)
              + (SELECT COUNT(*) FROM bracket_entries WHERE user_id = ?) AS n`)
        .bind(found.user_id, found.user_id, found.user_id).first();
      if (other && other.n > 0) return { error: "identity_in_use" };
      await env.DB.batch([
        env.DB.prepare(`DELETE FROM identities WHERE user_id = ?`)
          .bind(found.user_id),
        env.DB.prepare(`DELETE FROM users WHERE id = ?`).bind(found.user_id),
        env.DB.prepare(
          `INSERT INTO identities (provider, subject_hash, user_id, linked_at)
           VALUES (?, ?, ?, ?)`).bind(provider, subjectHash, linkTo, now),
      ]);
      return { userId: linkTo, linked: true, absorbed: found.user_id };
    }
    if (!found) {
      await env.DB.prepare(
        `INSERT INTO identities (provider, subject_hash, user_id, linked_at)
         VALUES (?, ?, ?, ?)`).bind(provider, subjectHash, linkTo, now).run();
    }
    return { userId: linkTo, linked: true };
  }

  if (found) return { userId: found.user_id, created: false };

  const id = ulid();
  const ipHash = ip ? await hmac(env.IDENTITY_PEPPER, `ip|${ip}`) : null;
  try {
    await env.DB.batch([
      env.DB.prepare(
        `INSERT INTO users (id, status, created_at, signup_ip_hash)
         VALUES (?, 'provisional', ?, ?)`).bind(id, now, ipHash),
      env.DB.prepare(
        `INSERT INTO identities (provider, subject_hash, user_id, linked_at)
         VALUES (?, ?, ?, ?)`).bind(provider, subjectHash, id, now),
      env.DB.prepare(
        `INSERT INTO audit_log (at, actor, action, subject, detail)
         VALUES (?, ?, 'signup', ?, ?)`).bind(now, id, id, provider),
    ]);
  } catch (e) {
    // Somebody else created this identity between the lookup above and this
    // write. Two sign-ins for one person arriving together is not exotic — a
    // double-clicked button, a browser retrying the callback — and the
    // identities primary key is what keeps it to one account.
    //
    // But the key protecting the DATA is not the same as handling it. Without
    // this, the second request threw and the person got an error page while
    // being, as far as the database was concerned, perfectly signed up. The
    // batch is one transaction, so nothing partial survives it; the row that
    // won is simply the answer.
    if (!/UNIQUE|constraint/i.test(String(e && (e.message || e)))) throw e;
    const raced = await env.DB.prepare(
      `SELECT user_id FROM identities WHERE provider = ? AND subject_hash = ?`)
      .bind(provider, subjectHash).first();
    if (!raced) throw e;
    return { userId: raced.user_id, created: false };
  }
  return { userId: id, created: true };
}

export async function unlink(env, user, provider) {
  if (!user) return fail("unauthenticated", 401);
  const { results } = await env.DB.prepare(
    `SELECT provider FROM identities WHERE user_id = ?`).bind(user.userId).all();
  if ((results || []).length <= 1) {
    // With no email on file there is no recovery path. Removing the last
    // identity would not delete the account, it would strand it.
    return fail("last_identity", 409);
  }
  await env.DB.prepare(
    `DELETE FROM identities WHERE user_id = ? AND provider = ?`)
    .bind(user.userId, provider).run();
  return json({ unlinked: provider });
}
