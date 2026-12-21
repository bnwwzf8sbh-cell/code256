#!/bin/bash
# fleet-launch.sh - launch N Code256 Stratum v1 workers (worker-001 .. worker-118).
#
# Local (safe default: 4 workers on this machine):
#   ./fleet-launch.sh --host 127.0.0.1 --port 3333 [--count 4] [--threads 2]
#   ./fleet-launch.sh status | stop
#
# Multi-VPS rollout (one SSH host per line in hosts.txt, names worker-001.. in order):
#   ./fleet-launch.sh --hosts hosts.txt --count 118 --host <STRATUM_HOST> --port 3333 \
#       [--ssh-user root] [--threads 2] [--remote-dir /opt/code256-worker]
#   Each remote host needs python3 + g++ (or prebuilt ./code256_hasher for the same CPU arch),
#   and key-based SSH access. Use cloud-init-worker.sh for fresh VPS images instead.
#
# Rewards: workers never choose a payout address; the Stratum server's coinbase pays
# <PAYOUT_ADDRESS>, so every worker in the fleet pays the same wallet.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
MINER_DIR="$(dirname "$HERE")"
RUN_DIR="$HERE/run"
LOG_DIR="$HERE/logs"
COUNT=""
HOSTS_FILE=""
STRATUM_HOST="${STRATUM_HOST:-127.0.0.1}"
STRATUM_PORT="${STRATUM_PORT:-3333}"
THREADS="${THREADS:-}"
SSH_USER="${SSH_USER:-root}"
REMOTE_DIR="/opt/code256-worker"
STATS_FORMAT="json"
CMD="start"

usage() { sed -n '2,16p' "$0"; }

while [ $# -gt 0 ]; do
  case "$1" in
    start|stop|status) CMD="$1" ;;
    --count) COUNT="$2"; shift ;;
    --hosts) HOSTS_FILE="$2"; shift ;;
    --host) STRATUM_HOST="$2"; shift ;;
    --port) STRATUM_PORT="$2"; shift ;;
    --threads) THREADS="$2"; shift ;;
    --ssh-user) SSH_USER="$2"; shift ;;
    --remote-dir) REMOTE_DIR="$2"; shift ;;
    --stats-format) STATS_FORMAT="$2"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage; exit 2 ;;
  esac
  shift
done

if [ -z "$COUNT" ]; then
  if [ -n "$HOSTS_FILE" ]; then COUNT=118; else COUNT=4; fi
fi
if ! [[ "$COUNT" =~ ^[0-9]+$ ]] || [ "$COUNT" -lt 1 ] || [ "$COUNT" -gt 118 ]; then
  echo "--count must be between 1 and 118" >&2; exit 2
fi

wname() { printf "worker-%03d" "$1"; }

build_hasher() {
  if [ ! -x "$MINER_DIR/code256_hasher" ] || [ "$MINER_DIR/code256_hasher.cpp" -nt "$MINER_DIR/code256_hasher" ]; then
    g++ -O3 -std=c++20 -pthread -o "$MINER_DIR/code256_hasher" "$MINER_DIR/code256_hasher.cpp"
  fi
}

local_start() {
  build_hasher
  mkdir -p "$RUN_DIR" "$LOG_DIR"
  local cores; cores="$(nproc)"
  local threads="${THREADS:-}"
  if [ -z "$threads" ]; then threads=$(( cores / COUNT )); [ "$threads" -lt 1 ] && threads=1; fi
  if [ $(( COUNT * threads )) -gt "$cores" ]; then
    echo "note: $COUNT workers x $threads threads oversubscribes $cores CPU cores; total hashrate will not exceed one fully loaded process." >&2
  fi
  for i in $(seq 1 "$COUNT"); do
    local w; w="$(wname "$i")"
    if [ -f "$RUN_DIR/$w.pid" ] && kill -0 "$(cat "$RUN_DIR/$w.pid")" 2>/dev/null; then
      echo "$w already running (pid $(cat "$RUN_DIR/$w.pid"))"; continue
    fi
    nohup python3 "$HERE/stratum_worker.py" --host "$STRATUM_HOST" --port "$STRATUM_PORT" \
      --worker "$w" --password x --threads "$threads" --stats-format "$STATS_FORMAT" \
      > "$LOG_DIR/$w.log" 2>&1 < /dev/null &
    echo $! > "$RUN_DIR/$w.pid"
    echo "started $w pid $! -> stratum+tcp://$STRATUM_HOST:$STRATUM_PORT threads=$threads"
  done
}

local_stop() {
  [ -d "$RUN_DIR" ] || { echo "no local workers"; return 0; }
  for f in "$RUN_DIR"/*.pid; do
    [ -f "$f" ] || continue
    local pid; pid="$(cat "$f")"
    if kill -0 "$pid" 2>/dev/null; then kill -TERM "$pid"; echo "stopped $(basename "$f" .pid) pid $pid"; fi
    rm -f "$f"
  done
}

local_status() {
  [ -d "$RUN_DIR" ] || { echo "no local workers"; return 0; }
  for f in "$RUN_DIR"/*.pid; do
    [ -f "$f" ] || continue
    local w pid state; w="$(basename "$f" .pid)"; pid="$(cat "$f")"
    if kill -0 "$pid" 2>/dev/null; then state=running; else state=dead; fi
    local last; last="$(grep -E '^\{' "$LOG_DIR/$w.log" 2>/dev/null | tail -n 1 || true)"
    echo "$w pid=$pid $state ${last:-}"
  done
}

remote_rollout() {
  [ -f "$HOSTS_FILE" ] || { echo "hosts file not found: $HOSTS_FILE" >&2; exit 2; }
  build_hasher
  local threads="${THREADS:-2}"
  local i=0 ok=0 fail=0
  while IFS= read -r host || [ -n "$host" ]; do
    host="$(echo "$host" | sed 's/#.*//' | xargs || true)"
    [ -z "$host" ] && continue
    i=$(( i + 1 ))
    [ "$i" -gt "$COUNT" ] && break
    local w; w="$(wname "$i")"
    local target="$SSH_USER@$host"
    echo "== $w -> $target"
    if ssh -o BatchMode=yes -o ConnectTimeout=15 "$target" "mkdir -p '$REMOTE_DIR'" \
       && scp -q -o BatchMode=yes "$HERE/stratum_worker.py" "$MINER_DIR/code256_hasher.cpp" "$target:$REMOTE_DIR/" \
       && ssh -o BatchMode=yes "$target" "cd '$REMOTE_DIR' && (command -v g++ >/dev/null && g++ -O3 -std=c++20 -pthread -o code256_hasher code256_hasher.cpp || true) && chmod 755 stratum_worker.py && pkill -f 'stratum_worker.py --worker $w' || true; nohup python3 stratum_worker.py --host '$STRATUM_HOST' --port '$STRATUM_PORT' --worker '$w' --password x --threads '$threads' --stats-format json > '$w.log' 2>&1 < /dev/null & echo started $w"; then
      ok=$(( ok + 1 ))
    else
      echo "   FAILED on $target" >&2; fail=$(( fail + 1 ))
    fi
  done < "$HOSTS_FILE"
  echo "rollout: $ok started, $fail failed (requested up to $COUNT)"
}

if [ -n "$HOSTS_FILE" ]; then
  [ "$CMD" = start ] || { echo "stop/status for remote hosts: ssh in and use pkill -f stratum_worker.py / tail the worker log" >&2; exit 2; }
  remote_rollout
else
  case "$CMD" in
    start) local_start ;;
    stop) local_stop ;;
    status) local_status ;;
  esac
fi
