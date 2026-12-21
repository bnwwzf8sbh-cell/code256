#!/usr/bin/env python3
"""push_status.py - push live miner/node telemetry to the Code256 Netlify site.

Reads bitcoin-cli getblockchaininfo + getconnectioncount and checks whether the miner /
Stratum processes are running, signs the JSON with HMAC-SHA256 using the L402 macaroon key (read in memory from the
L402_MACAROON_KEY environment variable or from the file named by L402_MACAROON_KEY_FILE,
never printed), and POSTs it to /api/v1/miner-status.

  push_status.py --once        push one snapshot
  push_status.py --loop 60     push every 60 seconds
"""
import argparse, datetime, hashlib, hmac, json, os, subprocess, sys, time, urllib.request, urllib.error

CLI = os.environ.get("BITCOINCLI", "bitcoin-cli")
DATADIR = os.environ.get("BITCOIN_DATADIR", os.path.expanduser("~/.bitcoin"))
URL = os.environ.get("MINER_STATUS_URL", "https://btc32-118-code256.netlify.app/api/v1/miner-status")
BENCH_MHS = 69.5


def cli(*args):
    return subprocess.check_output([CLI, "-datadir=" + DATADIR, *args], text=True, timeout=30).strip()


def running(pattern):
    return subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0


def snapshot():
    d = json.loads(cli("getblockchaininfo"))
    peers = int(cli("getconnectioncount"))
    miner = running("code256_miner[.]py mine")
    stratum = running("code256_miner[.]py stratum")
    ibd = bool(d.get("initialblockdownload", True))
    live = (miner or stratum) and not ibd
    return {
        "state": "mining" if live else "syncing",
        "chain": d["chain"],
        "blocks": int(d["blocks"]),
        "headers": int(d["headers"]),
        "sync_pct": round(float(d["verificationprogress"]) * 100, 4),
        "peers": peers,
        "initial_block_download": ibd,
        "pruned": bool(d.get("pruned", True)),
        "miner_running": miner,
        "stratum_running": stratum,
        "hashrate_mhs": BENCH_MHS,
        "threads": 8,
        "coinbase_tag": "code256/118",
        "split_label": "90% Miner / 10% Treasury (0 extra coins)",
        "payout_short": "<YOUR_BTC_ADDRESS>",
        "updated_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }


def key_bytes():
    key = os.environ.get("L402_MACAROON_KEY", "").encode()
    if not key and os.environ.get("L402_MACAROON_KEY_FILE"):
        with open(os.environ["L402_MACAROON_KEY_FILE"], "rb") as f:
            key = f.read().strip()
    if not key:
        raise RuntimeError("no signing key: set L402_MACAROON_KEY or L402_MACAROON_KEY_FILE")
    return key


def push():
    snap = snapshot()
    body = json.dumps(snap, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    k = key_bytes()
    # The server verifies with the raw L402_MACAROON_KEY; also try nothing else.
    sig = hmac.new(k, body, hashlib.sha256).hexdigest()
    del k
    req = urllib.request.Request(URL, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "X-Miner-Signature": "sha256=" + sig,
        "User-Agent": "code256-miner-telemetry/1",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            code, text = r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        code, text = e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        code, text = 0, str(e)
    try:
        j = json.loads(text)
        msg = j.get("error") or ("stored=" + str(j.get("stored")))
    except Exception:
        msg = text[:200]
    print("%s POST -> HTTP %s (%s) blocks=%d headers=%d peers=%d state=%s" % (
        snap["updated_at"], code, msg, snap["blocks"], snap["headers"], snap["peers"], snap["state"]), flush=True)
    return code


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", type=int, default=0, metavar="SECONDS")
    a = ap.parse_args()
    if a.loop > 0:
        while True:
            try:
                push()
            except Exception as e:
                print("push error: %s" % e, flush=True)
            time.sleep(max(10, a.loop))
    code = push()
    sys.exit(0 if code == 200 else 1)


if __name__ == "__main__":
    main()
