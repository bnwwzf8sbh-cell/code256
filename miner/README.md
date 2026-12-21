# Code256 / 118^118 custom Bitcoin miner + Stratum v1 server

A real, working solo miner for **Bitcoin Core 32.1 · 118^118**:

| File | Purpose |
| --- | --- |
| `code256_hasher.cpp` / `code256_hasher` | Multi-threaded C++20 SHA-256d header grinder with midstate (first 64 header bytes hashed once), x86 SHA-NI with scalar fallback, JSON output, `--bench` |
| `code256_miner.py` | JSON-RPC client (`getblocktemplate` / `submitblock` / `getblockchaininfo`), consensus block builder with opt-in coinbase split, `mine` and `stratum` modes |
| `test_miner.py` | Unit tests + live end-to-end regtest tests on an isolated temporary node |
| `mainnet.local.env` | Local payout config (mode 0600, git-ignored via `*.local.env`) |

## Consensus safety: no extra coins

The treasury share is **carved out of** the normal reward:

    treasury_sats = floor(coinbasevalue * treasury_bps / 10000)      (0 <= treasury_bps <= 5000)
    miner_sats    = coinbasevalue - treasury_sats
    miner_sats + treasury_sats == coinbasevalue == subsidy + fees

The block pays out exactly what consensus allows, so it is valid under unmodified Bitcoin
mainnet, signet and regtest rules. The split is decided by whoever builds the block
(this miner / Stratum server); it never mints coins. Note: the node's own `-code256rewardbps`
option only affects block templates built by `bitcoind` itself and is restricted to regtest in
this build. Blocks submitted here carry their own coinbase, so `--treasury-bps` works on every network.

Coinbase layout: `BIP-34 height | "code256/118" | extranonce`, outputs
`[miner payout, treasury payout (if bps > 0), OP_RETURN witness commitment]`.
Payout addresses: bech32 / bech32m SegWit (`bc1q…`, `bc1p…`, `tb1q…`, `tb1p…`, `bcrt1q…`, `bcrt1p…`),
checked against the node's network.

## Build

```bash
cd miner
g++ -std=c++20 -O3 -march=native -pthread -o code256_hasher code256_hasher.cpp
./code256_hasher --bench --seconds 5          # real CPU MH/s
python3 test_miner.py -v                     # full suite incl. live regtest
```

Hasher options: `--header <160 hex> (--target <64 hex big-endian> | --bits <8 hex>) [--start-nonce N] [--max-nonces N] [--threads T] [--scalar]`, `--hash-only`, `--bench [--seconds S]`.

RPC credentials: `--rpc-cookie <path to .cookie>` or env `CODE256_RPC_USER` / `CODE256_RPC_PASSWORD`.

## Local regtest mining

```bash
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

# Stratum v1 server on regtest
python3 code256_miner.py stratum --rpc-url http://127.0.0.1:18443 \
  --rpc-cookie /tmp/code256-regtest/regtest/.cookie \
  --miner-address "$MINER" --treasury-address "$TREASURY" --treasury-bps 1000 --port 3333

$CLI stop
```

## Mainnet Stratum / solo mining against your bitcoind

`bitcoind` must be fully synced on mainnet with RPC reachable on localhost. Put the payout
addresses in `mainnet.local.env`:

```bash
# mainnet.local.env  (keep mode 0600)
MINER_ADDRESS=<YOUR_BC1P_ADDRESS>
TREASURY_ADDRESS=<YOUR_BC1P_ADDRESS>
TREASURY_BPS=1000
```

```bash
cd miner
set -a; . ./mainnet.local.env; set +a

# Stratum v1 server for external ASICs / rented hashrate
python3 code256_miner.py stratum --rpc-url http://127.0.0.1:8332 \
  --rpc-cookie ~/.bitcoin/.cookie --treasury-bps "$TREASURY_BPS" --host 0.0.0.0 --port 3333

# or solo CPU mining (lottery odds with CPU hashrate)
python3 code256_miner.py mine --rpc-url http://127.0.0.1:8332 \
  --rpc-cookie ~/.bitcoin/.cookie --treasury-bps "$TREASURY_BPS" --blocks 0 --threads "$(nproc)"
```

Command-line `--miner-address` / `--treasury-address` / `--treasury-bps` override the env values.
Only Genesis approves mainnet deployment and payout parameters.

By default the Stratum share difficulty equals the network difficulty, so every accepted share is
a full block (ideal for regtest). For real ASICs set a lower share difficulty so the server sees
regular shares, e.g. `--difficulty 1024` (Bitaxe-class) or higher for larger machines. Shares below
the network target are acknowledged as shares; only shares meeting the network target are
submitted with `submitblock`.

## Pointing hardware / rented hashrate at the server

* **Bitaxe (AxeOS, Settings, Stratum):** URL `stratum+tcp://<your-vps>:3333`, user `code256.bitaxe`, password `x`.
* **Antminer / Whatsminer (web UI, Miner Configuration, Pools):** URL `stratum+tcp://<your-vps>:3333`, worker `code256.ant1`, password `x`.
* **NiceHash / MiningRigRentals:** pool URL `stratum+tcp://<your-vps>:3333` (SHA-256 algorithm), worker `code256.rental`.

Open TCP port 3333 on the VPS firewall only as needed. Stratum v1 is unencrypted; put it behind a
VPN/TLS tunnel if you want transport privacy. Never expose the RPC port publicly.

## Test suite

`python3 test_miner.py` starts `bitcoind` (from PATH, or `$BITCOIND` / `$BITCOIN_RELEASE`) on regtest in
`/tmp/code256-miner-regtest` with ephemeral ports, mines 3 blocks with `mine` (90/10 split), mines
one block containing a real SegWit mempool transaction (checks fees and the witness commitment),
then runs the Stratum v1 server with a real Stratum client, and verifies every block with
`getblock <hash> 2`. The temporary node is stopped and its datadir removed afterwards.
