# Code256 / 118^118 Stratum v1 worker fleet kit

Connect any number of workers (`worker-001` .. `worker-118`) to the Stratum v1 server
(`../code256_miner.py stratum`). **Workers never choose a payout address**: the server builds every
coinbase, so all rewards from every worker go to the server's configured payout addresses
(`--miner-address <PAYOUT_ADDRESS>` / `--treasury-address <PAYOUT_ADDRESS>`, 90/10 split with
`--treasury-bps 1000`). No keys, passwords or wallet addresses are stored in this kit.

| File | Purpose |
| --- | --- |
| `stratum_worker.py` | Stratum v1 client (Python 3 stdlib only). `mining.subscribe` -> `mining.authorize` (`--worker worker-001 --password x`), handles `mining.set_difficulty` / `mining.notify`, builds coinbase = `coinb1 + extranonce1 + extranonce2 + coinb2`, merkle root from the branch, grinds nonces with `code256_hasher` (found in `./` or `../`), verifies each result, submits with `mining.submit`, auto-reconnects with backoff, prints periodic stats (text or `--stats-format json`). |
| `Dockerfile` | Multi-stage image: compiles `code256_hasher.cpp` (`g++ -O3 -std=c++20 -pthread`), bundles `stratum_worker.py`, runs as non-root. Env: `STRATUM_HOST`, `STRATUM_PORT=3333`, `WORKER_NAME`, `THREADS=2`. Build context is `miner/`. |
| `docker-compose.fleet.yml` | `worker` service for `docker compose ... up -d --scale worker=118`. |
| `cloud-init-worker.sh` | Ubuntu/Debian cloud-init / root bootstrap that installs a `code256-worker` systemd service pointed at `STRATUM_HOST:3333`. |
| `fleet-launch.sh` | Starts/stops/checks N local workers, or rolls out `worker-001..` over SSH to hosts listed in `hosts.txt`. |
| `test_fleet.py` | End-to-end regtest test with 4 concurrent workers. |

## Worker options

```bash
python3 stratum_worker.py --host <STRATUM_HOST> --port 3333 --worker worker-001 --password x \
  --threads 2 [--stats-interval 30] [--stats-format text|json] [--duration SEC] [--max-shares N] [--no-reconnect]
# env equivalents: STRATUM_HOST STRATUM_PORT WORKER_NAME STRATUM_PASSWORD THREADS STATS_INTERVAL STATS_FORMAT
```

The server decides share difficulty (`--difficulty` on `code256_miner.py stratum`). With the default
(share difficulty = network difficulty) every accepted share is a block, which is convenient on
regtest; for real hardware run the server with e.g. `--difficulty 1024`.

## 1. Local multi-worker test

```bash
cd miner
# terminal 1: Stratum server on a local node (payout addresses stay on the server side)
python3 code256_miner.py stratum --rpc-url http://127.0.0.1:8332 --rpc-cookie <cookie> \
  --miner-address <PAYOUT_ADDRESS> --treasury-address <PAYOUT_ADDRESS> --treasury-bps 1000 \
  --port 3333 --difficulty 1024

# terminal 2: 4 local workers (default), then status / stop
cd fleet
./fleet-launch.sh --host 127.0.0.1 --port 3333            # worker-001 .. worker-004
./fleet-launch.sh status
./fleet-launch.sh stop
```

Logs and PIDs go to `fleet/logs/` and `fleet/run/`.

Automated verification: `python3 test_fleet.py` starts a temporary regtest node in
`/tmp/code256-fleet-regtest`, runs the Stratum server, connects `worker-001..worker-004`, checks
authorization, accepted shares and >= 2 blocks with the exact 90/10 coinbase split, then removes the
temporary node.

## 2. Docker Compose, 118 workers

```bash
cd miner/fleet
docker build -f Dockerfile -t code256-worker ..
STRATUM_HOST=<STRATUM_HOST> STRATUM_PORT=3333 THREADS=2 \
  docker compose -f docker-compose.fleet.yml up -d --scale worker=118
docker compose -f docker-compose.fleet.yml logs -f
docker compose -f docker-compose.fleet.yml down
```

Compose labels replicas `worker-1`, `worker-2`, ...; the server gives each connection its own
extranonce1, so identical `WORKER_NAME` values never collide. Spread replicas over many hosts
(Docker Swarm / one compose project per VPS) - see the note below.

## 3. Multi-VPS rollout with hosts.txt

```bash
cd miner/fleet
printf '%s\n' vps-01.example vps-02.example > hosts.txt     # one SSH host per line, key-based login
./fleet-launch.sh --hosts hosts.txt --count 118 --host <STRATUM_HOST> --port 3333 --ssh-user root --threads 2
```

The i-th host gets `worker-00i`: the script copies `stratum_worker.py` and `code256_hasher.cpp`,
compiles the hasher remotely (needs `g++`, `python3`) and starts the worker with `nohup`.

Fresh VPS via cloud-init user-data (sources next to the script, or `CODE256_SOURCE_URL` pointing at a
tarball containing `code256_hasher.cpp` and `stratum_worker.py`):

```bash
# prepend before the script body when passing user-data, or export beforehand:
STRATUM_HOST=<STRATUM_HOST> WORKER_NAME=worker-007 THREADS=2 bash cloud-init-worker.sh
journalctl -u code256-worker -f
```

Open TCP 3333 on the server only as needed; Stratum v1 is unencrypted, so prefer a VPN/private
network (e.g. Tailscale) between workers and server. Never expose the node's RPC port.

## Honest note on hashrate

Real hashrate scales with **physical** CPU cores, ASICs or rented SHA-256 hash, not with the number
of processes. 118 worker processes on one 8-core CPU do not mine faster than one 8-thread process
(~70 MH/s on this machine); they only add overhead. Use 118 workers when you have ~118 separate
machines/VPSs/containers on separate cores, or point ASICs / rented hashrate at the same Stratum
server. Even then, CPU fleets are tiny compared with the Bitcoin network, so solo rewards remain a
lottery; pool (FPPS/PPS+) payouts are the steady option for real hardware.
