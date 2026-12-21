// /api/v1/miner-status — public live telemetry for the Code256 custom miner.
// GET: latest snapshot from Netlify Blobs, falling back to the bundled seed snapshot.
// POST: HMAC-SHA256 signed telemetry update (X-Miner-Signature: sha256=<hex> over the raw body,
//       keyed with the existing L402_MACAROON_KEY — no new environment variables).
import crypto from "node:crypto";
import seed from "../../public/miner-status.json" with { type: "json" };

const env = (k) => {
  try { if (globalThis.Netlify?.env?.get) { const v = Netlify.env.get(k); if (v) return v; } } catch {}
  return process.env[k] || "";
};

const CORS = {
  "Content-Type": "application/json; charset=utf-8",
  "Cache-Control": "no-store",
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, HEAD, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type, X-Miner-Signature",
};
const json = (status, obj) => new Response(JSON.stringify(obj, null, 2), { status, headers: CORS });

const STORE = "miner-telemetry";
const KEY = "latest";
async function store() {
  const { getStore } = await import("@netlify/blobs");
  return getStore({ name: STORE, consistency: "strong" });
}

const isInt = (v) => Number.isInteger(v) && v >= 0;
export function validate(t) {
  if (!t || typeof t !== "object" || Array.isArray(t)) return "body must be a JSON object";
  if (t.state !== "syncing" && t.state !== "mining") return "state must be 'syncing' or 'mining'";
  if (t.chain !== "main") return "chain must be 'main'";
  for (const k of ["blocks", "headers", "peers"]) if (!isInt(t[k])) return k + " must be a non-negative integer";
  if (typeof t.sync_pct !== "number" || !(t.sync_pct >= 0 && t.sync_pct <= 100)) return "sync_pct must be a number 0..100";
  for (const k of ["initial_block_download", "miner_running", "stratum_running"]) if (typeof t[k] !== "boolean") return k + " must be boolean";
  if (t.pruned !== true) return "pruned must be true";
  if (typeof t.hashrate_mhs !== "number" || !(t.hashrate_mhs >= 0) || !Number.isFinite(t.hashrate_mhs)) return "hashrate_mhs must be a non-negative number";
  if (t.threads !== 8) return "threads must be 8";
  if (t.coinbase_tag !== "code256/118") return "coinbase_tag must be 'code256/118'";
  if (t.split_label !== "90% Miner / 10% Treasury (0 extra coins)") return "split_label mismatch";
  if (t.payout_short !== "<YOUR_BTC_ADDRESS>") return "payout_short mismatch";
  if (typeof t.updated_at !== "string" || Number.isNaN(Date.parse(t.updated_at))) return "updated_at must be an ISO-8601 timestamp";
  return null;
}
// Whitelist: only known public fields are ever stored or served.
const FIELDS = ["state", "chain", "blocks", "headers", "sync_pct", "peers", "initial_block_download", "pruned", "miner_running", "stratum_running", "hashrate_mhs", "threads", "coinbase_tag", "split_label", "payout_short", "updated_at"];
const pick = (t) => Object.fromEntries(FIELDS.filter(k => k in t).map(k => [k, t[k]]));

export async function handleMinerStatus(req) {
  if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
  if (req.method === "GET" || req.method === "HEAD") {
    let snap = null, source = "bundled-seed";
    try {
      const s = await store();
      const v = await s.get(KEY, { type: "json" });
      if (v && !validate(v)) { snap = v; source = "netlify-blobs"; }
    } catch {}
    if (!snap) snap = seed;
    const age = Math.max(0, Math.round((Date.now() - Date.parse(snap.updated_at)) / 1000));
    return json(200, { ...pick(snap), source, age_seconds: age, served_at: new Date().toISOString() });
  }
  if (req.method === "POST") {
    const raw = Buffer.from(await req.arrayBuffer());
    if (raw.length > 8192) return json(413, { error: "payload too large" });
    const key = env("L402_MACAROON_KEY");
    if (!key) return json(503, { error: "signing key not configured" });
    const sig = String(req.headers.get("x-miner-signature") || "");
    const m = /^sha256=([0-9a-fA-F]{64})$/.exec(sig.trim());
    if (!m) return json(401, { error: "missing or malformed X-Miner-Signature" });
    const want = crypto.createHmac("sha256", key).update(raw).digest();
    if (!crypto.timingSafeEqual(want, Buffer.from(m[1], "hex"))) return json(401, { error: "bad signature" });
    let t;
    try { t = JSON.parse(raw.toString("utf8")); } catch { return json(400, { error: "invalid JSON" }); }
    const err = validate(t);
    if (err) return json(400, { error: err });
    const clean = pick(t);
    try {
      const s = await store();
      await s.setJSON(KEY, clean);
    } catch (e) {
      return json(503, { error: "telemetry store unavailable", detail: String(e?.message || e).slice(0, 200) });
    }
    return json(200, { ok: true, stored: "netlify-blobs", snapshot: clean });
  }
  return json(405, { error: "method not allowed" });
}

export default handleMinerStatus;
export const config = { path: "/api/v1/miner-status" };
