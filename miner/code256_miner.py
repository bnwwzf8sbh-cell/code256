#!/usr/bin/env python3
"""code256_miner.py - Code256 / 118^118 custom Bitcoin miner + Stratum v1 server (Python 3 stdlib only).

Talks to a Bitcoin Core node over JSON-RPC (getblocktemplate / submitblock / getblockchaininfo),
builds a consensus-valid block whose coinbase pays an OPT-IN treasury split carved OUT of the
normal reward (miner_sats + treasury_sats == coinbasevalue == subsidy + fees: no extra coins are
ever created), grinds the nonce with ./code256_hasher, and submits the block.

Modes:
  mine     - solo CPU mining through getblocktemplate + submitblock
  stratum  - Stratum v1 TCP server for external ASICs / rented hashrate

RPC credentials come from --rpc-cookie <datadir>/regtest/.cookie (preferred) or the environment
variables CODE256_RPC_USER / CODE256_RPC_PASSWORD. They are never printed.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
HASHER = os.path.join(HERE, "code256_hasher")
COINBASE_TAG = b"code256/118"


# --------------------------------------------------------------------------- hashes / encoding
def sha256d(b: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def varint(n: int) -> bytes:
    if n < 0xFD:
        return bytes([n])
    if n <= 0xFFFF:
        return b"\xfd" + struct.pack("<H", n)
    if n <= 0xFFFFFFFF:
        return b"\xfe" + struct.pack("<I", n)
    return b"\xff" + struct.pack("<Q", n)


def read_varint(b: bytes, off: int):
    n = b[off]
    if n < 0xFD:
        return n, off + 1
    if n == 0xFD:
        return struct.unpack_from("<H", b, off + 1)[0], off + 3
    if n == 0xFE:
        return struct.unpack_from("<I", b, off + 1)[0], off + 5
    return struct.unpack_from("<Q", b, off + 1)[0], off + 9


def push_data(data: bytes) -> bytes:
    n = len(data)
    if n < 0x4C:
        return bytes([n]) + data
    if n <= 0xFF:
        return b"\x4c" + bytes([n]) + data
    if n <= 0xFFFF:
        return b"\x4d" + struct.pack("<H", n) + data
    return b"\x4e" + struct.pack("<I", n) + data


def bip34_height(height: int) -> bytes:
    """Serialized CScript() << height, exactly as Bitcoin Core's block template does."""
    if height < 0:
        raise ValueError("negative height")
    if height == 0:
        return b"\x00"
    if 1 <= height <= 16:
        return bytes([0x50 + height])
    n = height
    out = bytearray()
    while n:
        out.append(n & 0xFF)
        n >>= 8
    if out[-1] & 0x80:
        out.append(0)
    return push_data(bytes(out))


def merkle_root(hashes: list) -> bytes:
    if not hashes:
        return b"\x00" * 32
    level = list(hashes)
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        level = [sha256d(level[i] + level[i + 1]) for i in range(0, len(level), 2)]
    return level[0]


def merkle_branch(hashes: list, index: int = 0) -> list:
    """Sibling hashes on the path from leaf 'index' to the root."""
    branch = []
    level = list(hashes)
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        branch.append(level[index ^ 1])
        index //= 2
        level = [sha256d(level[i] + level[i + 1]) for i in range(0, len(level), 2)]
    return branch


# --------------------------------------------------------------------------- transactions
def parse_tx(raw: bytes, off: int = 0):
    """Return dict with txid, wtxid, has_witness, end offset."""
    start = off
    version = raw[off:off + 4]
    off += 4
    has_witness = raw[off] == 0x00 and raw[off + 1] == 0x01
    if has_witness:
        off += 2
    vin_start = off
    nin, off = read_varint(raw, off)
    for _ in range(nin):
        off += 36
        sl, off = read_varint(raw, off)
        off += sl + 4
    nout, off = read_varint(raw, off)
    for _ in range(nout):
        off += 8
        sl, off = read_varint(raw, off)
        off += sl
    body_end = off
    if has_witness:
        for _ in range(nin):
            cnt, off = read_varint(raw, off)
            for _ in range(cnt):
                il, off = read_varint(raw, off)
                off += il
    locktime = raw[off:off + 4]
    off += 4
    stripped = version + raw[vin_start:body_end] + locktime
    return {"txid": sha256d(stripped), "wtxid": sha256d(raw[start:off]), "has_witness": has_witness,
            "stripped": stripped, "end": off}


def tx_output(value: int, script: bytes) -> bytes:
    return struct.pack("<q", value) + varint(len(script)) + script


def build_coinbase(height: int, outputs: list, extranonce: bytes = b"", witness: bool = True,
                   tag: bytes = COINBASE_TAG) -> bytes:
    """Coinbase tx. Witness serialization (marker/flag + 32-byte zero reserved value) if witness."""
    scriptsig = bip34_height(height) + push_data(tag) + extranonce
    if not 2 <= len(scriptsig) <= 100:
        raise ValueError("coinbase scriptSig length out of range")
    vin = b"\x00" * 32 + b"\xff\xff\xff\xff" + varint(len(scriptsig)) + scriptsig + b"\xff\xff\xff\xff"
    body = varint(1) + vin + varint(len(outputs)) + b"".join(tx_output(v, s) for v, s in outputs)
    ver = struct.pack("<i", 1)
    lock = b"\x00\x00\x00\x00"
    if witness:
        return ver + b"\x00\x01" + body + b"\x01\x20" + b"\x00" * 32 + lock
    return ver + body + lock


def coinbase_ids(cb: bytes):
    p = parse_tx(cb)
    return p["txid"], p["wtxid"]


def witness_commitment_script(tx_wtxids: list, reserved: bytes = b"\x00" * 32) -> bytes:
    """OP_RETURN 0x24 aa21a9ed <sha256d(witness_root || reserved)>. tx_wtxids excludes the
    coinbase; the coinbase wtxid is defined as 32 zero bytes."""
    root = merkle_root([b"\x00" * 32] + list(tx_wtxids))
    return b"\x6a\x24\xaa\x21\xa9\xed" + sha256d(root + reserved)


# --------------------------------------------------------------------------- bech32 / bech32m
CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
BECH32_CONST = 1
BECH32M_CONST = 0x2BC830A3


def _polymod(values):
    gen = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
    chk = 1
    for v in values:
        b = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ v
        for i in range(5):
            chk ^= gen[i] if ((b >> i) & 1) else 0
    return chk


def _hrp_expand(hrp):
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _convertbits(data, frombits, tobits, pad=True):
    acc = bits = 0
    ret = []
    maxv = (1 << tobits) - 1
    for value in data:
        if value < 0 or (value >> frombits):
            return None
        acc = (acc << frombits) | value
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if pad:
        if bits:
            ret.append((acc << (tobits - bits)) & maxv)
    elif bits >= frombits or ((acc << (tobits - bits)) & maxv):
        return None
    return ret


class AddressError(ValueError):
    pass


def decode_segwit_address(addr: str):
    """Decode a SegWit bech32/bech32m address. Returns (hrp, witness_version, program)."""
    if not addr or any(ord(c) < 33 or ord(c) > 126 for c in addr):
        raise AddressError("invalid characters")
    if addr.lower() != addr and addr.upper() != addr:
        raise AddressError("mixed case")
    addr = addr.lower()
    pos = addr.rfind("1")
    if pos < 1 or pos + 7 > len(addr) or len(addr) > 90:
        raise AddressError("invalid separator position")
    hrp, data_part = addr[:pos], addr[pos + 1:]
    if hrp not in ("bc", "tb", "bcrt"):
        raise AddressError("unknown human-readable part")
    try:
        data = [CHARSET.index(c) for c in data_part]
    except ValueError:
        raise AddressError("invalid data character")
    chk = _polymod(_hrp_expand(hrp) + data)
    witver = data[0]
    if witver > 16:
        raise AddressError("invalid witness version")
    if chk == BECH32_CONST:
        if witver != 0:
            raise AddressError("witness v0 must use bech32")
    elif chk == BECH32M_CONST:
        if witver == 0:
            raise AddressError("witness v0 must not use bech32m")
    else:
        raise AddressError("invalid checksum")
    prog = _convertbits(data[1:-6], 5, 8, False)
    if prog is None or not 2 <= len(prog) <= 40:
        raise AddressError("invalid witness program length")
    if witver == 0 and len(prog) not in (20, 32):
        raise AddressError("invalid v0 program length")
    if witver == 1 and len(prog) != 32:
        raise AddressError("invalid taproot program length")
    return hrp, witver, bytes(prog)


def encode_segwit_address(hrp: str, witver: int, prog: bytes) -> str:
    data = [witver] + _convertbits(list(prog), 8, 5, True)
    const = BECH32_CONST if witver == 0 else BECH32M_CONST
    pm = _polymod(_hrp_expand(hrp) + data + [0] * 6) ^ const
    checksum = [(pm >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(CHARSET[d] for d in data + checksum)


def address_to_script(addr: str, expect_hrp: str | None = None) -> bytes:
    hrp, ver, prog = decode_segwit_address(addr)
    if expect_hrp and hrp != expect_hrp:
        raise AddressError("address prefix %r does not match network (%r)" % (hrp, expect_hrp))
    op = 0x00 if ver == 0 else 0x50 + ver
    return bytes([op, len(prog)]) + prog


HRP_FOR_CHAIN = {"main": "bc", "test": "tb", "testnet4": "tb", "signet": "tb", "regtest": "bcrt"}


# --------------------------------------------------------------------------- reward split
MAX_TREASURY_BPS = 5000


def split_reward(coinbasevalue: int, treasury_bps: int) -> tuple:
    """treasury = floor(coinbasevalue * bps / 10000); miner = rest. Conserves every sat."""
    if isinstance(treasury_bps, bool) or not isinstance(treasury_bps, int) or \
            treasury_bps < 0 or treasury_bps > MAX_TREASURY_BPS:
        raise ValueError("treasury bps must be an integer in 0..%d" % MAX_TREASURY_BPS)
    if coinbasevalue < 0:
        raise ValueError("negative coinbasevalue")
    treasury = (coinbasevalue * treasury_bps) // 10000
    miner = coinbasevalue - treasury
    assert miner + treasury == coinbasevalue and miner >= 0 and treasury >= 0
    return miner, treasury


def payout_outputs(coinbasevalue: int, miner_script: bytes, treasury_script, treasury_bps: int) -> list:
    miner, treasury = split_reward(coinbasevalue, treasury_bps)
    outs = [(miner, miner_script)]
    if treasury_bps > 0:
        if treasury_script is None:
            raise ValueError("treasury address required when treasury bps > 0")
        if treasury > 0:
            outs.append((treasury, treasury_script))
    assert sum(v for v, _ in outs) == coinbasevalue
    return outs


# --------------------------------------------------------------------------- RPC
class RPCError(Exception):
    pass


class RPC:
    def __init__(self, url: str, cookie: str | None = None, timeout: float = 60.0):
        self.url = url
        self.cookie = cookie
        self.timeout = timeout
        self._id = 0

    def _auth(self) -> str:
        if self.cookie:
            with open(self.cookie, "r", encoding="utf-8") as f:
                cred = f.read().strip()
        else:
            cred = os.environ.get("CODE256_RPC_USER", "") + ":" + os.environ.get("CODE256_RPC_PASSWORD", "")
        return "Basic " + base64.b64encode(cred.encode()).decode()

    def call(self, method: str, *params):
        self._id += 1
        body = json.dumps({"jsonrpc": "1.0", "id": self._id, "method": method, "params": list(params)}).encode()
        req = urllib.request.Request(self.url, data=body, headers={
            "Content-Type": "application/json", "Authorization": self._auth()})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                resp = json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                resp = json.loads(e.read())
            except Exception:
                raise RPCError("HTTP %d from RPC" % e.code) from None
        except urllib.error.URLError as e:
            raise RPCError("cannot reach RPC: %s" % (e.reason,)) from None
        if resp.get("error"):
            raise RPCError("%s: %s" % (method, resp["error"]))
        return resp["result"]

    def getblocktemplate(self):
        return self.call("getblocktemplate", {"rules": ["segwit"]})


# --------------------------------------------------------------------------- block building
class Job:
    """A block candidate built from one getblocktemplate."""

    def __init__(self, tpl: dict, miner_script: bytes, treasury_script, bps: int,
                 extranonce1_size: int = 4, extranonce2_size: int = 4):
        self.tpl = tpl
        self.height = tpl["height"]
        self.version = tpl["version"]
        self.prev_display = tpl["previousblockhash"]
        self.bits_hex = tpl["bits"]
        self.curtime = tpl["curtime"]
        self.coinbasevalue = tpl["coinbasevalue"]
        self.target = int(tpl["target"], 16)
        ttxs = tpl.get("transactions", [])
        self.txs = [bytes.fromhex(t["data"]) for t in ttxs]
        parsed = [parse_tx(t) for t in self.txs]
        self.txids = [bytes.fromhex(t["txid"])[::-1] if "txid" in t else p["txid"] for t, p in zip(ttxs, parsed)]
        self.wtxids = [bytes.fromhex(t["hash"])[::-1] if "hash" in t else p["wtxid"] for t, p in zip(ttxs, parsed)]
        self.outputs = payout_outputs(self.coinbasevalue, miner_script, treasury_script, bps)
        commit_hex = tpl.get("default_witness_commitment")
        self.commitment = bytes.fromhex(commit_hex) if commit_hex else witness_commitment_script(self.wtxids)
        self.miner_sats, self.treasury_sats = split_reward(self.coinbasevalue, bps)
        self.e1_size = extranonce1_size
        self.e2_size = extranonce2_size

    def coinbase_outputs(self) -> list:
        return self.outputs + [(0, self.commitment)]

    def coinbase(self, extranonce: bytes) -> bytes:
        return build_coinbase(self.height, self.coinbase_outputs(), extranonce, witness=True)

    def merkle(self, cb_txid: bytes) -> bytes:
        return merkle_root([cb_txid] + self.txids)

    def header(self, merkle: bytes, nonce: int, ntime=None, version=None) -> bytes:
        return (struct.pack("<i", self.version if version is None else version)
                + bytes.fromhex(self.prev_display)[::-1] + merkle
                + struct.pack("<I", self.curtime if ntime is None else ntime)
                + bytes.fromhex(self.bits_hex)[::-1] + struct.pack("<I", nonce))

    def block(self, cb: bytes, nonce: int, ntime=None) -> bytes:
        cb_txid, _ = coinbase_ids(cb)
        hdr = self.header(self.merkle(cb_txid), nonce, ntime)
        return hdr + varint(1 + len(self.txs)) + cb + b"".join(self.txs)

    # ---- Stratum v1 pieces: coinb1 + extranonce1 + extranonce2 + coinb2 (non-witness coinbase)
    def stratum_coinb(self):
        tag_part = bip34_height(self.height) + push_data(COINBASE_TAG)
        total_script = len(tag_part) + self.e1_size + self.e2_size
        outs = self.coinbase_outputs()
        coinb1 = (struct.pack("<i", 1) + varint(1) + b"\x00" * 32 + b"\xff\xff\xff\xff"
                  + varint(total_script) + tag_part)
        coinb2 = (b"\xff\xff\xff\xff" + varint(len(outs)) + b"".join(tx_output(v, s) for v, s in outs)
                  + b"\x00\x00\x00\x00")
        return coinb1, coinb2

    def stratum_prevhash(self) -> str:
        internal = bytes.fromhex(self.prev_display)[::-1]
        return b"".join(internal[i:i + 4][::-1] for i in range(0, 32, 4)).hex()


def swap_words(b: bytes) -> bytes:
    return b"".join(b[i:i + 4][::-1] for i in range(0, len(b), 4))


def header_hash_int(header: bytes) -> int:
    return int.from_bytes(sha256d(header), "little")


def grind(header_zero_nonce: bytes, target: int, threads: int, start_nonce: int = 0,
          max_nonces: int = 1 << 32, hasher: str = HASHER):
    cmd = [hasher, "--header", header_zero_nonce.hex(), "--target", "%064x" % target,
           "--start-nonce", str(start_nonce), "--max-nonces", str(max_nonces), "--threads", str(threads)]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if not p.stdout.strip():
        raise RuntimeError("hasher failed: " + p.stderr.strip())
    return json.loads(p.stdout)


def target_from_bits(bits: int) -> int:
    exp = bits >> 24
    mant = bits & 0x007FFFFF
    if bits & 0x00800000:
        return 0
    return mant >> (8 * (3 - exp)) if exp <= 3 else mant << (8 * (exp - 3))


DIFF1_TARGET = 0xFFFF * (1 << (8 * (0x1D - 3)))


# --------------------------------------------------------------------------- payout scripts
def resolve_scripts(rpc: RPC, args, chain: str):
    hrp = HRP_FOR_CHAIN.get(chain)
    if args.miner_address:
        miner_script = address_to_script(args.miner_address, hrp)
    else:
        try:
            miner_script = address_to_script(rpc.call("getnewaddress", "", "bech32"), hrp)
        except RPCError as e:
            raise SystemExit("--miner-address not given and node wallet unavailable (%s)" % e)
    treasury_script = None
    if args.treasury_bps > 0:
        if not args.treasury_address:
            raise SystemExit("--treasury-address is required when --treasury-bps > 0")
        treasury_script = address_to_script(args.treasury_address, hrp)
    elif args.treasury_address:
        treasury_script = address_to_script(args.treasury_address, hrp)
    return miner_script, treasury_script


# --------------------------------------------------------------------------- mine mode
def mine(args):
    rpc = RPC(args.rpc_url, args.rpc_cookie)
    info = rpc.call("getblockchaininfo")
    chain = info["chain"]
    miner_script, treasury_script = resolve_scripts(rpc, args, chain)
    log("mine: chain=%s height=%d treasury_bps=%d threads=%d" % (chain, info["blocks"], args.treasury_bps, args.threads))
    mined = 0
    results = []
    while args.blocks == 0 or mined < args.blocks:
        tpl = rpc.getblocktemplate()
        job = Job(tpl, miner_script, treasury_script, args.treasury_bps)
        extranonce = struct.pack("<Q", int(time.time() * 1000) & 0xFFFFFFFFFFFFFFFF)
        cb = job.coinbase(extranonce)
        cb_txid, _ = coinbase_ids(cb)
        hdr0 = job.header(job.merkle(cb_txid), 0)
        res = grind(hdr0, job.target, args.threads, hasher=args.hasher)
        if not res["found"]:
            log("nonce space exhausted at height %d (%d hashes); refreshing template" % (job.height, res["hashes"]))
            continue
        nonce = res["nonce"]
        blk = job.block(cb, nonce)
        bhash = sha256d(blk[:80])[::-1].hex()
        assert bhash == res["hash"], "hasher/python hash mismatch"
        sub = rpc.call("submitblock", blk.hex())
        if sub is None:
            mined += 1
            results.append({"height": job.height, "hash": bhash, "nonce": nonce,
                            "coinbasevalue": job.coinbasevalue, "miner_sats": job.miner_sats,
                            "treasury_sats": job.treasury_sats, "mh_per_sec": res["mh_per_sec"],
                            "hashes": res["hashes"]})
            log("ACCEPTED block height=%d hash=%s miner=%d treasury=%d total=%d (%.3f MH/s)" % (
                job.height, bhash, job.miner_sats, job.treasury_sats, job.miner_sats + job.treasury_sats,
                res["mh_per_sec"]))
        else:
            log("submitblock rejected height=%d hash=%s: %s" % (job.height, bhash, sub))
            if sub in ("duplicate", "inconclusive"):
                continue
            time.sleep(0.5)
    print(json.dumps({"mode": "mine", "chain": chain, "blocks": results}, indent=2))
    return 0


# --------------------------------------------------------------------------- stratum v1 server
class StratumServer:
    def __init__(self, rpc: RPC, miner_script: bytes, treasury_script, bps: int, host: str, port: int,
                 difficulty, hasher: str, poll: float = 1.0):
        self.rpc = rpc
        self.miner_script = miner_script
        self.treasury_script = treasury_script
        self.bps = bps
        self.host, self.port = host, port
        self.fixed_diff = difficulty
        self.hasher = hasher
        self.poll = poll
        self.lock = threading.RLock()
        self.jobs = {}
        self.job_order = []
        self.current = None
        self.clients = set()
        self.next_e1 = 1
        self.next_job = 1
        self.stats = {"shares": 0, "rejected": 0, "blocks_submitted": 0, "blocks_accepted": 0}
        self.accepted_blocks = []
        self.seen_shares = set()
        self.stop_evt = threading.Event()
        self.srv = None

    def refresh(self, force=False):
        tpl = self.rpc.getblocktemplate()
        with self.lock:
            cur = self.jobs.get(self.current) if self.current else None
            if cur and not force and cur.prev_display == tpl["previousblockhash"] and \
                    [t.get("txid") for t in cur.tpl.get("transactions", [])] == \
                    [t.get("txid") for t in tpl.get("transactions", [])]:
                return False
            job = Job(tpl, self.miner_script, self.treasury_script, self.bps)
            jid = "%x" % self.next_job
            self.next_job += 1
            self.jobs[jid] = job
            self.job_order.append(jid)
            while len(self.job_order) > 8:
                old = self.job_order.pop(0)
                if old != jid:
                    self.jobs.pop(old, None)
            clean = cur is None or cur.prev_display != tpl["previousblockhash"]
            self.current = jid
            clients = list(self.clients)
        for c in clients:
            try:
                c.send_job(jid, job, clean)
            except OSError:
                pass
        log("stratum: new job %s height=%d prev=%s... coinbasevalue=%d miner=%d treasury=%d" % (
            jid, job.height, job.prev_display[:16], job.coinbasevalue, job.miner_sats, job.treasury_sats))
        return True

    def difficulty_for(self, job: Job) -> float:
        if self.fixed_diff is not None:
            return self.fixed_diff
        # default: share difficulty == network difficulty, so every accepted share is a block
        return DIFF1_TARGET / job.target

    def poller(self):
        while not self.stop_evt.wait(self.poll):
            try:
                self.refresh()
            except Exception as e:  # node hiccup; keep serving
                log("stratum: template refresh failed: %s" % e)

    def serve(self):
        server = self

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        class Handler(StratumHandler):
            srv_ref = server

        self.refresh(force=True)
        self.srv = Server((self.host, self.port), Handler)
        threading.Thread(target=self.poller, daemon=True).start()
        log("stratum: listening on stratum+tcp://%s:%d" % (self.host, self.port))
        self.srv.serve_forever(poll_interval=0.2)

    def shutdown(self):
        self.stop_evt.set()
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()


class StratumHandler(socketserver.BaseRequestHandler):
    srv_ref = None

    def setup(self):
        self.srv = self.srv_ref
        self.wlock = threading.Lock()
        self.buf = b""
        with self.srv.lock:
            self.e1 = struct.pack("<I", self.srv.next_e1)
            self.srv.next_e1 = (self.srv.next_e1 + 1) & 0xFFFFFFFF
            self.srv.clients.add(self)
        self.subscribed = False
        self.worker = None
        self.difficulty = None
        self.request.settimeout(600)

    def finish(self):
        with self.srv.lock:
            self.srv.clients.discard(self)

    def send(self, obj):
        data = (json.dumps(obj) + "\n").encode()
        with self.wlock:
            self.request.sendall(data)

    def reply(self, mid, result=None, error=None):
        self.send({"id": mid, "result": result, "error": error})

    def send_difficulty(self, job: Job):
        d = self.srv.difficulty_for(job)
        self.difficulty = d
        self.send({"id": None, "method": "mining.set_difficulty", "params": [d]})

    def send_job(self, jid, job: Job, clean):
        if not self.subscribed:
            return
        coinb1, coinb2 = job.stratum_coinb()
        branch = [h.hex() for h in merkle_branch([b"\x00" * 32] + job.txids, 0)]
        self.send({"id": None, "method": "mining.notify", "params": [
            jid, job.stratum_prevhash(), coinb1.hex(), coinb2.hex(), branch,
            "%08x" % (job.version & 0xFFFFFFFF), job.bits_hex, "%08x" % job.curtime, bool(clean)]})

    def handle(self):
        peer = "%s:%d" % self.client_address[:2]
        try:
            while True:
                chunk = self.request.recv(65536)
                if not chunk:
                    break
                self.buf += chunk
                while b"\n" in self.buf:
                    line, self.buf = self.buf.split(b"\n", 1)
                    if line.strip():
                        self.dispatch(line, peer)
        except (OSError, socket.timeout):
            pass
        log("stratum: client %s disconnected" % peer)

    def dispatch(self, line: bytes, peer: str):
        try:
            msg = json.loads(line)
        except ValueError:
            return
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or []
        if method == "mining.subscribe":
            self.reply(mid, [[["mining.set_difficulty", "code256-1"], ["mining.notify", "code256-2"]],
                             self.e1.hex(), 4])
            self.subscribed = True
            with self.srv.lock:
                jid = self.srv.current
                job = self.srv.jobs[jid]
            self.send_difficulty(job)
            self.send_job(jid, job, True)
            log("stratum: client %s subscribed" % peer)
        elif method == "mining.authorize":
            self.worker = str(params[0]) if params else ""
            self.reply(mid, True)
            log("stratum: client %s authorized" % peer)
        elif method == "mining.extranonce.subscribe":
            self.reply(mid, False)
        elif method == "mining.configure":
            req = params[0] if params else []
            self.reply(mid, {"version-rolling": False} if "version-rolling" in req else {})
        elif method == "mining.submit":
            self.submit(mid, params, peer)
        elif method in ("mining.suggest_difficulty", "mining.suggest_target"):
            self.reply(mid, True)
        elif method == "mining.get_transactions":
            self.reply(mid, [])
        else:
            self.reply(mid, None, [20, "unknown method %s" % method, None])

    def submit(self, mid, params, peer):
        srv = self.srv
        if len(params) < 5:
            self.reply(mid, None, [20, "invalid params", None])
            return
        worker, jid, e2_hex, ntime_hex, nonce_hex = params[:5]
        with srv.lock:
            job = srv.jobs.get(str(jid))
            stale = str(jid) != srv.current
        if job is None:
            srv.stats["rejected"] += 1
            self.reply(mid, None, [21, "job not found", None])
            return
        try:
            e2 = bytes.fromhex(e2_hex)
            ntime = int(ntime_hex, 16)
            nonce = int(nonce_hex, 16)
            if len(e2) != job.e2_size or not 0 <= nonce <= 0xFFFFFFFF or not 0 <= ntime <= 0xFFFFFFFF:
                raise ValueError
        except (ValueError, TypeError):
            srv.stats["rejected"] += 1
            self.reply(mid, None, [20, "invalid params", None])
            return
        key = (str(jid), self.e1, e2, ntime, nonce)
        with srv.lock:
            dup = key in srv.seen_shares
            srv.seen_shares.add(key)
        if dup:
            srv.stats["rejected"] += 1
            self.reply(mid, None, [22, "duplicate share", None])
            return
        coinb1, coinb2 = job.stratum_coinb()
        coinbase_stripped = coinb1 + self.e1 + e2 + coinb2
        cb_txid = sha256d(coinbase_stripped)
        merkle = merkle_root([cb_txid] + job.txids)
        header = job.header(merkle, nonce, ntime)
        h = header_hash_int(header)
        share_target = int(DIFF1_TARGET / (self.difficulty or srv.difficulty_for(job)))
        if h > share_target and h > job.target:
            srv.stats["rejected"] += 1
            self.reply(mid, None, [23, "low difficulty share", None])
            return
        srv.stats["shares"] += 1
        self.reply(mid, True)
        bhash = sha256d(header)[::-1].hex()
        log("stratum: share accepted from %s job=%s hash=%s%s" % (peer, jid, bhash, " (stale job)" if stale else ""))
        if h <= job.target:
            cb_full = build_coinbase(job.height, job.coinbase_outputs(), self.e1 + e2, witness=True)
            assert coinbase_ids(cb_full)[0] == cb_txid
            blk = header + varint(1 + len(job.txs)) + cb_full + b"".join(job.txs)
            srv.stats["blocks_submitted"] += 1
            try:
                res = srv.rpc.call("submitblock", blk.hex())
            except RPCError as e:
                res = str(e)
            if res is None:
                srv.stats["blocks_accepted"] += 1
                srv.accepted_blocks.append({"height": job.height, "hash": bhash, "miner_sats": job.miner_sats,
                                            "treasury_sats": job.treasury_sats,
                                            "coinbasevalue": job.coinbasevalue})
                log("stratum: BLOCK ACCEPTED height=%d hash=%s miner=%d treasury=%d" % (
                    job.height, bhash, job.miner_sats, job.treasury_sats))
                try:
                    srv.refresh(force=True)
                except Exception as e:
                    log("stratum: refresh after block failed: %s" % e)
            else:
                log("stratum: submitblock result for %s: %s" % (bhash, res))


def stratum(args):
    rpc = RPC(args.rpc_url, args.rpc_cookie)
    chain = rpc.call("getblockchaininfo")["chain"]
    miner_script, treasury_script = resolve_scripts(rpc, args, chain)
    srv = StratumServer(rpc, miner_script, treasury_script, args.treasury_bps, args.host, args.port,
                        args.difficulty, args.hasher, args.poll)
    log("stratum: chain=%s treasury_bps=%d" % (chain, args.treasury_bps))
    try:
        srv.serve()
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        log("stratum: stats " + json.dumps(srv.stats))
    return 0


# --------------------------------------------------------------------------- CLI
def log(msg: str):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, file=sys.stderr, flush=True)


def bps_type(s: str) -> int:
    v = int(s)
    if v < 0 or v > MAX_TREASURY_BPS:
        raise argparse.ArgumentTypeError("treasury bps must be 0..%d" % MAX_TREASURY_BPS)
    return v


def main(argv=None):
    ap = argparse.ArgumentParser(description="Code256 / 118^118 custom miner and Stratum v1 server")
    sub = ap.add_subparsers(dest="mode", required=True)

    def common(p):
        p.add_argument("--rpc-url", default="http://127.0.0.1:18443")
        p.add_argument("--rpc-cookie", default=None, help="path to the node's .cookie file")
        p.add_argument("--miner-address", default=os.environ.get("MINER_ADDRESS") or None,
                       help="bech32/bech32m payout address for the miner share (env MINER_ADDRESS)")
        p.add_argument("--treasury-address", default=os.environ.get("TREASURY_ADDRESS") or None,
                       help="bech32/bech32m payout address for the treasury share (env TREASURY_ADDRESS)")
        p.add_argument("--treasury-bps", type=bps_type, default=bps_type(os.environ.get("TREASURY_BPS", "0")),
                       help="0..5000 basis points of the coinbase reward (env TREASURY_BPS)")
        p.add_argument("--hasher", default=HASHER)

    m = sub.add_parser("mine", help="solo CPU mining via getblocktemplate/submitblock")
    common(m)
    m.add_argument("--blocks", type=int, default=1, help="number of blocks to mine (0 = continuous)")
    m.add_argument("--threads", type=int, default=os.cpu_count() or 1)

    s = sub.add_parser("stratum", help="Stratum v1 TCP server for ASICs / rented hashrate")
    common(s)
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=3333)
    s.add_argument("--difficulty", type=float, default=None,
                   help="share difficulty (default: network difficulty, so every share is a block)")
    s.add_argument("--poll", type=float, default=1.0, help="seconds between template refreshes")

    args = ap.parse_args(argv)
    try:
        return mine(args) if args.mode == "mine" else stratum(args)
    except RPCError as e:
        log("RPC error: %s" % e)
        return 2
    except AddressError as e:
        log("address error: %s" % e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
