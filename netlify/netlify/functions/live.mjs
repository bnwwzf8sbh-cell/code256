// Live Bitcoin mainnet block -> deterministic 118^118 Code256 commitment.
// Port of domain_118.commit_118 and code256_verifier record hashing (verified against the Python originals).
import crypto from "node:crypto";

const N_118 = 118n ** 118n;
const COMMIT_DOMAIN = Buffer.from("BTC32.1-118/118^118/commit/v1");
const CHAIN_DOMAIN = Buffer.from("BTC32.1-118/118^118/sha256-chain/v1");
const PRIMER_DOMAIN = Buffer.from("BTC32.1-118/primer/v1");
const B118 = Array.from({ length: 94 }, (_, i) => String.fromCharCode(33 + i)).join("") + "ÀÁÂÃÄÅÆÇÈÉÊËÌÍÎÏÐÑÒÓÔÕÖØ";

function canon(o) {
  if (typeof o === "string") return JSON.stringify(o);
  if (typeof o === "number" || typeof o === "boolean" || o === null) return JSON.stringify(o);
  if (Array.isArray(o)) return "[" + o.map(canon).join(",") + "]";
  return "{" + Object.keys(o).sort().map(k => JSON.stringify(k) + ":" + canon(o[k])).join(",") + "}";
}
const canonical = (o) => Buffer.from(canon(o), "utf8");
const lp = (b) => { const l = Buffer.alloc(8); l.writeBigUInt64BE(BigInt(b.length)); return Buffer.concat([l, b]); };
const sha256 = (b) => crypto.createHash("sha256").update(b).digest();
const sha256hex = (b) => crypto.createHash("sha256").update(b).digest("hex");
function shake(domain, payload, n) { return crypto.createHash("shake256", { outputLength: n }).update(Buffer.concat([lp(domain), lp(payload)])).digest(); }
function chained(domain, payload, n) {
  const out = []; let len = 0;
  let prev = sha256(Buffer.concat([lp(domain), lp(payload)]));
  for (let i = 0; len < n; i++) { const ib = Buffer.alloc(4); ib.writeUInt32BE(i); prev = sha256(Buffer.concat([prev, lp(domain), lp(payload), ib])); out.push(prev); len += prev.length; }
  return Buffer.concat(out).subarray(0, n);
}
export function commit118(payload) {
  const p = canonical(payload);
  const a = shake(COMMIT_DOMAIN, p, 128);
  const b = chained(Buffer.concat([CHAIN_DOMAIN, Buffer.from("/"), COMMIT_DOMAIN]), p, 128);
  const x = Buffer.alloc(128); for (let i = 0; i < 128; i++) x[i] = a[i] ^ b[i];
  const v = BigInt("0x" + x.toString("hex")) % N_118;
  let t = v; const digits = [];
  for (let i = 0; i < 119; i++) { digits.push(B118[Number(t % 118n)]); t /= 118n; }
  return { modulus: "118^118", dec: v.toString(), hex102: "0x" + v.toString(16).padStart(204, "0"), base118: digits.reverse().join("") };
}

const SMALL = [2,3,5,7,11,13,17,19,23,29,31,37,41,43,47,53,59,61,67,71,73,79,83,89,97,101,103,107,109,113,127,131,137,139,149,151,157,163,167,173,179,181,191,193,197,199];
function millerRabin(n, rounds = 64) {
  if (n < 2n) return false;
  for (const p of SMALL) { const pb = BigInt(p); if (n === pb) return true; if (n % pb === 0n) return false; }
  let d = n - 1n, s = 0; while (d % 2n === 0n) { d /= 2n; s++; }
  const nb = Buffer.from(n.toString(16).padStart(Math.ceil(n.toString(16).length / 2) * 2, "0"), "hex");
  const bases = SMALL.slice(0, rounds).map(BigInt);
  for (let i = 0; bases.length < rounds; i++) { const ib = Buffer.alloc(4); ib.writeUInt32BE(i); const b = BigInt("0x" + sha256(Buffer.concat([Buffer.from("mr/"), nb, ib])).toString("hex")); bases.push(2n + b % (n - 3n)); }
  for (const a of bases) {
    let x = powmod(a, d, n);
    if (x === 1n || x === n - 1n) continue;
    let ok = false;
    for (let r = 0; r < s - 1; r++) { x = x * x % n; if (x === n - 1n) { ok = true; break; } }
    if (!ok) return false;
  }
  return true;
}
function powmod(b, e, m) { let r = 1n; b %= m; while (e > 0n) { if (e & 1n) r = r * b % m; b = b * b % m; e >>= 1n; } return r; }
function bitlen(n) { return n.toString(2).length; }

export function liveRecord(block) {
  const payload = { height: block.height, hash: block.id, previousblockhash: block.previousblockhash ?? null, timestamp: block.timestamp, merkle_root: block.merkle_root, bits: block.bits, nonce: block.nonce, version: block.version, tx_count: block.tx_count, size: block.size, weight: block.weight, difficulty: block.difficulty };
  const name = "code256:btc32.1-118/live-block/" + block.height + "/0";
  const sha = sha256hex(canonical(payload));
  const root = "0x" + sha256hex(Buffer.from(sha + "  " + name + "\n"));
  const prev_root = "0x" + (block.previousblockhash ? block.previousblockhash : "00".repeat(32));
  const core = { id: block.height, name, kind: "live-block", height: block.height, index: 0, payload, sha256: sha, root, prev_root };
  const commitment = commit118(core);
  let counter = 0, prime;
  while (true) {
    const msg = canonical({ name, root, prev_root, commitment_118: commitment.hex102, counter });
    let x = BigInt("0x" + shake(PRIMER_DOMAIN, msg, 32).toString("hex"));
    x |= 1n << 255n; x |= 1n;
    if (x % 2n === 0n) x += 1n;
    while (!millerRabin(x)) x += 2n;
    if (bitlen(x) === 256) { prime = x; break; }
    counter++;
  }
  return { id: block.height, name, kind: "live-block", height: block.height, index: 0, payload, sha256: sha, root, prev_root, commitment_118: commitment, primer: { prime: prime.toString(), bits: bitlen(prime), miller_rabin: millerRabin(prime), rounds: 64, counter, tag: "primer:v1:" + name.slice(8) + ":" + prime.toString(16) } };
}

const MEMPOOL = "https://mempool.space/api";
async function getText(path) { const r = await fetch(MEMPOOL + path, { headers: { Accept: "text/plain, application/json" } }); if (!r.ok) throw new Error("mempool.space " + path + " HTTP " + r.status); return (await r.text()).trim(); }
export async function tipHeight() { return Number(await getText("/blocks/tip/height")); }
export async function fetchLiveBlock(heightOrTip) {
  const tip = await tipHeight();
  let h;
  if (heightOrTip === "tip" || heightOrTip === null || heightOrTip === undefined || heightOrTip === "") h = tip;
  else { if (!/^\d{1,9}$/.test(String(heightOrTip))) return { error: "height must be a non-negative integer or 'tip'", status: 400 }; h = Number(heightOrTip); }
  if (h > tip) return { error: "height " + h + " is above the current mainnet tip " + tip, status: 404 };
  const hash = await getText("/block-height/" + h);
  const block = JSON.parse(await getText("/block/" + hash));
  return { tip, block, record: liveRecord(block) };
}
