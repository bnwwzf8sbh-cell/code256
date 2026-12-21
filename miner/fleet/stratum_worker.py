#!/usr/bin/env python3
"""stratum_worker.py - Code256 / 118^118 Stratum v1 worker (Python 3 stdlib only).

Connects to a Stratum v1 server (e.g. ../code256_miner.py stratum), subscribes and authorizes as
--worker <name>, builds the coinbase (coinb1 + extranonce1 + extranonce2 + coinb2) and merkle root
for every mining.notify job, grinds nonces with the C++ code256_hasher, submits shares that meet the
share difficulty from mining.set_difficulty, reconnects automatically, and prints periodic stats.

Payouts are NOT chosen here: the Stratum server builds every coinbase, so all rewards of all workers
go to the payout addresses configured on the server (MINER_ADDRESS / TREASURY_ADDRESS).

Example:
  python3 stratum_worker.py --host STRATUM_HOST --port 3333 --worker worker-001 --password x --threads 2
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "code256-fleet/1.0"
DIFF1_TARGET = 0xFFFF << (8 * (0x1D - 3))
MAX_TARGET = (1 << 256) - 1


def sha256d(b: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def swap_words(b: bytes) -> bytes:
    return b"".join(b[i:i + 4][::-1] for i in range(0, len(b), 4))


def find_hasher(explicit: str | None) -> str:
    cands = [explicit] if explicit else []
    cands += [os.environ.get("CODE256_HASHER"), os.path.join(HERE, "code256_hasher"),
              os.path.join(HERE, "..", "code256_hasher")]
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return os.path.abspath(c)
    raise SystemExit("code256_hasher not found (looked in ./ and ../); build it with "
                     "g++ -O3 -std=c++20 -pthread -o code256_hasher code256_hasher.cpp")


def difficulty_to_target(diff: float) -> int:
    if diff <= 0:
        return MAX_TARGET
    return min(MAX_TARGET, int(DIFF1_TARGET / diff))


class Job:
    def __init__(self, params, extranonce1: bytes, e2_size: int, difficulty: float, seq: int):
        (self.job_id, prevhash, coinb1, coinb2, branch, version, nbits, ntime, clean) = params[:9]
        self.prevhash = swap_words(bytes.fromhex(prevhash))
        self.coinb1 = bytes.fromhex(coinb1)
        self.coinb2 = bytes.fromhex(coinb2)
        self.branch = [bytes.fromhex(h) for h in branch]
        self.version = bytes.fromhex(version)[::-1]
        self.nbits = bytes.fromhex(nbits)[::-1]
        self.ntime_hex = ntime
        self.ntime = bytes.fromhex(ntime)[::-1]
        self.clean = bool(clean)
        self.e1 = extranonce1
        self.e2_size = e2_size
        self.difficulty = difficulty
        self.share_target = difficulty_to_target(difficulty)
        self.seq = seq

    def header_prefix(self, e2: bytes) -> bytes:
        coinbase = self.coinb1 + self.e1 + e2 + self.coinb2
        root = sha256d(coinbase)
        for sib in self.branch:
            root = sha256d(root + sib)
        return self.version + self.prevhash + root + self.ntime + self.nbits

    def hash_of(self, e2: bytes, nonce: int):
        hdr = self.header_prefix(e2) + struct.pack("<I", nonce)
        h = sha256d(hdr)
        return int.from_bytes(h, "little"), h[::-1].hex()


class Worker:
    def __init__(self, args):
        self.a = args
        self.hasher = find_hasher(args.hasher)
        self.lock = threading.RLock()
        self.sock = None
        self.send_lock = threading.Lock()
        self.next_id = 1
        self.pending = {}          # request id -> ("subscribe"|"authorize"|"submit", extra)
        self.extranonce1 = b""
        self.e2_size = 4
        self.difficulty = 1.0
        self.job = None
        self.job_seq = 0
        self.subscribed = False
        self.authorized = False
        self.connected = False
        self.stop = threading.Event()
        self.new_work = threading.Event()
        self.current_proc = None
        self.stats = {"accepted": 0, "rejected": 0, "submitted": 0, "blocks_candidates": 0,
                      "hashes": 0, "reconnects": 0, "jobs": 0, "dropped_backpressure": 0}
        self.hasher_time = 0.0
        self.started = time.time()
        self.last_stats = time.time()
        self.last_hashes = 0
        self.recent = []           # (time, hashes) for rolling MH/s
        self.e2_counter = 0
        self.exit_code = 0

    # ------------------------------------------------------------------ logging / stats
    def log(self, msg):
        if self.a.quiet_log:
            return
        print("%s [%s] %s" % (time.strftime("%H:%M:%S"), self.a.worker, msg), file=sys.stderr, flush=True)

    def snapshot(self):
        now = time.time()
        with self.lock:
            recent = [(t, h) for t, h in self.recent if now - t <= 60]
            window = sum(h for _, h in recent)
            span = max(1e-6, now - recent[0][0]) if recent else 1.0
            mhs = window / span / 1e6 if recent else 0.0
            s = dict(self.stats)
        return {
            "worker": self.a.worker, "server": "%s:%d" % (self.a.host, self.a.port),
            "connected": self.connected, "authorized": self.authorized,
            "accepted": s["accepted"], "rejected": s["rejected"], "submitted": s["submitted"], "dropped_backpressure": s["dropped_backpressure"],
            "block_candidates": s["blocks_candidates"], "hashes": s["hashes"],
            "mh_per_sec": round(mhs, 4),
            "avg_mh_per_sec": round(s["hashes"] / max(1e-6, now - self.started) / 1e6, 4), "jobs": s["jobs"], "reconnects": s["reconnects"],
            "difficulty": self.difficulty, "threads": self.a.threads,
            "uptime_sec": round(now - self.started, 1),
        }

    def print_stats(self, final=False):
        snap = self.snapshot()
        if final:
            snap["final"] = True
            snap["authorized"] = getattr(self, "final_authorized", snap["authorized"])
            snap["connected"] = getattr(self, "final_connected", snap["connected"])
        if self.a.stats_format == "json":
            print(json.dumps(snap), flush=True)
        else:
            print("%s [%s] %s acc=%d rej=%d submitted=%d %.3f MH/s diff=%g jobs=%d reconnects=%d up=%ss%s" % (
                time.strftime("%H:%M:%S"), snap["worker"], "FINAL" if final else "stats", snap["accepted"],
                snap["rejected"], snap["submitted"], snap["mh_per_sec"], snap["difficulty"], snap["jobs"],
                snap["reconnects"], snap["uptime_sec"], "" if snap["authorized"] else " (not authorized)"),
                flush=True)

    def stats_loop(self):
        while not self.stop.wait(self.a.stats_interval):
            self.print_stats()

    # ------------------------------------------------------------------ networking
    def send(self, method, params):
        with self.send_lock:
            mid = self.next_id
            self.next_id += 1
            data = (json.dumps({"id": mid, "method": method, "params": params}) + "\n").encode()
            self.sock.sendall(data)
        return mid

    def reply(self, mid, result):
        with self.send_lock:
            self.sock.sendall((json.dumps({"id": mid, "result": result, "error": None}) + "\n").encode())

    def connect_once(self):
        self.sock = socket.create_connection((self.a.host, self.a.port), timeout=15)
        self.sock.settimeout(1.0)
        with self.lock:
            self.connected = True
            self.subscribed = self.authorized = False
            self.job = None
            self.pending.clear()
        self.log("connected to %s:%d" % (self.a.host, self.a.port))
        mid = self.send("mining.subscribe", [VERSION])
        self.pending[mid] = ("subscribe", None)
        buf = b""
        last_rx = time.time()
        while not self.stop.is_set():
            try:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise ConnectionError("server closed connection")
                last_rx = time.time()
                buf += chunk
            except socket.timeout:
                if time.time() - last_rx > self.a.idle_timeout:
                    raise ConnectionError("no data from server for %ds" % self.a.idle_timeout)
                continue
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if line.strip():
                    self.handle_line(line)

    def handle_line(self, line: bytes):
        try:
            msg = json.loads(line)
        except ValueError:
            return
        method = msg.get("method")
        if method == "mining.set_difficulty":
            d = float(msg["params"][0])
            with self.lock:
                self.difficulty = d
                if self.job is not None:
                    self.job.difficulty = d
                    self.job.share_target = difficulty_to_target(d)
                    self.job_seq += 1
                    self.job.seq = self.job_seq
            self.new_work.set()
            self.log("set_difficulty %g" % d)
        elif method == "mining.notify":
            with self.lock:
                self.job_seq += 1
                self.job = Job(msg["params"], self.extranonce1, self.e2_size, self.difficulty, self.job_seq)
                self.stats["jobs"] += 1
            self.new_work.set()
            self.log("new job %s clean=%s" % (msg["params"][0], bool(msg["params"][8]) if len(msg["params"]) > 8 else None))
        elif method == "mining.set_extranonce":
            p = msg.get("params") or []
            with self.lock:
                if p:
                    self.extranonce1 = bytes.fromhex(p[0])
                if len(p) > 1:
                    self.e2_size = int(p[1])
                self.job = None
        elif method == "client.reconnect":
            raise ConnectionError("server requested reconnect")
        elif method == "mining.ping":
            self.reply(msg.get("id"), "pong")
        elif method is None and "id" in msg:
            self.handle_response(msg)

    def handle_response(self, msg):
        kind = self.pending.pop(msg.get("id"), None)
        if kind is None:
            return
        what, extra = kind
        if what == "subscribe":
            res = msg.get("result")
            if not isinstance(res, list) or len(res) < 3:
                raise ConnectionError("bad subscribe response: %s" % msg)
            with self.lock:
                self.extranonce1 = bytes.fromhex(res[1])
                self.e2_size = int(res[2])
                self.subscribed = True
            self.log("subscribed extranonce1=%s extranonce2_size=%d" % (res[1], self.e2_size))
            mid = self.send("mining.authorize", [self.a.worker, self.a.password])
            self.pending[mid] = ("authorize", None)
        elif what == "authorize":
            ok = msg.get("result") is True
            with self.lock:
                self.authorized = ok
            if ok:
                self.log("authorized as %s" % self.a.worker)
                self.new_work.set()
            else:
                self.log("authorization refused: %s" % msg.get("error"))
        elif what == "submit":
            if msg.get("result") is True and not msg.get("error"):
                with self.lock:
                    self.stats["accepted"] += 1
                    n = self.stats["accepted"]
                self.log("share accepted (%s) total=%d" % (extra, n))
                if self.a.max_shares and n >= self.a.max_shares:
                    self.stop.set()
            else:
                with self.lock:
                    self.stats["rejected"] += 1
                self.log("share rejected: %s" % (msg.get("error"),))

    def network_loop(self):
        backoff = 1.0
        while not self.stop.is_set():
            try:
                self.connect_once()
            except (OSError, ConnectionError, ValueError, KeyError, struct.error) as e:
                if not self.stop.is_set():
                    self.log("disconnected: %s" % e)
            finally:
                with self.lock:
                    was = self.connected
                    self.connected = False
                    self.authorized = False
                    self.job = None
                self.new_work.set()
                try:
                    if self.sock:
                        self.sock.close()
                except OSError:
                    pass
            if self.stop.is_set():
                break
            if not self.a.reconnect:
                self.stop.set()
                break
            with self.lock:
                self.stats["reconnects"] += 1
            self.log("reconnecting in %.0fs" % backoff)
            self.stop.wait(backoff)
            backoff = min(backoff * 2, 30.0) if was else backoff

    # ------------------------------------------------------------------ mining
    def run_hasher(self, prefix: bytes, target: int, start: int, count: int):
        cmd = [self.hasher, "--header", (prefix + b"\x00\x00\x00\x00").hex(), "--target", "%064x" % target,
               "--start-nonce", str(start), "--max-nonces", str(count), "--threads", str(self.a.threads)]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.current_proc = p
        while True:
            try:
                out, err = p.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if self.stop.is_set() or self.new_work.is_set():
                    p.terminate()
                    try:
                        p.communicate(timeout=2)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.communicate()
                    self.current_proc = None
                    return None
        self.current_proc = None
        if not out.strip():
            raise RuntimeError("hasher failed: " + err.strip())
        return json.loads(out)

    def mining_loop(self):
        nonce = 0
        cur_key = None
        e2 = b"\x00" * 4
        while not self.stop.is_set():
            with self.lock:
                job = self.job if (self.connected and self.authorized) else None
            if job is None:
                self.new_work.wait(0.5)
                self.new_work.clear()
                continue
            key = (job.seq, e2)
            if key[0] != (cur_key[0] if cur_key else None):
                # new job / new difficulty: fresh extranonce2 so work never repeats across jobs
                self.e2_counter = (self.e2_counter + 1) & ((1 << (8 * job.e2_size)) - 1)
                e2 = self.e2_counter.to_bytes(job.e2_size, "little")
                nonce = 0
            self.new_work.clear()
            cur_key = (job.seq, e2)
            prefix = job.header_prefix(e2)
            target = job.share_target
            count = min(self.a.chunk, (1 << 32) - nonce)
            try:
                res = self.run_hasher(prefix, target, nonce, count)
            except RuntimeError as e:
                self.log(str(e))
                self.stop.wait(1)
                continue
            if res is None:
                continue  # interrupted by new work or shutdown
            with self.lock:
                self.stats["hashes"] += int(res.get("hashes", 0))
                self.recent.append((time.time(), int(res.get("hashes", 0))))
                if len(self.recent) > 5000:
                    del self.recent[:2500]
            if res.get("found"):
                n = int(res["nonce"])
                h_int, h_hex = job.hash_of(e2, n)
                if h_int <= target:
                    self.submit_share(job, e2, n, h_hex)
                    nonce = n + 1
                else:
                    nonce = n + 1
                if nonce >= 1 << 32:
                    nonce = 0
                    self.next_e2(job)
                    e2 = self.e2_counter.to_bytes(job.e2_size, "little")
                    cur_key = (job.seq, e2)
            else:
                nonce += count
                if nonce >= 1 << 32:
                    nonce = 0
                    self.next_e2(job)
                    e2 = self.e2_counter.to_bytes(job.e2_size, "little")
                    cur_key = (job.seq, e2)

    def inflight(self):
        return sum(1 for k in list(self.pending.values()) if k[0] == "submit")

    def next_e2(self, job):
        self.e2_counter = (self.e2_counter + 1) & ((1 << (8 * job.e2_size)) - 1)

    def submit_share(self, job, e2, nonce, h_hex):
        with self.lock:
            if not self.connected or self.job is None:
                return
        # Back-pressure: on very easy targets (e.g. regtest) shares arrive faster than the server
        # answers; wait (bounded) for replies instead of flooding the connection.
        waited = 0.0
        while self.inflight() >= self.a.max_inflight and waited < 5 and not self.stop.is_set():
            time.sleep(0.01)
            waited += 0.01
        if self.inflight() >= self.a.max_inflight:
            with self.lock:
                self.stats["dropped_backpressure"] += 1
            return
        try:
            with self.send_lock:
                mid = self.next_id
                self.next_id += 1
                self.pending[mid] = ("submit", h_hex[:16])
                data = (json.dumps({"id": mid, "method": "mining.submit", "params": [
                    self.a.worker, job.job_id, e2.hex(), job.ntime_hex, "%08x" % nonce]}) + "\n").encode()
                self.sock.sendall(data)
            with self.lock:
                self.stats["submitted"] += 1
            self.log("submitted share job=%s nonce=%08x hash=%s" % (job.job_id, nonce, h_hex))
        except OSError as e:
            self.log("submit failed: %s" % e)

    # ------------------------------------------------------------------ run
    def run(self):
        def on_signal(signum, frame):
            if not self.stop.is_set():
                self.final_authorized = self.authorized
                self.final_connected = self.connected
            self.stop.set()
            self.new_work.set()
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
        if self.a.duration:
            threading.Timer(self.a.duration, lambda: (self.stop.set(), self.new_work.set())).start()
        t_net = threading.Thread(target=self.network_loop, daemon=True)
        t_stats = threading.Thread(target=self.stats_loop, daemon=True)
        t_net.start()
        if self.a.stats_interval > 0:
            t_stats.start()
        try:
            self.mining_loop()
        finally:
            # let late submit replies arrive (bounded) while the socket is still open
            end = time.time() + 5
            while time.time() < end and any(k[0] == "submit" for k in list(self.pending.values())):
                time.sleep(0.1)
            if not self.stop.is_set():
                self.final_authorized = self.authorized
                self.final_connected = self.connected
            self.stop.set()
            self.new_work.set()
            p = self.current_proc
            if p and p.poll() is None:
                p.terminate()
            try:
                if self.sock:
                    self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            t_net.join(timeout=3)
            self.print_stats(final=True)
        return self.exit_code


def parse_args(argv=None):
    env = os.environ
    ap = argparse.ArgumentParser(description="Code256 Stratum v1 worker (stdlib only)")
    ap.add_argument("--host", default=env.get("STRATUM_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(env.get("STRATUM_PORT", "3333")))
    ap.add_argument("--worker", default=env.get("WORKER_NAME", "worker-001"))
    ap.add_argument("--password", default=env.get("STRATUM_PASSWORD", "x"))
    ap.add_argument("--threads", type=int, default=int(env.get("THREADS", "2")))
    ap.add_argument("--hasher", default=None, help="path to code256_hasher (default ./ or ../)")
    ap.add_argument("--stats-interval", type=float, default=float(env.get("STATS_INTERVAL", "30")))
    ap.add_argument("--stats-format", choices=["text", "json"], default=env.get("STATS_FORMAT", "text"))
    ap.add_argument("--chunk", type=int, default=int(env.get("NONCE_CHUNK", "4000000")),
                    help="nonces per hasher invocation (smaller = faster reaction to new jobs)")
    ap.add_argument("--duration", type=float, default=0, help="stop after N seconds (0 = run forever)")
    ap.add_argument("--max-shares", type=int, default=0, help="stop after N accepted shares (0 = unlimited)")
    ap.add_argument("--max-inflight", type=int, default=int(env.get("MAX_INFLIGHT", "16")),
                    help="max share submissions awaiting a server reply before pausing submits")
    ap.add_argument("--idle-timeout", type=float, default=600)
    ap.add_argument("--no-reconnect", dest="reconnect", action="store_false")
    ap.add_argument("--quiet-log", action="store_true", help="suppress stderr event log")
    a = ap.parse_args(argv)
    if a.host.startswith("stratum+tcp://"):
        a.host = a.host[len("stratum+tcp://"):]
    if ":" in a.host and a.host.count(":") == 1:
        h, p = a.host.split(":")
        a.host, a.port = h, int(p)
    a.threads = max(1, a.threads)
    return a


def main(argv=None):
    return Worker(parse_args(argv)).run()


if __name__ == "__main__":
    sys.exit(main())
