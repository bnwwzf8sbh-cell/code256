# Code256 — SHA-NI Bitcoin miner, 118-worker Stratum v1 fleet & L402 Lightning API

**Code256** is a complete, self-hostable Bitcoin mining stack built around Bitcoin Core 32.1:
a multi-threaded C++20 **SHA-NI** header hasher, a zero-dependency Python miner that builds
**consensus-safe** blocks from `getblocktemplate` (with an opt-in coinbase split that never
creates extra coins), a **Stratum v1** pool server with a Docker / cloud-init **118-worker fleet
kit**, and a **Netlify** live dashboard with an **L402** pay-per-call Lightning API that AI agents
can discover on their own.

**Live demo:** https://btc32-118-code256.netlify.app/ · **Source:** https://github.com/bnwwzf8sbh-cell/code256

## Architecture

```mermaid
flowchart LR
    N["bitcoind<br/>(getblocktemplate / submitblock)"] -->|JSON-RPC, cookie auth| M["code256_miner.py<br/>SHA-NI hasher + Stratum v1 server"]
    M -->|mining.notify / set_difficulty| F["118-worker fleet<br/>Docker Compose / cloud-init / SSH"]
    F -->|mining.submit shares| M
    M -->|submitblock| N
    N --> P["push_status.py<br/>HMAC-SHA256 signed telemetry"]
    P -->|POST /api/v1/miner-status| D["Netlify<br/>Live Miner dashboard + L402 Lightning API"]
    A["AI agents / clients"] -->|"HTTP 402 + macaroon + BOLT11"| D
```

## Highlights

- **Zero external Python dependencies** — the miner, Stratum server, workers and telemetry pusher use only the Python 3 standard library.
- **~69.5 MH/s on an 8-core SHA-NI CPU** — C++20 SHA-256d with midstate caching (the first 64 header bytes are hashed once); runtime SHA-NI detection with a scalar fallback.
- **Consensus-safe coinbase split** — `treasury_sats = floor(coinbasevalue * treasury_bps / 10000)`, so `total_coinbase_out <= subsidy + fees`. The treasury share is carved *out of* the normal reward: **zero extra coins**, valid on unmodified mainnet, signet and regtest.
- **Tested end to end** — **27/27 miner tests** (unit + live isolated regtest: solo mining, a SegWit mempool transaction with fees and witness commitment, Stratum v1) plus a **multi-worker Stratum fleet test** (4 concurrent workers, accepted shares, ≥ 2 blocks with the exact 90/10 split).
- **Stratum v1 for real hardware** — configurable share difficulty (e.g. `--difficulty 1024`) for Bitaxe, Antminer/Whatsminer or rented hashrate; workers never choose payout addresses, the server builds every coinbase.
- **L402 pay-per-call Lightning API** — HTTP 402 + HMAC-SHA256 macaroon + BOLT11 invoice, with NWC / phoenixd / LND backends (demo mode when none is configured).
- **Agent discovery built in** — [`/.well-known/agent.json`](https://btc32-118-code256.netlify.app/.well-known/agent.json), [`/.well-known/l402.json`](https://btc32-118-code256.netlify.app/.well-known/l402.json), [`/llms.txt`](https://btc32-118-code256.netlify.app/llms.txt) and [`/openapi.json`](https://btc32-118-code256.netlify.app/openapi.json).

## Repository layout

```
miner/
  code256_hasher.cpp          C++20 SHA-NI multi-threaded header grinder (+ --bench)
  code256_miner.py            getblocktemplate miner ("mine") and Stratum v1 server ("stratum")
  push_status.py              HMAC-signed telemetry pusher for the Netlify live dashboard
  test_miner.py               unit + isolated regtest end-to-end tests
  fleet/
    stratum_worker.py         Stratum v1 worker (stdlib only)
    Dockerfile                multi-stage worker image, runs as non-root
    docker-compose.fleet.yml  scale to 118 workers
    cloud-init-worker.sh      Ubuntu/Debian bootstrap -> systemd code256-worker
    fleet-launch.sh           start/stop local workers or roll out over SSH via hosts.txt
    test_fleet.py             4-worker regtest end-to-end test
netlify/
  netlify.toml                publish dir, functions, security/CORS headers
  netlify/functions/          L402 API, live explorer, miner-status ingest, NWC client, deploy kit
  public/                     dashboard, .well-known/agent.json, .well-known/l402.json,
                              llms.txt, openapi.json, robots.txt, sitemap.xml, deploy-miner page
```

## Quickstart

### Prerequisites

```bash
git clone https://github.com/bnwwzf8sbh-cell/code256.git
cd code256
sudo apt-get install -y build-essential g++ python3   # plus Bitcoin Core 32.1 (bitcoind, bitcoin-cli) on PATH
```

### (a) Compile & run the SHA-NI miner

```bash
cd miner
g++ -std=c++20 -O3 -march=native -pthread -o code256_hasher code256_hasher.cpp
./code256_hasher --bench --seconds 5          # real CPU MH/s

# isolated local regtest node
mkdir -p /tmp/code256-regtest
bitcoind -regtest -datadir=/tmp/code256-regtest -daemon
CLI="bitcoin-cli -regtest -datadir=/tmp/code256-regtest"
$CLI createwallet miner
MINER=$($CLI -rpcwallet=miner getnewaddress "" bech32)
TREASURY=$($CLI -rpcwallet=miner getnewaddress "" bech32m)

# solo CPU mining: 3 blocks, 90% miner / 10% treasury
python3 code256_miner.py mine --rpc-url http://127.0.0.1:18443 \
  --rpc-cookie /tmp/code256-regtest/regtest/.cookie \
  --miner-address "$MINER" --treasury-address "$TREASURY" --treasury-bps 1000 --blocks 3
```

On mainnet, point `--rpc-url http://127.0.0.1:8332 --rpc-cookie ~/.bitcoin/.cookie` at a fully
synced node and pass your own payout addresses (or put them in a git-ignored `mainnet.local.env`
as `MINER_ADDRESS` / `TREASURY_ADDRESS` / `TREASURY_BPS`). RPC credentials can also come from
`CODE256_RPC_USER` / `CODE256_RPC_PASSWORD`; they are never printed.

### (b) Stratum v1 server + Docker fleet

```bash
cd miner
# Stratum v1 server (lower share difficulty for real ASICs / many workers)
python3 code256_miner.py stratum --rpc-url http://127.0.0.1:18443 \
  --rpc-cookie /tmp/code256-regtest/regtest/.cookie \
  --miner-address "$MINER" --treasury-address "$TREASURY" --treasury-bps 1000 \
  --host 0.0.0.0 --port 3333 --difficulty 1024

# 4 local workers
cd fleet
./fleet-launch.sh --host 127.0.0.1 --port 3333
./fleet-launch.sh status && ./fleet-launch.sh stop

# or 118 Docker workers
docker build -f Dockerfile -t code256-worker ..
STRATUM_HOST=<STRATUM_HOST> STRATUM_PORT=3333 THREADS=2 \
  docker compose -f docker-compose.fleet.yml up -d --scale worker=118

# or fresh VPSs via cloud-init user-data
STRATUM_HOST=<STRATUM_HOST> WORKER_NAME=worker-007 THREADS=2 bash cloud-init-worker.sh
```

See [miner/README.md](miner/README.md) and [miner/fleet/README.md](miner/fleet/README.md) for all options.

### (c) Deploy the Netlify L402 dashboard & API

```bash
cd netlify
npm install
npx netlify deploy --build            # preview
npx netlify deploy --build --prod     # production
```

Optional environment variables (set them in the Netlify UI, never commit them):

| Variable | Purpose |
| --- | --- |
| `NWC_URI` | Nostr Wallet Connect (receive-only recommended) for live Lightning invoices |
| `PHOENIXD_URL` + `PHOENIXD_PASSWORD` | phoenixd backend |
| `LND_REST_URL` + `LND_MACAROON_HEX` | LND REST backend |
| `L402_MACAROON_KEY` | macaroon signing key; also verifies telemetry POSTs to `/api/v1/miner-status` |

Without a backend the API runs in **demo-l402** mode (simulated invoices, no real sats move).

Push live node/miner telemetry to your deployment:

```bash
cd miner
export BITCOIN_DATADIR=~/.bitcoin
export MINER_STATUS_URL=https://<your-site>.netlify.app/api/v1/miner-status
export L402_MACAROON_KEY_FILE=/path/to/keyfile    # or L402_MACAROON_KEY
python3 push_status.py --loop 60
```

### (d) Run the test suites

```bash
cd miner
g++ -std=c++20 -O3 -march=native -pthread -o code256_hasher code256_hasher.cpp
python3 test_miner.py -v          # 27 tests: unit + isolated regtest node in /tmp
python3 fleet/test_fleet.py       # 4-worker Stratum fleet on an isolated regtest node

# if bitcoind is not on PATH:
BITCOIN_RELEASE=/path/to/bitcoin/bin python3 test_miner.py -v
```

Both suites start their own temporary regtest `bitcoind` on ephemeral ports and remove it afterwards.

## Security & consensus invariants

- **No extra coins.** `miner_sats + treasury_sats == coinbasevalue == subsidy + fees`; `0 <= treasury_bps <= 5000`. Blocks are verified by unmodified consensus rules.
- **Coinbase layout** `BIP-34 height | "code256/118" | extranonce`, outputs `[miner payout, treasury payout (if bps > 0), OP_RETURN witness commitment]`.
- **Address checks.** Only bech32/bech32m SegWit payout addresses (`bc1q…`, `bc1p…`, `tb1…`, `bcrt1…`), validated against the node's network, including checksum.
- **Workers cannot redirect rewards.** The Stratum server builds every coinbase; workers only grind nonces.
- **No secrets in the repo.** No keys, seeds, NWC URIs, macaroon keys or payout addresses are committed; local config lives in git-ignored `*.local.env` files and secrets are read from environment variables at runtime.
- **Telemetry is authenticated.** Status POSTs are HMAC-SHA256 signed and validated against a strict field whitelist; only known public fields are stored.
- **Network hygiene.** Keep RPC on localhost; Stratum v1 is unencrypted, so use a VPN/private network between workers and server and open port 3333 only as needed.
- **Honest hashrate.** Throughput scales with physical cores / ASICs, not process count; CPU solo mining is a lottery.

## License

[MIT](LICENSE) © 2026 AiVault / Code256 contributors
