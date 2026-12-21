// NIP-47 Nostr Wallet Connect client (Alby Hub) for Netlify Functions.
// Pure JS: @noble/curves (secp256k1 / BIP-340), @noble/ciphers (ChaCha20), Node crypto (AES, HMAC), Node 22+ WebSocket.
// The connection secret is never logged, returned, or thrown in error messages.
import crypto from "node:crypto";
import { schnorr, secp256k1 } from "@noble/curves/secp256k1.js";
import { chacha20 } from "@noble/ciphers/chacha.js";

const hex = (b) => Buffer.from(b).toString("hex");
const unhex = (h) => new Uint8Array(Buffer.from(h, "hex"));

export function parseNwcUri(uri) {
  if (!uri) throw new Error("NWC_URI is empty");
  const u = new URL(uri.trim());
  if (!["nostr+walletconnect:", "nostrwalletconnect:"].includes(u.protocol)) throw new Error("NWC_URI must start with nostr+walletconnect://");
  let wallet = (u.host || "").toLowerCase();
  if (!/^[0-9a-f]{64}$/.test(wallet)) {
    const cand = u.pathname.replace(/^\/+|\/+$/g, "").toLowerCase();
    if (/^[0-9a-f]{64}$/.test(cand)) wallet = cand; else throw new Error("NWC_URI wallet pubkey must be 64 hex chars");
  }
  const relays = u.searchParams.getAll("relay").filter(Boolean);
  if (!relays.length || !relays.every(r => /^wss?:\/\//.test(r))) throw new Error("NWC_URI needs relay=wss://...");
  const secret = (u.searchParams.get("secret") || "").toLowerCase();
  if (!/^[0-9a-f]{64}$/.test(secret)) throw new Error("NWC_URI secret must be 64 hex chars");
  return { wallet, relays, secret };
}

function ecdhX(secHex, peerXonlyHex) {
  const shared = secp256k1.getSharedSecret(unhex(secHex), unhex("02" + peerXonlyHex), true);
  return Buffer.from(shared.slice(1, 33));
}
const hmac = (k, m) => crypto.createHmac("sha256", k).update(m).digest();
function hkdfExpand(prk, info, len) {
  let out = Buffer.alloc(0), t = Buffer.alloc(0), i = 1;
  while (out.length < len) { t = hmac(prk, Buffer.concat([t, info, Buffer.from([i++])])); out = Buffer.concat([out, t]); }
  return out.subarray(0, len);
}
export const convKey = (sec, peer) => hmac(Buffer.from("nip44-v2"), ecdhX(sec, peer));
function msgKeys(ck, nonce) { const k = hkdfExpand(ck, nonce, 76); return [k.subarray(0, 32), k.subarray(32, 44), k.subarray(44, 76)]; }
function paddedLen(n) { if (n <= 32) return 32; const np = 1 << (Math.ceil(Math.log2(n))); const chunk = np <= 256 ? 32 : np / 8; return chunk * (Math.floor((n - 1) / chunk) + 1); }

export function nip44Encrypt(plaintext, ck) {
  const data = Buffer.from(plaintext, "utf8"), n = data.length;
  const nonce = crypto.randomBytes(32);
  const [ckey, cn, hk] = msgKeys(ck, nonce);
  const padded = Buffer.concat([Buffer.from([(n >> 8) & 255, n & 255]), data, Buffer.alloc(paddedLen(n) - n)]);
  const ct = Buffer.from(chacha20(ckey, cn, padded));
  return Buffer.concat([Buffer.from([2]), nonce, ct, hmac(hk, Buffer.concat([nonce, ct]))]).toString("base64");
}
export function nip44Decrypt(payload, ck) {
  if (payload.length < 132 || payload[0] === "#") throw new Error("unsupported NIP-44 payload");
  const raw = Buffer.from(payload, "base64");
  if (raw.length < 99 || raw[0] !== 2) throw new Error("unknown NIP-44 version");
  const nonce = raw.subarray(1, 33), ct = raw.subarray(33, -32), mac = raw.subarray(-32);
  const [ckey, cn, hk] = msgKeys(ck, nonce);
  if (!crypto.timingSafeEqual(mac, hmac(hk, Buffer.concat([nonce, ct])))) throw new Error("invalid NIP-44 MAC");
  const padded = Buffer.from(chacha20(ckey, cn, ct));
  const n = (padded[0] << 8) | padded[1];
  if (n === 0 || padded.length !== 2 + paddedLen(n)) throw new Error("invalid NIP-44 padding");
  return padded.subarray(2, 2 + n).toString("utf8");
}
export function nip04Encrypt(plaintext, sec, peer) {
  const iv = crypto.randomBytes(16);
  const c = crypto.createCipheriv("aes-256-cbc", ecdhX(sec, peer), iv);
  return Buffer.concat([c.update(plaintext, "utf8"), c.final()]).toString("base64") + "?iv=" + iv.toString("base64");
}
export function nip04Decrypt(payload, sec, peer) {
  const [ct, iv] = payload.split("?iv=");
  if (!iv) throw new Error("malformed NIP-04 payload");
  const d = crypto.createDecipheriv("aes-256-cbc", ecdhX(sec, peer), Buffer.from(iv, "base64"));
  return Buffer.concat([d.update(Buffer.from(ct, "base64")), d.final()]).toString("utf8");
}

export function eventId(ev) {
  return crypto.createHash("sha256").update(JSON.stringify([0, ev.pubkey, ev.created_at, ev.kind, ev.tags, ev.content])).digest("hex");
}

export class NwcClient {
  constructor(uri, timeoutMs = 15000) {
    const cfg = parseNwcUri(uri);
    this.wallet = cfg.wallet; this.relays = cfg.relays; this._secret = cfg.secret;
    this.clientPub = hex(schnorr.getPublicKey(unhex(cfg.secret)));
    this.timeoutMs = timeoutMs;
    this.scheme = null;
  }
  encrypt(pt, scheme) { return scheme === "nip44_v2" ? nip44Encrypt(pt, convKey(this._secret, this.wallet)) : nip04Encrypt(pt, this._secret, this.wallet); }
  decrypt(ct) {
    if (ct.startsWith("#?")) throw new Error("unsupported NWC encryption");
    return ct.includes("?iv=") ? nip04Decrypt(ct, this._secret, this.wallet) : nip44Decrypt(ct, convKey(this._secret, this.wallet));
  }
  buildRequest(method, params, scheme) {
    const tags = [["p", this.wallet]];
    if (scheme === "nip44_v2") tags.push(["encryption", "nip44_v2"]);
    const ev = { pubkey: this.clientPub, created_at: Math.floor(Date.now() / 1000), kind: 23194, tags, content: this.encrypt(JSON.stringify({ method, params }), scheme) };
    ev.id = eventId(ev);
    ev.sig = hex(schnorr.sign(unhex(ev.id), unhex(this._secret)));
    return ev;
  }
  async request(method, params) {
    let last = null;
    for (const relay of this.relays) {
      try { return await this.requestOn(relay, method, params); }
      catch (e) { if (String(e.message).startsWith("NWC error")) throw e; last = e; }
    }
    throw new Error("NWC request failed: " + (last ? last.message : "no relay"));
  }
  requestOn(relay, method, params) {
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(relay);
      let scheme = this.scheme || "nip04", reqEv = null, done = false;
      const infoSub = "info" + crypto.randomBytes(3).toString("hex");
      const sub = "nwc" + crypto.randomBytes(3).toString("hex");
      const finish = (err, val) => { if (done) return; done = true; clearTimeout(timer); try { ws.close(); } catch {} err ? reject(err) : resolve(val); };
      const timer = setTimeout(() => finish(new Error("NWC timeout waiting for wallet response")), this.timeoutMs);
      const sendRequest = () => {
        this.scheme = scheme;
        ws.send(JSON.stringify(["REQ", sub, { kinds: [23195], "#p": [this.clientPub], since: Math.floor(Date.now() / 1000) - 60 }]));
        reqEv = this.buildRequest(method, params, scheme);
        ws.send(JSON.stringify(["EVENT", reqEv]));
      };
      ws.onopen = () => {
        if (this.scheme) return sendRequest();
        ws.send(JSON.stringify(["REQ", infoSub, { kinds: [13194], authors: [this.wallet], limit: 1 }]));
        setTimeout(() => { if (!reqEv && !done) { try { ws.send(JSON.stringify(["CLOSE", infoSub])); } catch {} sendRequest(); } }, 3000);
      };
      ws.onerror = () => finish(new Error("relay websocket error"));
      ws.onclose = () => finish(new Error("relay closed connection"));
      ws.onmessage = (m) => {
        let msg; try { msg = JSON.parse(typeof m.data === "string" ? m.data : Buffer.from(m.data).toString()); } catch { return; }
        if (!reqEv) {
          if (msg[0] === "EVENT" && msg[1] === infoSub && msg[2]?.kind === 13194) {
            const enc = (msg[2].tags || []).filter(t => t[0] === "encryption" && t[1]).map(t => t[1]);
            if (enc.length && enc[0].split(/\s+/).includes("nip44_v2")) scheme = "nip44_v2";
            try { ws.send(JSON.stringify(["CLOSE", infoSub])); } catch {}
            sendRequest();
          } else if (msg[0] === "EOSE" && msg[1] === infoSub) {
            try { ws.send(JSON.stringify(["CLOSE", infoSub])); } catch {}
            sendRequest();
          }
          return;
        }
        if (msg[0] === "OK" && msg[1] === reqEv.id && msg[2] === false) return finish(new Error("relay rejected NWC request event"));
        if (msg[0] !== "EVENT" || msg[1] !== sub) return;
        const resp = msg[2];
        if (resp.kind !== 23195 || resp.pubkey !== this.wallet) return;
        if (!(resp.tags || []).some(t => t[0] === "e" && t[1] === reqEv.id)) return;
        if (eventId(resp) !== resp.id) return;
        try { if (!schnorr.verify(unhex(resp.sig), unhex(resp.id), unhex(resp.pubkey))) return; } catch { return; }
        let body;
        try { body = JSON.parse(this.decrypt(resp.content)); } catch { return finish(new Error("could not decrypt NWC response")); }
        if (body.error) return finish(new Error("NWC error " + body.error.code + ": " + body.error.message));
        finish(null, body.result || {});
      };
    });
  }
  async makeInvoice(amountSats, memo) {
    const res = await this.request("make_invoice", { amount: Math.round(amountSats) * 1000, description: String(memo).slice(0, 200) });
    const invoice = res.invoice, ph = String(res.payment_hash || "").toLowerCase();
    if (!invoice || !/^[0-9a-f]{64}$/.test(ph)) throw new Error("wallet returned an unexpected make_invoice result");
    return { invoice, ph };
  }
  async lookupInvoice(paymentHash) {
    return this.request("lookup_invoice", { payment_hash: String(paymentHash).toLowerCase() });
  }
  async isSettled(paymentHash) {
    try { const r = await this.lookupInvoice(paymentHash); if (r.state) return r.state === "settled"; return Boolean(r.settled_at) || r.paid === true; }
    catch { return false; }
  }
}
