// /api/v1/deploy-kit — "Deploy Your Own Miner" kit, $25 one-time, paid over Lightning via L402.
// Reuses the existing L402 macaroon + invoice machinery of api.mjs (no new environment variables).
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const PRICE_USD = 25;
const MEMO = "Code256 Deploy Your Own Miner Kit ($25)";

function readKit(name) {
  for (const p of [path.join(HERE, "kit", name), path.join(process.cwd(), "netlify/functions/kit", name), path.join(process.cwd(), "kit", name)]) {
    try { return fs.readFileSync(p, "utf8"); } catch {}
  }
  return null;
}

export async function btcUsd() {
  try {
    const r = await fetch("https://mempool.space/api/v1/prices", { headers: { Accept: "application/json" }, signal: AbortSignal.timeout(6000) });
    if (r.ok) { const j = await r.json(); const usd = Number(j.USD); if (Number.isFinite(usd) && usd > 0) return { usd, source: "mempool.space" }; }
  } catch {}
  return { usd: 100000, source: "fallback" };
}

function steps() {
  return [
    { step: 1, title: "Prerequisites", commands: ["sudo apt-get update && sudo apt-get install -y build-essential g++ python3", "# Bitcoin Core 32.1 (bitcoind + bitcoin-cli) installed and on PATH"] },
    { step: 2, title: "Pruned mainnet node (bitcoin.conf)", commands: [
      "mkdir -p ~/.bitcoin && cat > ~/.bitcoin/bitcoin.conf <<'EOF'\nchain=main\nserver=1\nprune=4000\nrpcbind=127.0.0.1\nrpcallowip=127.0.0.1\ndbcache=1024\nEOF",
      "bitcoind -daemon",
      "bitcoin-cli getblockchaininfo   # wait until initialblockdownload is false before mining",
    ] },
    { step: 3, title: "Build the C++20 SHA-NI hasher", commands: ["g++ -std=c++20 -O3 -march=native -pthread -o code256_hasher code256_hasher.cpp", "./code256_hasher --help   # usage: --header <160 hex> (--target <64 hex>|--bits <8 hex>) [--threads T]"] },
    { step: 4, title: "Set payout addresses (your own bc1q or bc1p wallet)", commands: [
      "export MINER_ADDRESS=<your bc1q or bc1p payout address>",
      "export TREASURY_ADDRESS=<your treasury bc1q or bc1p address>   # only needed if you opt in to a split",
      "export TREASURY_BPS=0   # opt-in split in basis points (0 = off, max 5000). 1000 = 90% miner / 10% treasury, carved OUT of the normal reward (0 extra coins)",
    ] },
    { step: 5, title: "Solo CPU mining (mine mode)", commands: ["python3 code256_miner.py mine --rpc-url http://127.0.0.1:8332 --rpc-cookie ~/.bitcoin/.cookie --threads 8 --blocks 0"] },
    { step: 6, title: "Stratum v1 server for ASICs / Bitaxe / Antminer / rented hashrate", commands: ["python3 code256_miner.py stratum --rpc-url http://127.0.0.1:8332 --rpc-cookie ~/.bitcoin/.cookie --host 0.0.0.0 --port 3333 --difficulty 1024"] },
    { step: 7, title: "Connect an ASIC / Bitaxe / Antminer", commands: [
      "Pool URL:  stratum+tcp://<your-server-ip>:3333",
      "Worker:    <your MINER_ADDRESS> (any worker name is accepted)",
      "Password:  x",
      "Share difficulty: set by the server with --difficulty 1024",
    ] },
    { step: 8, title: "Notes", commands: [
      "RPC credentials come from --rpc-cookie (preferred) or CODE256_RPC_USER / CODE256_RPC_PASSWORD environment variables.",
      "Coinbase outputs mature after 100 confirmations.",
      "The treasury split is opt-in and carved out of the block reward: miner_sats + treasury_sats == subsidy + fees.",
      "Solo mining on Bitcoin mainnet is a lottery; pools or rented hashrate give steadier returns.",
    ] },
  ];
}

export async function handleDeployKit(req, l402) {
  const url = new URL(req.url);
  if (req.method !== "GET" && req.method !== "HEAD") return l402.json(405, { error: "method not allowed" });
  const backend = l402.backendName();
  const { usd, source } = await btcUsd();
  const sats = Math.max(1, Math.round((PRICE_USD / usd) * 1e8));
  const auth = req.headers.get("authorization");
  const pricing = { price_usd: PRICE_USD, btc_usd: usd, btc_usd_source: source, price_sats: sats };
  try {
    if (!auth) {
      const r = await l402.challenge("deploy-kit", "kit", backend, { amount: sats, memo: MEMO });
      const body = await r.json();
      return l402.json(402, { ...body, ...pricing, product: "Deploy Your Own Miner kit", page: "/deploy-miner" }, { "WWW-Authenticate": r.headers.get("WWW-Authenticate") || "" });
    }
    return await l402.unlock("deploy-kit", "kit", auth, backend, async () => {
      const hasher = readKit("code256_hasher.cpp"), miner = readKit("code256_miner.py");
      if (hasher == null || miner == null) return { __error: "kit sources unavailable", status: 500 };
      return {
        title: "Code256 Custom Bitcoin Miner & Stratum v1 Deployment Kit",
        ...pricing,
        quick_install_steps: steps(),
        bitcoin_conf_pruned_mainnet: "chain=main\nserver=1\nprune=4000\nrpcbind=127.0.0.1\nrpcallowip=127.0.0.1\ndbcache=1024\n",
        stratum_connection: { url: "stratum+tcp://<your-server-ip>:3333", worker: "<your payout address>", password: "x", difficulty: 1024, compatible: ["Bitaxe", "Antminer", "other Stratum v1 SHA-256 ASICs", "rented hashrate"] },
        files: {
          "code256_hasher.cpp": { language: "C++20", sha256: l402.sha256hex(hasher), bytes: Buffer.byteLength(hasher) },
          "code256_miner.py": { language: "Python 3 (stdlib only)", sha256: l402.sha256hex(miner), bytes: Buffer.byteLength(miner) },
        },
        code256_hasher_cpp: hasher,
        code256_miner_py: miner,
      };
    });
  } catch (e) {
    return l402.json(502, { error: "Lightning backend error", detail: String(e.message || e) });
  }
}
