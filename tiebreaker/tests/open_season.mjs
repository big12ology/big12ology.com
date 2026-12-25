/* The page's own payload, wound back to a season still being played.
 *
 * These suites read the built page so that they test what deploys, and they
 * need games left to pick. For fifteen weeks a year the live season lent them
 * some. The week it finished every one of those tests failed at once, on
 * commits that had touched none of the code: no open game, no favorites, no
 * rating systems, because build.py publishes picks only for games to come.
 *
 * So the schedule, the teams and every field on a game are the real ones, and
 * only the clock is made up. Games from FROM_WEEK on are unplayed ALWAYS, not
 * just once they run out, so the suite tests the same thing in August, in
 * October and on Christmas Eve.
 */
export const FROM_WEEK = 5;

const RATINGS = ["Alpha", "Beta", "Gamma"];

/* A margin with no meaning beyond being fixed, different for every game and
   system, and never zero: a pick'em names no favorite. */
function marginFor(id, system) {
  let h = 7 + system * 31;
  for (const c of String(id)) h = (h * 33 + c.charCodeAt(0)) % 9973;
  const m = (h % 41) - 20;
  return m === 0 ? 3 : m;
}

export function openSeason(live) {
  const p = JSON.parse(JSON.stringify(live));
  p.games = p.games.filter((g) => !g.ccg);
  for (const g of p.games) {
    if (g.week < FROM_WEEK) continue;
    g.completed = false;
    g.home_points = null;
    g.away_points = null;
  }

  const entry = (g, m) => ({ team: m > 0 ? g.home : g.away,
                             margin: Math.abs(m) });
  p.models = [
    { name: "Blend", year: null, kind: "blend" },
    ...RATINGS.map((name) => ({ name, year: p.year, kind: "rating" })),
    { name: "Market", year: null, kind: "market" },
  ];
  p.favorites = Object.fromEntries(p.models.map((m) => [m.name, {}]));
  for (const g of p.games) {
    const each = RATINGS.map((_, i) => marginFor(g.id, i));
    RATINGS.forEach((name, i) => {
      p.favorites[name][String(g.id)] = entry(g, each[i]);
    });
    const mean = each.reduce((a, x) => a + x, 0) / each.length;
    p.favorites.Blend[String(g.id)] = entry(g, mean || 1);
    // The market posts a line for some games only, and disagrees.
    if (Number(g.id) % 3 === 0) {
      p.favorites.Market[String(g.id)] = entry(g, -each[0]);
    }
  }
  return p;
}
