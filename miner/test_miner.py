#!/usr/bin/env python3
"""Automated test suite for the Code256 / 118^118 custom miner and Stratum v1 server.

Unit tests + live end-to-end regtest tests on an isolated temporary bitcoind
(/tmp/code256-miner-regtest, ephemeral ports). Never touches other running nodes or services.
"""
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import code256_miner as m  # noqa: E402

HASHER = os.path.join(HERE, "code256_hasher")
# bitcoind / bitcoin-cli: $BITCOIND / $BITCOINCLI, else PATH, else a local release dir ($BITCOIN_RELEASE).
RELEASE = os.environ.get("BITCOIN_RELEASE", "")
BITCOIND = os.environ.get("BITCOIND") or shutil.which("bitcoind") or os.path.join(RELEASE, "bitcoind")
BITCOINCLI = os.environ.get("BITCOINCLI") or shutil.which("bitcoin-cli") or os.path.join(RELEASE, "bitcoin-cli")
DATADIR = "/tmp/code256-miner-regtest"


def dsha(b):
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def hasher_hash(header: bytes, scalar=False):
    cmd = [HASHER, "--hash-only", "--header", header.hex()] + (["--scalar"] if scalar else [])
    return json.loads(subprocess.run(cmd, capture_output=True, text=True, check=True).stdout)


# =========================================================================== unit tests
class TestBech32(unittest.TestCase):
    def test_mainnet_p2wpkh(self):
        hrp, v, prog = m.decode_segwit_address("bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4")
        self.assertEqual((hrp, v, prog.hex()), ("bc", 0, "751e76e8199196d454941c45d1b3a323f1433bd6"))
        self.assertEqual(m.address_to_script("bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4").hex(),
                         "0014751e76e8199196d454941c45d1b3a323f1433bd6")

    def test_mainnet_p2wsh(self):
        a = "bc1qrp33g0q5c5txsp9arysrx4k6zdkfs4nce4xj0gdcccefvpysxf3qccfmv3"
        self.assertEqual(m.address_to_script(a).hex(),
                         "00201863143c14c5166804bd19203356da136c985678cd4d27a1b8c6329604903262")

    def test_mainnet_p2tr(self):
        a = "bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqzk5jj0"
        hrp, v, prog = m.decode_segwit_address(a)
        self.assertEqual((hrp, v), ("bc", 1))
        self.assertEqual(m.address_to_script(a).hex(),
                         "512079be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798")

    def test_signet_tb1q_roundtrip(self):
        prog = bytes(range(20))
        a = m.encode_segwit_address("tb", 0, prog)
        self.assertTrue(a.startswith("tb1q"))
        self.assertEqual(m.decode_segwit_address(a), ("tb", 0, prog))
        self.assertEqual(m.address_to_script(a, "tb").hex(), "0014" + prog.hex())

    def test_signet_tb1p_roundtrip(self):
        prog = bytes(range(32))
        a = m.encode_segwit_address("tb", 1, prog)
        self.assertTrue(a.startswith("tb1p"))
        self.assertEqual(m.address_to_script(a, "tb").hex(), "5120" + prog.hex())

    def test_regtest_roundtrip(self):
        for v, prog in ((0, os.urandom(20)), (0, os.urandom(32)), (1, os.urandom(32))):
            a = m.encode_segwit_address("bcrt", v, prog)
            self.assertEqual(m.decode_segwit_address(a), ("bcrt", v, prog))

    def test_uppercase_ok(self):
        self.assertEqual(m.decode_segwit_address("BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4")[0], "bc")

    def test_invalid_rejected(self):
        for bad in ["bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t5",          # bad checksum
                    "bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqh2y7hd",  # v1 encoded with bech32
                    "BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3t4",          # mixed case
                    "ltc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4",          # foreign hrp
                    "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2",                   # base58 not supported
                    ""]:
            with self.assertRaises(m.AddressError, msg=bad):
                m.decode_segwit_address(bad)

    def test_network_mismatch(self):
        with self.assertRaises(m.AddressError):
            m.address_to_script("bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4", "bcrt")


class TestBIP34(unittest.TestCase):
    def test_heights(self):
        exp = {0: "00", 1: "51", 2: "52", 16: "60", 17: "0111", 127: "017f", 128: "028000",
               255: "02ff00", 256: "020001", 32767: "02ff7f", 32768: "03008000",
               8388607: "03ffff7f", 8388608: "0400008000", 56537: "03d9dc00"}
        for h, e in exp.items():
            self.assertEqual(m.bip34_height(h).hex(), e, h)


class TestSplit(unittest.TestCase):
    def test_conservation_edges(self):
        values = [0, 1, 2, 9999, 10000, 312499999, 312500000, 5000000000, 5000000001, 625000123]
        for v in values:
            for bps in range(0, 5001, 7):
                miner, tre = m.split_reward(v, bps)
                self.assertEqual(miner + tre, v)
                self.assertEqual(tre, v * bps // 10000)
                self.assertGreaterEqual(miner, tre if bps <= 5000 else 0)
        self.assertEqual(m.split_reward(5000000000, 1000), (4500000000, 500000000))
        self.assertEqual(m.split_reward(5000000000, 0), (5000000000, 0))
        self.assertEqual(m.split_reward(5000000000, 5000), (2500000000, 2500000000))

    def test_reject_out_of_range(self):
        for bps in (-1, 5001, 10000, True):
            with self.assertRaises(ValueError):
                m.split_reward(5000000000, bps)
        with self.assertRaises(ValueError):
            m.split_reward(-1, 100)

    def test_outputs_sum(self):
        ms, ts = b"\x00\x14" + b"\x11" * 20, b"\x51\x20" + b"\x22" * 32
        outs = m.payout_outputs(5000000000, ms, ts, 1000)
        self.assertEqual(outs, [(4500000000, ms), (500000000, ts)])
        self.assertEqual(m.payout_outputs(5000000000, ms, None, 0), [(5000000000, ms)])
        with self.assertRaises(ValueError):
            m.payout_outputs(5000000000, ms, None, 1000)


class TestWitnessCommitment(unittest.TestCase):
    def test_commitment_formula(self):
        wtxids = [os.urandom(32) for _ in range(3)]
        root = m.merkle_root([b"\x00" * 32] + wtxids)
        self.assertEqual(m.witness_commitment_script(wtxids), b"\x6a\x24\xaa\x21\xa9\xed" + dsha(root + b"\x00" * 32))

    def test_empty_block_commitment(self):
        # no transactions: witness root is the zero coinbase wtxid
        self.assertEqual(m.witness_commitment_script([]),
                         b"\x6a\x24\xaa\x21\xa9\xed" + dsha(b"\x00" * 32 + b"\x00" * 32))

    def test_coinbase_txid_vs_wtxid(self):
        cb = m.build_coinbase(100, [(5000000000, b"\x00\x14" + b"\x11" * 20)], b"\x01\x02\x03\x04", witness=True)
        txid, wtxid = m.coinbase_ids(cb)
        stripped = m.build_coinbase(100, [(5000000000, b"\x00\x14" + b"\x11" * 20)], b"\x01\x02\x03\x04", witness=False)
        self.assertEqual(txid, dsha(stripped))
        self.assertEqual(wtxid, dsha(cb))
        self.assertNotEqual(txid, wtxid)

    def test_merkle_branch(self):
        for n in range(1, 12):
            leaves = [os.urandom(32) for _ in range(n)]
            br = m.merkle_branch(leaves, 0)
            h = leaves[0]
            for s in br:
                h = dsha(h + s)
            self.assertEqual(h, m.merkle_root(leaves), n)

    def test_genesis_merkle(self):
        # genesis coinbase txid == genesis merkle root
        self.assertEqual(m.merkle_root([bytes.fromhex(
            "3ba3edfd7a7b12b27ac72c3e67768f617fc81bc3888a51323a9fb8aa4b1e5e4a")]).hex(),
            "3ba3edfd7a7b12b27ac72c3e67768f617fc81bc3888a51323a9fb8aa4b1e5e4a")


class TestHasher(unittest.TestCase):
    GENESIS = bytes.fromhex("01000000" + "00" * 32 +
                            "3ba3edfd7a7b12b27ac72c3e67768f617fc81bc3888a51323a9fb8aa4b1e5e4a" +
                            "29ab5f49" + "ffff001d" + "1dac2b7c")

    def test_genesis_hash(self):
        for sc in (False, True):
            self.assertEqual(hasher_hash(self.GENESIS, sc)["hash"],
                             "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f")

    def test_midstate_random_headers(self):
        import random
        rnd = random.Random(118)
        for _ in range(40):
            h = bytes(rnd.randrange(256) for _ in range(80))
            for sc in (False, True):
                self.assertEqual(hasher_hash(h, sc)["hash"], dsha(h)[::-1].hex())

    def test_grind_meets_target_and_reports(self):
        for bits in ("207fffff", "1e0fffff"):
            h = bytearray(self.GENESIS)
            h[72:76] = int(bits, 16).to_bytes(4, "little")
            h[76:80] = b"\x00" * 4
            for threads in ("1", "3"):
                o = json.loads(subprocess.run([HASHER, "--header", bytes(h).hex(), "--bits", bits,
                                               "--threads", threads], capture_output=True, text=True).stdout)
                self.assertTrue(o["found"])
                d = dsha(bytes(h[:76]) + o["nonce"].to_bytes(4, "little"))
                b = int(bits, 16)
                self.assertLessEqual(int.from_bytes(d, "little"), (b & 0x7FFFFF) << (8 * ((b >> 24) - 3)))
                self.assertEqual(o["hash"], d[::-1].hex())
                for k in ("hashes", "elapsed_sec", "mh_per_sec"):
                    self.assertIn(k, o)

    def test_target_hex_equals_bits(self):
        h = bytearray(self.GENESIS)
        h[72:76] = (0x1E0FFFFF).to_bytes(4, "little")
        t = (0x0FFFFF) << (8 * (0x1E - 3))
        o = json.loads(subprocess.run([HASHER, "--header", bytes(h).hex(), "--target", "%064x" % t,
                                       "--threads", "2"], capture_output=True, text=True).stdout)
        self.assertTrue(o["found"])
        self.assertLessEqual(int(o["hash"], 16), t)

    def test_not_found_when_range_exhausted(self):
        h = bytearray(self.GENESIS)
        h[72:76] = (0x1D00FFFF).to_bytes(4, "little")
        h[76:80] = b"\x00" * 4
        p = subprocess.run([HASHER, "--header", bytes(h).hex(), "--bits", "1d00ffff", "--max-nonces", "1000",
                            "--threads", "2"], capture_output=True, text=True)
        o = json.loads(p.stdout)
        self.assertFalse(o["found"])
        self.assertEqual(o["hashes"], 1000)
        self.assertEqual(p.returncode, 1)

    def test_bench(self):
        o = json.loads(subprocess.run([HASHER, "--bench", "--seconds", "1"], capture_output=True, text=True).stdout)
        self.assertTrue(o["bench"])
        self.assertGreater(o["mh_per_sec"], 0)
        print("\n[bench] %.3f MH/s on %d threads (%s)" % (o["mh_per_sec"], o["threads"], o["backend"]))


# =========================================================================== live regtest
class Regtest:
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
        shutil.rmtree(DATADIR, ignore_errors=True)

    @property
    def cookie(self):
        return os.path.join(DATADIR, "regtest", ".cookie")

    def rpc_url(self):
        return "http://127.0.0.1:%d" % self.rpcport


RT = None
ADDR = {}
RESULTS = {"mine": [], "stratum": []}


def sats(v):
    return int(round(float(v) * 100000000))


def check_block_split(tc, height, expect_hash, miner_addr, treasury_addr):
    bh = RT.cli("getblockhash", str(height))
    tc.assertEqual(bh, expect_hash)
    blk = json.loads(RT.cli("getblock", bh, "2"))
    tc.assertEqual(blk["height"], height)
    tc.assertEqual(blk["confirmations"] >= 1, True)
    cb = blk["tx"][0]
    outs = cb["vout"]
    miner = [o for o in outs if o["scriptPubKey"].get("address") == miner_addr]
    treas = [o for o in outs if o["scriptPubKey"].get("address") == treasury_addr]
    commit = [o for o in outs if o["scriptPubKey"]["hex"].startswith("6a24aa21a9ed")]
    tc.assertEqual(len(miner), 1)
    tc.assertEqual(len(treas), 1)
    tc.assertEqual(len(commit), 1)
    ms, ts = sats(miner[0]["value"]), sats(treas[0]["value"])
    fees = sum(sats(tx.get("fee", 0)) for tx in blk["tx"][1:])
    subsidy = 50 * 100000000 >> ((height - 1) // 150) if height else 0
    # regtest subsidy halves every 150 blocks
    total_out = sum(sats(o["value"]) for o in outs)
    tc.assertEqual(ms, 4500000000)
    tc.assertEqual(ts, 500000000)
    tc.assertEqual(ms + ts, total_out)
    tc.assertEqual(total_out, subsidy + fees)
    tc.assertIn(b"code256/118".hex(), cb["vin"][0]["coinbase"])
    return {"height": height, "hash": bh, "miner_sats": ms, "treasury_sats": ts,
            "coinbase_total_out": total_out, "subsidy_plus_fees": subsidy + fees,
            "witness_commitment": commit[0]["scriptPubKey"]["hex"]}


class TestLiveRegtest(unittest.TestCase):
    def test_1_mine_three_blocks(self):
        p = subprocess.run([sys.executable, os.path.join(HERE, "code256_miner.py"), "mine",
                            "--rpc-url", RT.rpc_url(), "--rpc-cookie", RT.cookie,
                            "--miner-address", ADDR["miner"], "--treasury-address", ADDR["treasury"],
                            "--treasury-bps", "1000", "--blocks", "3", "--threads", str(os.cpu_count())],
                           capture_output=True, text=True, timeout=600)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual(len(out["blocks"]), 3)
        self.assertEqual(int(RT.cli("getblockcount")), 3)
        for b in out["blocks"]:
            RESULTS["mine"].append(check_block_split(self, b["height"], b["hash"], ADDR["miner"], ADDR["treasury"]))

    def test_2_mine_with_mempool_segwit_tx(self):
        # a real SegWit spend in the mempool so the block has >1 tx and non-trivial witness data
        # mature some wallet coins (coinbase needs 100 confirmations) using the node's own generator
        RT.cli("generatetoaddress", "101", ADDR["other"])
        RT.cli("sendtoaddress", ADDR["miner"], "1.5", wallet="t")
        mp = json.loads(RT.cli("getrawmempool"))
        self.assertGreaterEqual(len(mp), 1)
        start = int(RT.cli("getblockcount"))
        p = subprocess.run([sys.executable, os.path.join(HERE, "code256_miner.py"), "mine",
                            "--rpc-url", RT.rpc_url(), "--rpc-cookie", RT.cookie,
                            "--miner-address", ADDR["miner"], "--treasury-address", ADDR["treasury"],
                            "--treasury-bps", "1000", "--blocks", "1"], capture_output=True, text=True, timeout=600)
        self.assertEqual(p.returncode, 0, p.stderr)
        b = json.loads(p.stdout)["blocks"][0]
        bh = RT.cli("getblockhash", str(start + 1))
        self.assertEqual(bh, b["hash"])
        blk = json.loads(RT.cli("getblock", bh, "2"))
        self.assertGreaterEqual(len(blk["tx"]), 2)
        cb = blk["tx"][0]
        fees = sum(sats(t["fee"]) for t in blk["tx"][1:])
        self.assertGreater(fees, 0)
        total = sum(sats(o["value"]) for o in cb["vout"])
        ms = sats([o for o in cb["vout"] if o["scriptPubKey"].get("address") == ADDR["miner"]][0]["value"])
        ts = sats([o for o in cb["vout"] if o["scriptPubKey"].get("address") == ADDR["treasury"]][0]["value"])
        self.assertEqual(ms + ts, total)
        self.assertEqual(total, 5000000000 + fees)
        self.assertEqual(ts, total * 1000 // 10000)
        # witness commitment matches recomputation from the block's wtxids
        wtxids = [bytes.fromhex(t["hash"])[::-1] for t in blk["tx"][1:]]
        commit = [o for o in cb["vout"] if o["scriptPubKey"]["hex"].startswith("6a24aa21a9ed")][0]
        self.assertEqual(commit["scriptPubKey"]["hex"], m.witness_commitment_script(wtxids).hex())
        self.assertEqual(json.loads(RT.cli("getrawmempool")), [])
        RESULTS["mine"].append({"height": start + 1, "hash": bh, "miner_sats": ms, "treasury_sats": ts,
                                "coinbase_total_out": total, "subsidy_plus_fees": 5000000000 + fees,
                                "txs_in_block": len(blk["tx"]), "fees": fees})

    def test_3_stratum_v1(self):
        port = free_port()
        logf = open(os.path.join(tempfile.gettempdir(), "code256-stratum-test.log"), "w")
        srv = subprocess.Popen([sys.executable, os.path.join(HERE, "code256_miner.py"), "stratum",
                                "--rpc-url", RT.rpc_url(), "--rpc-cookie", RT.cookie,
                                "--miner-address", ADDR["miner"], "--treasury-address", ADDR["treasury"],
                                "--treasury-bps", "1000", "--host", "127.0.0.1", "--port", str(port)],
                               stdout=logf, stderr=logf)
        try:
            for _ in range(100):
                try:
                    s = socket.create_connection(("127.0.0.1", port), timeout=2)
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("stratum server did not listen")
            start = int(RT.cli("getblockcount"))
            found = stratum_client_mine(self, s)
            s.close()
            deadline = time.time() + 30
            while time.time() < deadline and int(RT.cli("getblockcount")) == start:
                time.sleep(0.2)
            self.assertEqual(int(RT.cli("getblockcount")), start + 1, "stratum block not accepted")
            RESULTS["stratum"].append(check_block_split(self, start + 1, found, ADDR["miner"], ADDR["treasury"]))
        finally:
            srv.terminate()
            srv.wait(timeout=10)
            logf.close()


class LineSock:
    def __init__(self, s):
        self.s = s
        self.buf = b""
        self.pending = []

    def send(self, obj):
        self.s.sendall((json.dumps(obj) + "\n").encode())

    def recv(self):
        while not self.pending:
            chunk = self.s.recv(65536)
            if not chunk:
                raise EOFError
            self.buf += chunk
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                if line.strip():
                    self.pending.append(json.loads(line))
        return self.pending.pop(0)


def stratum_client_mine(tc, sock):
    """A minimal but real Stratum v1 miner client."""
    c = LineSock(sock)
    c.send({"id": 1, "method": "mining.subscribe", "params": ["code256-test-client/1.0"]})
    sub = None
    notes = []
    while sub is None:
        msg = c.recv()
        if msg.get("id") == 1:
            sub = msg
        else:
            notes.append(msg)
    tc.assertIsNone(sub["error"])
    e1_hex, e2_size = sub["result"][1], sub["result"][2]
    tc.assertEqual(e2_size, 4)
    c.send({"id": 2, "method": "mining.authorize", "params": ["code256.worker1", "x"]})
    auth = None
    while auth is None:
        msg = c.recv()
        if msg.get("id") == 2:
            auth = msg
        else:
            notes.append(msg)
    tc.assertTrue(auth["result"])
    diff = None
    notify = None
    while notify is None or diff is None:
        msg = notes.pop(0) if notes else c.recv()
        if msg.get("method") == "mining.set_difficulty":
            diff = msg["params"][0]
        elif msg.get("method") == "mining.notify":
            notify = msg["params"]
    tc.assertGreater(diff, 0)
    job_id, prevhash, coinb1, coinb2, branch, version, nbits, ntime, clean = notify
    e2 = os.urandom(e2_size)
    coinbase = bytes.fromhex(coinb1) + bytes.fromhex(e1_hex) + e2 + bytes.fromhex(coinb2)
    root = dsha(coinbase)
    for b in branch:
        root = dsha(root + bytes.fromhex(b))
    prev_internal = m.swap_words(bytes.fromhex(prevhash))
    header0 = (bytes.fromhex(version)[::-1] + prev_internal + root + bytes.fromhex(ntime)[::-1]
               + bytes.fromhex(nbits)[::-1])
    target = m.target_from_bits(int(nbits, 16))
    o = json.loads(subprocess.run([HASHER, "--header", (header0 + b"\x00" * 4).hex(), "--target", "%064x" % target,
                                   "--threads", str(os.cpu_count())], capture_output=True, text=True).stdout)
    tc.assertTrue(o["found"])
    nonce = o["nonce"]
    c.send({"id": 3, "method": "mining.submit",
            "params": ["code256.worker1", job_id, e2.hex(), ntime, "%08x" % nonce]})
    while True:
        msg = c.recv()
        if msg.get("id") == 3:
            break
    tc.assertTrue(msg["result"], msg)
    return o["hash"]


def setUpModule():
    global RT
    RT = Regtest()
    RT.start()
    RT.cli("createwallet", "t")
    ADDR["miner"] = RT.cli("getnewaddress", "", "bech32", wallet="t")
    ADDR["treasury"] = RT.cli("getnewaddress", "", "bech32m", wallet="t")
    ADDR["other"] = RT.cli("getnewaddress", "", "bech32", wallet="t")


def tearDownModule():
    if RT:
        RT.stop()
    print("\n[live results] " + json.dumps(RESULTS, indent=2))


if __name__ == "__main__":
    # unit tests first, then live tests; fund wallet after first blocks are mature
    unittest.main(verbosity=2)
