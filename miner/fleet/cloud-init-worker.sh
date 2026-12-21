#!/bin/bash
# cloud-init-worker.sh - bootstrap a fresh Ubuntu/Debian VPS as a Code256 Stratum v1 worker.
#
# Use as cloud-init user-data (it is a plain shell script starting with #!), or run it as root:
#   STRATUM_HOST=<STRATUM_HOST> WORKER_NAME=worker-007 THREADS=2 bash cloud-init-worker.sh
#
# Source files: put code256_hasher.cpp and stratum_worker.py next to this script, OR point
# CODE256_SOURCE_URL at a tarball (.tar.gz) that contains both files (any directory layout).
# The worker holds no keys and no payout address: the Stratum server builds every coinbase, so
# rewards go to the server's configured <PAYOUT_ADDRESS>.
set -euo pipefail

STRATUM_HOST="${STRATUM_HOST:-STRATUM_HOST}"
STRATUM_PORT="${STRATUM_PORT:-3333}"
WORKER_NAME="${WORKER_NAME:-worker-001}"
THREADS="${THREADS:-2}"
CODE256_SOURCE_URL="${CODE256_SOURCE_URL:-}"
INSTALL_DIR=/opt/code256-worker

if [ "$STRATUM_HOST" = "STRATUM_HOST" ]; then
  echo "Set STRATUM_HOST to your Stratum server hostname/IP before running." >&2
  exit 2
fi
if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root (cloud-init runs as root)." >&2
  exit 2
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends g++ python3 curl ca-certificates tar

mkdir -p "$INSTALL_DIR" /tmp/code256-src
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$SRC_DIR/code256_hasher.cpp" ] && [ -f "$SRC_DIR/stratum_worker.py" ]; then
  cp "$SRC_DIR/code256_hasher.cpp" "$SRC_DIR/stratum_worker.py" /tmp/code256-src/
elif [ -n "$CODE256_SOURCE_URL" ]; then
  curl -fsSL "$CODE256_SOURCE_URL" -o /tmp/code256-src/src.tar.gz
  tar -xzf /tmp/code256-src/src.tar.gz -C /tmp/code256-src
  find /tmp/code256-src -name code256_hasher.cpp -exec cp {} /tmp/code256-src/ \;
  find /tmp/code256-src -name stratum_worker.py -exec cp {} /tmp/code256-src/ \;
else
  echo "No sources found: place code256_hasher.cpp and stratum_worker.py beside this script or set CODE256_SOURCE_URL." >&2
  exit 2
fi

g++ -O3 -std=c++20 -pthread -o "$INSTALL_DIR/code256_hasher" /tmp/code256-src/code256_hasher.cpp
install -m 0755 /tmp/code256-src/stratum_worker.py "$INSTALL_DIR/stratum_worker.py"
rm -rf /tmp/code256-src

id -u code256 >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin code256
chown -R code256:code256 "$INSTALL_DIR"

cat > /etc/systemd/system/code256-worker.service <<UNIT
[Unit]
Description=Code256 Stratum v1 worker ($WORKER_NAME)
After=network-online.target
Wants=network-online.target

[Service]
User=code256
WorkingDirectory=$INSTALL_DIR
Environment=STRATUM_HOST=$STRATUM_HOST
Environment=STRATUM_PORT=$STRATUM_PORT
Environment=WORKER_NAME=$WORKER_NAME
Environment=THREADS=$THREADS
Environment=STATS_FORMAT=json
ExecStart=/usr/bin/python3 $INSTALL_DIR/stratum_worker.py
Restart=always
RestartSec=5
Nice=5

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now code256-worker.service
echo "code256-worker $WORKER_NAME started -> stratum+tcp://$STRATUM_HOST:$STRATUM_PORT (logs: journalctl -u code256-worker -f)"
