#!/usr/bin/env python3
"""test_fleet.py - end-to-end test of the Code256 Stratum v1 worker fleet on an isolated regtest node.

Starts a temporary regtest bitcoind in /tmp/code256-fleet-regtest (ephemeral ports), starts
../code256_miner.py stratum on a free local port with a 90/10 miner/treasury coinbase split,
connects 4 concurrent stratum_worker.py workers (worker-001 .. worker-004), checks that all 4
authorize and get accepted shares, waits for >= 2 blocks accepted by bitcoind, verifies the exact
90/10 split and payout scripts of every fleet-mined block, then stops everything and removes
/tmp/code256-fleet-regtest. Never touches other running nodes, wallets or services.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MINER_DIR = os.path.dirname(HERE)
sys.path.insert(0, MINER_DIR)
import code256_miner as m  # noqa: E402

# bitcoind / bitcoin-cli: $BITCOIND / $BITCOINCLI, else PATH, else a local release dir ($BITCOIN_RELEASE).
RELEASE = os.environ.get("BITCOIN_RELEASE", "")
BITCOIND = os.environ.get("BITCOIND") or shutil.which("bitcoind") or os.path.join(RELEASE, "bitcoind")
BITCOINCLI = os.environ.get("BITCOINCLI") or shutil.which("bitcoin-cli") or os.path.join(RELEASE, "bitcoin-cli")
DATADIR = "/tmp/code256-fleet-regtest"
WORKERS = ["worker-001", "worker-002", "worker-003", "worker-004"]
TREASURY_BPS = 1000
LOGDIR = os.path.join(HERE, "logs", "test")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def sats(v):
    return int(round(float(v) * 100000000))


class Node:
    def __init__(self):
        self.rpcport = free_port()
        self.p2pport = free_port()

    def cli(self, *args, wallet=None):
        cmd = [BITCOINCLI, "-regtest", "-datadir=" + DATADIR, "-rpcport=%d" % self.rpcport]
        if wallet:
            cmd.append("-rpcwallet=" + wallet)
        p = subprocess.run(cmd + list(args), capture_output=True, text=True)
        if p.returncode:
            raise RuntimeError(p.stderr.strip())
        return p.stdout.strip()

    def start(self):
        shutil.rmtree(DATADIR, ignore_errors=True)
        os.makedirs(DATADIR)
        subprocess.run([BITCOIND, "-regtest", "-datadir=" + DATADIR, "-port=%d" % self.p2pport,
                        "-rpcport=%d" % self.rpcport, "-listen=0", "-daemon", "-fallbackfee=0.0001"],
                       check=True, capture_output=True)
        for _ in range(120):
            try:
                self.cli("getblockcount")
                return
            except RuntimeError:
                time.sleep(0.5)
        raise RuntimeError("regtest bitcoind did not start")

    def stop(self):
        try:
            self.cli("stop")
        except Exception:
            pass
        for _ in range(60):
            if subprocess.run(["pgrep", "-f", "datadir=" + DATADIR], capture_output=True).returncode:
                break
            time.sleep(0.5)

    @property
    def cookie(self):
        return os.path.join(DATADIR, "regtest", ".cookie")


def wait_port(port, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return True
        except OSError:
            time.sleep(0.3)
    return False


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except FileNotFoundError:
        return ""


def main():
    os.makedirs(LOGDIR, exist_ok=True)
    report = {"workers": {}, "blocks": [], "checks": {}}
    node = Node()
    srv = None
    procs = []
    files = []
    ok = False
    try:
        node.start()
        node.cli("createwallet", "fleet")
        miner_addr = node.cli("getnewaddress", "", "bech32", wallet="fleet")
        treasury_addr = node.cli("getnewaddress", "", "bech32m", wallet="fleet")
        port = free_port()
        srv_log_path = os.path.join(LOGDIR, "stratum-server.log")
        srv_log = open(srv_log_path, "w")
        files.append(srv_log)
        srv = subprocess.Popen([sys.executable, os.path.join(MINER_DIR, "code256_miner.py"), "stratum",
                                "--rpc-url", "http://127.0.0.1:%d" % node.rpcport, "--rpc-cookie", node.cookie,
                                "--miner-address", miner_addr, "--treasury-address", treasury_addr,
                                "--treasury-bps", str(TREASURY_BPS), "--host", "127.0.0.1", "--port", str(port)],
                               stdout=srv_log, stderr=subprocess.STDOUT)
        if not wait_port(port):
            raise RuntimeError("stratum server did not listen: " + read(srv_log_path))
        start_height = int(node.cli("getblockcount"))

        cores = os.cpu_count() or 4
        threads = max(1, cores // len(WORKERS))
        for w in WORKERS:
            out = open(os.path.join(LOGDIR, w + ".out"), "w")
            err = open(os.path.join(LOGDIR, w + ".err"), "w")
            files += [out, err]
            p = subprocess.Popen([sys.executable, os.path.join(HERE, "stratum_worker.py"),
                                  "--host", "127.0.0.1", "--port", str(port), "--worker", w, "--password", "x",
                                  "--threads", str(threads), "--stats-interval", "5", "--stats-format", "json"],
                                 stdout=out, stderr=err)
            procs.append((w, p))

        deadline = time.time() + 300
        blocks = 0
        while time.time() < deadline:
            blocks = int(node.cli("getblockcount")) - start_height
            slog = read(srv_log_path)
            authed = all(("authorized" in read(os.path.join(LOGDIR, w + ".err"))) for w in WORKERS)
            if blocks >= 2 and authed:
                break
            time.sleep(1)
        # give the workers a moment to receive their last submit replies
        time.sleep(2)

        for w, p in procs:
            p.send_signal(15)
        finals = {}
        for w, p in procs:
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
            err = read(os.path.join(LOGDIR, w + ".err"))
            stats_lines = [json.loads(l) for l in read(os.path.join(LOGDIR, w + ".out")).splitlines() if l.startswith("{")]
            final = stats_lines[-1] if stats_lines else {}
            finals[w] = final
            report["workers"][w] = {
                "authorized_client": "authorized as %s" % w in err,
                "submitted_client": final.get("submitted"),
                "accepted_client": final.get("accepted"),
                "rejected_client": final.get("rejected"),
                "mh_per_sec": final.get("mh_per_sec"),
                "hashes": final.get("hashes"),
                "exit_code": p.returncode,
            }
        procs = []

        slog = read(srv_log_path)
        report["server_authorized_count"] = slog.count(" authorized")
        report["server_subscribed_count"] = slog.count(" subscribed")

        end_height = int(node.cli("getblockcount"))
        miner_spk = m.address_to_script(miner_addr, "bcrt")
        treasury_spk = m.address_to_script(treasury_addr, "bcrt")
        for h in range(start_height + 1, end_height + 1):
            bh = node.cli("getblockhash", str(h))
            blk = json.loads(node.cli("getblock", bh, "2"))
            cb = blk["tx"][0]
            outs = cb["vout"]
            mo = [o for o in outs if bytes.fromhex(o["scriptPubKey"]["hex"]) == miner_spk]
            to = [o for o in outs if bytes.fromhex(o["scriptPubKey"]["hex"]) == treasury_spk]
            commit = [o for o in outs if o["scriptPubKey"]["hex"].startswith("6a24aa21a9ed")]
            total = sum(sats(o["value"]) for o in outs)
            fees = sum(sats(t.get("fee", 0)) for t in blk["tx"][1:])
            subsidy = 50 * 100000000 >> ((h - 1) // 150)
            ms = sats(mo[0]["value"]) if mo else None
            ts = sats(to[0]["value"]) if to else None
            good = (len(mo) == 1 and len(to) == 1 and len(commit) == 1 and total == subsidy + fees
                    and ts == total * TREASURY_BPS // 10000 and ms + ts == total
                    and b"code256/118".hex() in cb["vin"][0]["coinbase"]
                    and bh in slog and "BLOCK ACCEPTED" in slog)
            report["blocks"].append({"height": h, "hash": bh, "confirmations": blk["confirmations"],
                                     "miner_sats": ms, "treasury_sats": ts, "coinbase_total_out": total,
                                     "subsidy_plus_fees": subsidy + fees,
                                     "miner_pct": round(100 * ms / total, 2) if ms else None,
                                     "split_ok": good, "in_best_chain": blk["confirmations"] > 0})

        checks = report["checks"]
        checks["all_4_workers_authorized_client"] = all(v["authorized_client"] for v in report["workers"].values())
        checks["server_authorized_at_least_4"] = report["server_authorized_count"] >= 4
        checks["every_worker_submitted"] = all(v["submitted_client"] >= 1 for v in report["workers"].values())
        checks["every_worker_accepted_share"] = all((v["accepted_client"] or 0) >= 1 for v in report["workers"].values())
        checks["no_client_rejections"] = all((v["rejected_client"] or 0) == 0 for v in report["workers"].values())
        checks["at_least_2_blocks"] = len(report["blocks"]) >= 2
        checks["all_blocks_90_10_split_ok"] = all(b["split_ok"] and b["in_best_chain"] for b in report["blocks"])
        srv.send_signal(2)
        try:
            srv.wait(timeout=10)
        except subprocess.TimeoutExpired:
            srv.kill()
        slog = read(srv_log_path)
        stats_line = [l for l in slog.splitlines() if "stratum: stats" in l]
        if stats_line:
            report["server_stats"] = json.loads(stats_line[-1].split("stratum: stats ", 1)[1])
            checks["server_no_rejected_shares"] = report["server_stats"].get("rejected") == 0
        srv = None
        ok = all(checks.values())
    except Exception as e:  # noqa: BLE001
        report["error"] = repr(e)
        ok = False
    finally:
        for w, p in procs:
            if p.poll() is None:
                p.kill()
        if srv and srv.poll() is None:
            srv.kill()
        node.stop()
        for f in files:
            try:
                f.close()
            except Exception:
                pass
        shutil.rmtree(DATADIR, ignore_errors=True)
        left = subprocess.run(["pgrep", "-f", "datadir=" + DATADIR], capture_output=True, text=True).stdout.strip()
        report["teardown"] = {"datadir_removed": not os.path.exists(DATADIR), "regtest_processes_left": left or None,
                              "worker_processes_left": subprocess.run(["pgrep", "-f", "stratum_worker.py --host 127.0.0.1 --port"],
                                                                       capture_output=True, text=True).stdout.strip() or None}
        ok = ok and report["teardown"]["datadir_removed"] and not left
    report["passed"] = ok
    print(json.dumps(report, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
