// Sessions: KV for the read, D1 for the truth.
//
// Every authenticated request looks a session up, so the lookup has to be the
// cheap one — that is KV. But KV cannot answer "sign me out everywhere", it
// cannot be audited, and its consistency model means a delete is visible when
// it is visible. So the row in D1 is the system of record and KV is a cache
// with a TTL, and the two are read together only where it matters.
//
// The consequence, stated rather than discovered: signing out can take up to
// about a minute to propagate to another edge location. That is acceptable
// for a pick'em and it is not acceptable silently, so it is in privacy.html.

import { b64url, hmac, randomBytes, sha256 } from "./crypto.js";

export const TTL_DAYS = 30;
export const TTL = TTL_DAYS * 86400;
// Re-issued only inside this window. A sliding expiry that wrote on every
// request would spend the KV free tier's daily budget on a busy Saturday.
export const RENEW_WITHIN = 7 * 86400;

const kvKey = (h) => `sess:${h}`;

// WHAT THE CACHE HOLDS: "<user id>:<expiry>". It used to hold the id alone,
// and the sliding expiry below was dead code because of it — read() returned
// no expiresAt on the cached path, index.js guards the renewal on exactly
// that field, and the cache answers every authenticated request. So `stale`
// was never consulted with a real number and `extend` never ran: somebody
// using the pick'em daily was signed out at thirty days flat, which is the
// behaviour the renewal exists to prevent.
//
// A delimiter rather than JSON because ids are ULIDs — Crockford base32,
// which has no colon in its alphabet — so this cannot be ambiguous, and a
// session read is the hottest thing in the Worker.
//
// Entries written by the old code are a bare id with no colon. They read as
// "expiry unknown", which is exactly the behaviour they have today, and they
// age out on their own within the TTL.
const packCache = (userId, expires) => `${userId}:${expires}`;

function unpackCache(v) {
  const i = v.indexOf(":");
  if (i < 0) return { userId: v, expiresAt: null };
  const n = Number(v.slice(i + 1));
  return {
    userId: v.slice(0, i),
    expiresAt: Number.isFinite(n) ? n : null,
  };
}

/**
 * The stored form of an address, and the reason this is a function here rather
 * than something the caller does.
 *
 * The column is named ip_hash and held the ADDRESS ITSELF. index.js passed
 * `clientIp(req)` and this function bound it straight through, so every
 * sign-in wrote a plaintext IP into a column whose name said otherwise —
 * for thirty days, into every weekly backup, and past account deletion, which
 * clears users.signup_ip_hash and never touched this one. privacy.html
 * promises "a keyed hash… never the address itself" and lists nothing of the
 * kind under sessions at all.
 *
 * resolveIdentity had it right the whole time (api.js, signup_ip_hash) — the
 * helper existed and this path simply did not call it. So the hashing moved
 * INTO create() rather than into its caller: the column can now only ever
 * receive a hash, whatever anybody passes.
 *
 * Same pepper, different prefix from the identity hashes, so the two spaces
 * cannot be cross-matched.
 */
async function ipHash(env, ip) {
  if (!ip) return null;
  return hmac(env.IDENTITY_PEPPER, `ip|${ip}`);
}

/**
 * Mint a session. Returns the raw cookie value, which is the only time it
 * exists in plaintext anywhere — only its hash is stored, so a database dump
 * cannot be used to impersonate anyone.
 *
 * `ip` is the raw address and is hashed on the way in — see ipHash above.
 */
export async function create(env, userId, { ua, ip } = {}) {
  const raw = b64url(randomBytes(32));
  const h = await sha256(raw);
  const now = Math.floor(Date.now() / 1000);
  const expires = now + TTL;

  await env.DB.prepare(
    `INSERT INTO sessions (sid_hash, user_id, created_at, expires_at,
                           ua_hash, ip_hash)
     VALUES (?, ?, ?, ?, ?, ?)`)
    .bind(h, userId, now, expires, ua || null, await ipHash(env, ip)).run();
  await env.SESSIONS.put(kvKey(h), packCache(userId, expires),
                         { expirationTtl: TTL });

  return { raw, hash: h, expires };
}

/**
 * Who is asking, or null.
 *
 * The KV hit answers the common case in one read. It is deliberately NOT
 * trusted on its own for anything destructive — see `strict` — because a
 * revoked session lingers in KV for as long as propagation takes.
 */
export async function read(env, raw, { strict = false } = {}) {
  if (!raw) return null;
  const h = await sha256(raw);

  if (!strict) {
    const cached = await env.SESSIONS.get(kvKey(h));
    if (cached) {
      const { userId, expiresAt } = unpackCache(cached);
      return { userId, hash: h, expiresAt };
    }
  }

  const row = await env.DB.prepare(
    `SELECT user_id, expires_at, revoked_at FROM sessions WHERE sid_hash = ?`)
    .bind(h).first();
  if (!row || row.revoked_at) return null;
  if (row.expires_at <= Math.floor(Date.now() / 1000)) return null;
  return { userId: row.user_id, hash: h, expiresAt: row.expires_at };
}

/** True when the cookie should be re-issued on this response. */
export function stale(expiresAt) {
  return expiresAt != null &&
         expiresAt - Math.floor(Date.now() / 1000) < RENEW_WITHIN;
}

/**
 * Push a session's expiry out. Returns the new expiry, or null if there is no
 * live session to extend.
 *
 * A REVOKED ONE STAYS REVOKED. The caller got here on the cached read, which
 * goes on answering for up to a minute after a sign-out elsewhere, and this
 * used to write the cache entry back without asking: one request inside that
 * minute, on a session in its last week, put a signed-out cookie back in KV
 * for thirty days. The row decides, in the same statement that moves it.
 */
export async function extend(env, hash) {
  const now = Math.floor(Date.now() / 1000);
  const expires = now + TTL;
  const row = await env.DB.prepare(
    `UPDATE sessions SET expires_at = ?
      WHERE sid_hash = ? AND revoked_at IS NULL AND expires_at > ?
      RETURNING user_id`).bind(expires, hash, now).first();
  if (!row) return null;
  await env.SESSIONS.put(kvKey(hash), packCache(row.user_id, expires),
                         { expirationTtl: TTL });
  return expires;
}

export async function revoke(env, hash) {
  await env.DB.prepare(
    `UPDATE sessions SET revoked_at = ? WHERE sid_hash = ? AND revoked_at IS NULL`)
    .bind(Math.floor(Date.now() / 1000), hash).run();
  await env.SESSIONS.delete(kvKey(hash));
}

/**
 * End the session a cookie names, if it names one. Returns what it did:
 * "revoked", "forgotten" or "nothing".
 *
 * Strict by construction: the row in D1 decides, never the cache, so a
 * sign-out cannot be satisfied by a KV entry that an earlier revocation has
 * not finished propagating away from.
 *
 * THE ORDER OF THE CHECKS IS THE POINT. The cookie is the only input, and
 * anybody can send one. Logout used to answer a cookie the strict read did
 * not recognise by deleting its cache key anyway, so that a second press of
 * the button inside the propagation window would clear this edge's copy. A
 * delete is a KV write whether or not the key exists, KV is on the
 * thousand-writes-a-day tier, and create() needs a write to mint a session:
 * about a thousand POSTs with a made-up cookie and nobody could sign in
 * until the quota reset, each attempt leaving a D1 row behind it.
 *
 * So: D1 first. A hash with no row never had a cache entry, because create()
 * and extend() write the row before the key, and it costs one indexed read
 * to find that out. A row that is live is revoked. A row that is already dead
 * is the propagation-window case, and even then the cache copy is removed
 * only if this edge still holds one, so a dead cookie replayed a thousand
 * times buys a thousand reads and one delete.
 */
export async function signOut(env, raw) {
  if (!raw) return "nothing";
  const h = await sha256(raw);
  const row = await env.DB.prepare(
    `SELECT expires_at, revoked_at FROM sessions WHERE sid_hash = ?`)
    .bind(h).first();
  if (!row) return "nothing";

  const now = Math.floor(Date.now() / 1000);
  if (!row.revoked_at && row.expires_at > now) {
    await revoke(env, h);
    return "revoked";
  }

  // Revoked at another edge, or expired: the row is already marked, but this
  // node's cache entry would otherwise sit there until its TTL, answering
  // reads for a session the person has plainly finished with.
  if ((await env.SESSIONS.get(kvKey(h))) == null) return "nothing";
  await env.SESSIONS.delete(kvKey(h));
  return "forgotten";
}

/** Sign out everywhere. Used by account deletion and by unlinking. */
export async function revokeAll(env, userId) {
  const { results } = await env.DB.prepare(
    `SELECT sid_hash FROM sessions
      WHERE user_id = ? AND revoked_at IS NULL`).bind(userId).all();
  const now = Math.floor(Date.now() / 1000);
  await env.DB.prepare(
    `UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL`)
    .bind(now, userId).run();
  await Promise.all((results || []).map((r) =>
    env.SESSIONS.delete(kvKey(r.sid_hash))));
}
