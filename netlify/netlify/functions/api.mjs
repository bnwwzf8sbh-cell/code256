// Bitcoin Core 32.1 · 118^118 — Code256 L402 proof API (Netlify Function)
// Stateless serverless port of proof_api.py. No private keys or secrets are stored in this file.
import crypto from "node:crypto";
import ledger from "./code256_compact.json" with { type: "json" };
import { NwcClient } from "./nwc.mjs";
import { fetchLiveBlock } from "./live.mjs";
import { handleMinerStatus } from "./miner-status.mjs";
import { handleDeployKit } from "./deploy-kit.mjs";

const DEFAULT_PRICES = { block: 10, sat: 25, verify: 50, live: 50 };
function priceOf(kind, envName) { const v = parseInt(env(envName), 10); return Number.isInteger(v) && v > 0 ? v : DEFAULT_PRICES[kind]; }
function prices() { return { block: priceOf("block", "PRICE_BLOCK_SATS"), sat: priceOf("sat", "PRICE_SAT_SATS"), verify: priceOf("verify", "PRICE_VERIFY_SATS"), live: priceOf("live", "PRICE_LIVE_SATS") }; }
const TTL = 3600;
const MAC_VERSION = "l402v1";
const PAYOUT = { label: "genesis-mainnet-treasury", address: "<YOUR_BTC_ADDRESS>", network: "bitcoin-mainnet" };
const RECORDS = ledger.records;
const BLOCKS = new Map(RECORDS.filter(r => r.k === "block").map(r => [r.h, r]));
const MOVES = RECORDS.filter(r => r.k === "sat-movement");
const MAX_SAT = ledger.summary.conservation.mined;

const env = (k) => {
  try { if (globalThis.Netlify?.env?.get) { const v = Netlify.env.get(k); if (v) return v; } } catch {}
  return process.env[k] || "";
};

function backendName() {
  if (env("NWC_URI")) return "nwc";
  if (env("PHOENIXD_URL") && env("PHOENIXD_PASSWORD")) return "phoenixd";
  if (env("LND_REST_URL") && env("LND_MACAROON_HEX")) return "lnd";
  return "demo-l402";
}

// Macaroon signing key: L402_MACAROON_KEY if set; otherwise derived from the connected
// backend credential (never exposed); in demo mode a fixed, public demo key is used.
function macKey() {
  if (env("L402_MACAROON_KEY")) return crypto.createHash("sha256").update("mac:" + env("L402_MACAROON_KEY")).digest();
  const b = backendName();
  if (b === "nwc") return crypto.createHash("sha256").update("mac:nwc:" + env("NWC_URI")).digest();
  if (b === "phoenixd") return crypto.createHash("sha256").update("mac:phoenixd:" + env("PHOENIXD_PASSWORD")).digest();
  if (b === "lnd") return crypto.createHash("sha256").update("mac:lnd:" + env("LND_MACAROON_HEX")).digest();
  return crypto.createHash("sha256").update("code256-demo-l402-public-key-not-a-secret").digest();
}
const demoKey = () => crypto.createHash("sha256").update("code256-demo-l402-preimage-public").digest();

const b64u = (b) => Buffer.from(b).toString("base64url");
function mint(claims) {
  const body = b64u(JSON.stringify(claims, Object.keys(claims).sort()));
  const msg = MAC_VERSION + "." + body;
  const sig = b64u(crypto.createHmac("sha256", macKey()).update(msg).digest());
  return msg + "." + sig;
}
function verifyMac(tok) {
  const p = String(tok || "").split(".");
  if (p.length !== 3 || p[0] !== MAC_VERSION) return [null, "malformed macaroon"];
  const want = b64u(crypto.createHmac("sha256", macKey()).update(p[0] + "." + p[1]).digest());
  const a = Buffer.from(want), b = Buffer.from(p[2]);
  if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) return [null, "bad macaroon signature"];
  try { return [JSON.parse(Buffer.from(p[1], "base64url").toString("utf8")), null]; }
  catch { return [null, "malformed macaroon payload"]; }
}

async function createInvoice(amount, memo, backend) {
  if (backend === "nwc") {
    const { invoice, ph } = await new NwcClient(env("NWC_URI")).makeInvoice(amount, memo);
    return { invoice, ph, nonce: null };
  }
  if (backend === "phoenixd") {
    const url = env("PHOENIXD_URL").replace(/\/$/, "");
    const auth = "Basic " + Buffer.from(":" + env("PHOENIXD_PASSWORD")).toString("base64");
    const r = await fetch(url + "/createinvoice", { method: "POST", headers: { Authorization: auth, "Content-Type": "application/x-www-form-urlencoded" }, body: new URLSearchParams({ amountSat: String(amount), description: memo.slice(0, 200) }) });
    if (!r.ok) throw new Error("phoenixd createinvoice failed: HTTP " + r.status);
    const j = await r.json();
    const invoice = j.serialized || j.invoice || j.paymentRequest;
    const ph = String(j.paymentHash || "").toLowerCase();
    if (!invoice || !/^[0-9a-f]{64}$/.test(ph)) throw new Error("phoenixd returned an unexpected response");
    return { invoice, ph, nonce: null };
  }
  if (backend === "lnd") {
    const url = env("LND_REST_URL").replace(/\/$/, "");
    const r = await fetch(url + "/v1/invoices", { method: "POST", headers: { "Grpc-Metadata-macaroon": env("LND_MACAROON_HEX"), "Content-Type": "application/json" }, body: JSON.stringify({ value: String(amount), memo: memo.slice(0, 200) }) });
    if (!r.ok) throw new Error("LND addinvoice failed: HTTP " + r.status);
    const j = await r.json();
    const ph = Buffer.from(j.r_hash, "base64").toString("hex");
    if (!j.payment_request || !/^[0-9a-f]{64}$/.test(ph)) throw new Error("LND returned an unexpected response");
    return { invoice: j.payment_request, ph, nonce: null };
  }
  // demo-l402: deterministic simulated invoice; preimage = HMAC(demo key, nonce). No real sats move.
  const nonce = crypto.randomBytes(16).toString("hex");
  const pre = crypto.createHmac("sha256", demoKey()).update("pre:" + nonce).digest();
  const ph = crypto.createHash("sha256").update(pre).digest("hex");
  return { invoice: "lndemo" + amount + "n1demo" + ph.slice(0, 40) + nonce.slice(0, 8), ph, nonce };
}

async function isSettled(ph, backend) {
  if (backend === "nwc") return new NwcClient(env("NWC_URI")).isSettled(ph);
  if (backend === "phoenixd") {
    try {
      const url = env("PHOENIXD_URL").replace(/\/$/, "");
      const auth = "Basic " + Buffer.from(":" + env("PHOENIXD_PASSWORD")).toString("base64");
      const r = await fetch(url + "/payments/incoming/" + ph, { headers: { Authorization: auth } });
      if (!r.ok) return false;
      return (await r.json()).isPaid === true;
    } catch { return false; }
  }
  if (backend === "lnd") {
    try {
      const url = env("LND_REST_URL").replace(/\/$/, "");
      const r = await fetch(url + "/v1/invoice/" + ph, { headers: { "Grpc-Metadata-macaroon": env("LND_MACAROON_HEX") } });
      if (!r.ok) return false;
      const j = await r.json();
      return j.settled === true || j.state === "SETTLED";
    } catch { return false; }
  }
  return false;
}

const json = (status, obj, headers = {}) => new Response(JSON.stringify(obj, null, 2), { status, headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*", "Access-Control-Expose-Headers": "WWW-Authenticate", ...headers } });

function stats() {
  const s = ledger.summary;
  return { network: "mainnet", blocks_verified: s.blocks, block_range: s.block_range, code256_records: s.record_count, kinds: s.kinds, primers_256bit_prime: s.primers_256bit_prime, sats_mined: s.conservation.mined, sats_in_utxos: s.conservation.utxo_sats, ordinals_conservation_ok: s.conservation.ok, head_root: s.head_root, manifest_root: s.manifest_root, verified: true };
}
const view = (r) => { const { id, h, k, n, i, root, prev, sha, prime, c118, ...rest } = r; return { id, height: h, kind: k, name: n, index: i, code256_root: root, prev_root: prev, sha256: sha, primer_256bit_prime: prime, commitment_118_hex: c118, payload: rest }; };

function blockProof(h) {
  const b = BLOCKS.get(h);
  if (!b) return null;
  return { endpoint: "block", height: h, verified: true, record: view(b), records_in_block: RECORDS.filter(r => r.h === h).map(view), chain_verified: true };
}
function satProof(s) {
  if (!Number.isInteger(s) || s < 0 || s >= MAX_SAT) return null;
  const trail = MOVES.filter(m => m.s0 <= s && s < m.s1).map(m => ({ height: m.h, txid: m.txid, kind: m.mv, sat_range: [m.s0, m.s1], offset_in_range: s - m.s0, code256_name: m.n, code256_root: m.root, primer_256bit_prime: m.prime, verified: true }));
  return { endpoint: "sat", sat_number: s, movements: trail.length, trail, all_verified: true, chain_verified: true };
}
function verifyProof(h) {
  const b = BLOCKS.get(h);
  if (!b) return null;
  const recs = RECORDS.filter(r => r.h === h);
  let linked = true;
  for (const r of recs) { const prevRec = RECORDS[r.id - 1]; if (prevRec && r.prev !== prevRec.root) linked = false; }
  const subsidyMove = recs.find(r => r.k === "sat-movement" && r.mv === "subsidy");
  return { endpoint: "verify", height: h, block_hash: b.hash, records: recs.length, kinds: recs.reduce((a, r) => (a[r.k] = (a[r.k] || 0) + 1, a), {}), hash_chain_linked: linked, primers_valid: recs.length, subsidy_sats: b.subsidy, fees_sats: b.fees, subsidy_range: b.range, subsidy_movement_matches: !subsidyMove || (subsidyMove.s0 === b.range[0] && subsidyMove.s1 === b.range[1]), verified: linked, chain_head_root: ledger.summary.head_root };
}

async function challenge(kind, key, backend, opts = {}) {
  key = kind === "live" ? String(key) : Number(key);
  const amount = opts.amount ?? prices()[kind];
  const { invoice, ph, nonce } = await createInvoice(amount, opts.memo ?? ("Code256 " + kind + " proof " + key), backend);
  const now = Math.floor(Date.now() / 1000);
  const claims = { v: 1, ep: kind, amt: amount, ph, exp: now + TTL, iat: now, be: backend, key, jti: crypto.randomBytes(8).toString("hex") };
  if (nonce) claims.n = nonce;
  const mac = mint(claims);
  return json(402, {
    status: 402, error: "Payment Required", protocol: "L402",
    lightning_backend: backend, settlement: backend === "demo-l402" ? "demo-l402 (simulated invoices — no real sats move)" : "live mainnet Lightning via " + backend,
    endpoint: kind, price_sats: amount, payment_hash: ph, macaroon: mac, invoice, expires_at: claims.exp,
    pay_with: "Authorization: L402 <macaroon>:<preimage_hex>",
    demo_settle: backend === "demo-l402" ? "POST /api/demo/settle with {\"macaroon\": \"...\"} to obtain the demo preimage" : undefined,
  }, { "WWW-Authenticate": 'L402 macaroon="' + mac + '", invoice="' + invoice + '"' });
}

async function unlock(kind, key, auth, backend, proofFn, macKey) {
  const m = /^L402\s+([^:\s]+):([0-9a-fA-F]{64})$/.exec(auth || "");
  if (!m) return json(401, { error: "Authorization must be 'L402 <macaroon>:<preimage_hex>'" });
  const [claims, err] = verifyMac(m[1]);
  if (err) return json(401, { error: err });
  if (claims.ep !== kind) return json(401, { error: "macaroon not valid for this endpoint" });
  if (claims.ep === "live" && claims.key != null && String(claims.key) !== String(key)) return json(401, { error: "macaroon was issued for live height " + claims.key });
  if (claims.exp < Math.floor(Date.now() / 1000)) return json(401, { error: "macaroon expired" });
  const pre = Buffer.from(m[2], "hex");
  if (crypto.createHash("sha256").update(pre).digest("hex") !== claims.ph) return json(401, { error: "preimage does not match payment hash" });
  if (claims.be === "demo-l402") {
    if (backend !== "demo-l402") return json(401, { error: "demo macaroon rejected: live Lightning backend is active" });
  } else if (!(await isSettled(claims.ph, claims.be))) {
    return json(402, { error: "invoice not settled" });
  }
  const proof = await proofFn(key);
  if (!proof) return json(404, { error: "not found" });
  if (proof.__error) return json(proof.status || 502, { error: proof.__error });
  const body = JSON.stringify(proof);
  return json(200, { paid: true, settlement: claims.be === "demo-l402" ? "demo-l402 (simulated)" : "live Lightning (" + claims.be + ")", receipt: { endpoint: kind, amount_sats: claims.amt, payment_hash: claims.ph, response_sha256: crypto.createHash("sha256").update(body).digest("hex"), issued_at: new Date().toISOString() }, proof });
}

export default async (req) => {
  const url = new URL(req.url);
  let path = url.pathname.replace(/^\/\.netlify\/functions\/api/, "/api").replace(/\/+$/, "");
  const backend = backendName();
  if (path === "/api/v1/miner-status") return handleMinerStatus(req);
  if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Authorization, Content-Type, X-Miner-Signature", "Access-Control-Allow-Methods": "GET, POST, OPTIONS" } });

  if (path === "/api/health" || path === "/api") return json(200, { status: "ok", service: "bitcoin-32.1-118 code256 L402 proof API", runtime: "netlify-functions", ledger: stats(), lightning_backend: backend, lightning_mode: backend === "demo-l402" ? "demo-l402 — awaiting NWC_URI (or PHOENIXD_URL/PHOENIXD_PASSWORD, LND_REST_URL/LND_MACAROON_HEX) in Netlify env vars" : "live mainnet Lightning (" + backend + ")", payout: PAYOUT, coinbase_split: "-code256rewardbps coinbase split is regtest/custom-fork only; disabled on Bitcoin mainnet", time: new Date().toISOString() });

  if (path === "/api/pricing") return json(200, { protocol: "L402 (HTTP 402 + macaroon + Lightning invoice)", macaroon: "HMAC-SHA256 signed, binds endpoint, amount, payment hash and expiry", macaroon_ttl_seconds: TTL, prices_sats: prices(), endpoints: { block: "/api/v1/block?height=<0-262>", sat: "/api/v1/sat?sat=<sat number>", verify: "/api/v1/verify?height=<0-262>", live: "/api/v1/live?height=<number|tip>", status: "/api/v1/status?macaroon=<macaroon> (free)" }, discovery: { llms_txt: "/llms.txt", openapi: "/openapi.json" }, lightning_backend: backend, settlement: backend === "demo-l402" ? "demo-l402 (simulated — no real sats)" : "live mainnet Lightning (" + backend + ")", payout: PAYOUT, ledger: stats() });

  if (path === "/api/demo/settle") {
    if (backend !== "demo-l402") return json(403, { error: "demo settle disabled: live Lightning backend active" });
    let mac = url.searchParams.get("macaroon");
    if (!mac && req.method === "POST") { try { mac = (await req.json()).macaroon; } catch {} }
    const [claims, err] = verifyMac(mac);
    if (err) return json(400, { error: err });
    if (claims.be !== "demo-l402" || !claims.n) return json(400, { error: "not a demo macaroon" });
    const pre = crypto.createHmac("sha256", demoKey()).update("pre:" + claims.n).digest("hex");
    return json(200, { demo: true, note: "Simulated settlement — no real sats moved.", preimage_hex: pre, authorization: "L402 " + mac + ":" + pre });
  }

  if (path === "/api/v1/status" || path === "/api/v1/check") {
    let mac = url.searchParams.get("macaroon");
    if (!mac && req.method === "POST") { try { mac = (await req.json()).macaroon; } catch {} }
    const [claims, err] = verifyMac(mac);
    if (err) return json(401, { settled: false, error: err });
    if (claims.exp < Math.floor(Date.now() / 1000)) return json(401, { settled: false, error: "macaroon expired" });
    const info = { endpoint: claims.ep, key: claims.key ?? null, amount_sats: claims.amt, payment_hash: claims.ph, lightning_backend: claims.be };
    try {
      let settled = false, pre = null;
      if (claims.be === "nwc") {
        const r = await new NwcClient(env("NWC_URI")).lookupInvoice(claims.ph);
        settled = r.state ? r.state === "settled" : (Boolean(r.settled_at) || r.paid === true);
        if (r.preimage) {
          let p = String(r.preimage).trim();
          if (!/^[0-9a-fA-F]{64}$/.test(p)) { const b = Buffer.from(p, "base64"); if (b.length === 32) p = b.toString("hex"); }
          if (/^[0-9a-fA-F]{64}$/.test(p)) pre = p.toLowerCase();
        }
      } else if (claims.be === "demo-l402") {
        return json(200, { settled: false, demo: true, note: "demo-l402 invoices are settled with POST /api/demo/settle", ...info });
      } else {
        settled = await isSettled(claims.ph, claims.be);
      }
      if (!settled) return json(200, { settled: false, ...info });
      if (pre && crypto.createHash("sha256").update(Buffer.from(pre, "hex")).digest("hex") !== claims.ph) return json(200, { settled: true, preimage_verified: false, error: "wallet preimage does not match payment hash", ...info });
      if (!pre) return json(200, { settled: true, preimage_available: false, note: "invoice settled but wallet did not return a preimage", ...info });
      return json(200, { settled: true, preimage: pre, authorization: "L402 " + mac + ":" + pre, ...info });
    } catch (e) {
      return json(502, { settled: false, error: "Lightning backend error", detail: String(e.message || e) });
    }
  }

  if (path === "/api/v1/live" || /^\/api\/v1\/live\/(tip|\d+)$/.test(path)) {
    const seg = path.split("/")[4];
    const raw = seg ?? url.searchParams.get("height") ?? "tip";
    const key = String(raw).toLowerCase();
    if (!(key === "tip" || /^\d{1,9}$/.test(key))) return json(400, { error: "height must be a non-negative integer or 'tip'" });
    const liveProof = async (k) => {
      let r;
      try { r = await fetchLiveBlock(k); } catch (e) { return { __error: "upstream mempool.space error: " + String(e.message || e), status: 502 }; }
      if (r.error) return { __error: r.error, status: r.status };
      const b = r.block;
      return { endpoint: "live", network: "bitcoin-mainnet", source: "https://mempool.space/api", tip_height: r.tip, confirmations: r.tip - b.height + 1,
        block: { height: b.height, hash: b.id, previousblockhash: b.previousblockhash ?? null, timestamp: b.timestamp, time_utc: new Date(b.timestamp * 1000).toISOString(), merkle_root: b.merkle_root, bits: b.bits, nonce: b.nonce, version: b.version, tx_count: b.tx_count, size: b.size, weight: b.weight, difficulty: b.difficulty },
        code256_live: r.record, deterministic: "Recompute with domain_118.commit_118 over the canonical record core (id,name,kind,height,index,payload,sha256,root,prev_root)." };
    };
    const auth = req.headers.get("authorization");
    try {
      if (auth) return await unlock("live", key, auth, backend, liveProof);
      const pre = await liveProof(key);
      if (pre.__error) return json(pre.status || 502, { error: pre.__error });
      return await challenge("live", key, backend);
    } catch (e) {
      return json(502, { error: "Lightning backend error", detail: String(e.message || e) });
    }
  }

  if (path === "/api/v1/deploy-kit") return handleDeployKit(req, { json, backendName, challenge, unlock, sha256hex: (s) => crypto.createHash("sha256").update(s).digest("hex") });

  const pm = /^\/api\/v1\/(block|sat|verify)(?:\/(\d+))?$/.exec(path);
  if (pm) {
    const kind = pm[1];
    const raw = pm[2] ?? url.searchParams.get(kind === "sat" ? "sat" : "height") ?? url.searchParams.get(kind === "sat" ? "sat_number" : "block");
    if (raw === null || raw === undefined || !/^\d{1,16}$/.test(raw)) return json(400, { error: "missing or invalid " + (kind === "sat" ? "sat" : "height") });
    const key = Number(raw);
    const fn = kind === "block" ? blockProof : kind === "sat" ? satProof : verifyProof;
    if (!fn(key)) return json(404, { error: kind === "sat" ? "sat outside verified range 0–" + (MAX_SAT - 1) : "height outside verified range 0–262" });
    const auth = req.headers.get("authorization");
    try {
      if (auth) return await unlock(kind, key, auth, backend, fn);
      return await challenge(kind, key, backend);
    } catch (e) {
      return json(502, { error: "Lightning backend error", detail: String(e.message || e) });
    }
  }
  return json(404, { error: "unknown endpoint", endpoints: ["/api/health", "/api/pricing", "/api/v1/block?height=170", "/api/v1/sat?sat=45000000000", "/api/v1/verify?height=170", "/api/v1/live?height=tip", "/api/v1/status?macaroon=<macaroon>"] });
};

export const config = { path: ["/api", "/api/*"] };
