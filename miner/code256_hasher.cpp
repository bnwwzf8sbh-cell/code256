// code256_hasher.cpp - Code256 / 118^118 multi-threaded SHA-256d block-header grinder.
//
// C++20, build:  g++ -std=c++20 -O3 -march=native -pthread -o code256_hasher code256_hasher.cpp
//
// Grinds the 32-bit nonce of an 80-byte Bitcoin block header: hash = SHA256d(header), and a nonce
// is valid when hash (interpreted little-endian) <= target.  The first 64 bytes of the header are
// compressed once into a midstate; each nonce only compresses the second 64-byte chunk, then the
// 32-byte second SHA-256.  Uses the x86 SHA-NI instructions when the CPU has them (runtime check),
// otherwise a portable scalar SHA-256.
//
// Usage:
//   code256_hasher --header <160 hex> (--target <64 hex> | --bits <8 hex>) [--start-nonce N]
//                  [--max-nonces N] [--threads T] [--scalar]
//   code256_hasher --bench [--threads T] [--seconds S] [--scalar]
// Output (stdout, JSON):
//   { "found": true/false, "nonce": ..., "hash": "...", "hashes": ..., "elapsed_sec": ..., "mh_per_sec": ... }

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <thread>
#include <vector>

#if defined(__x86_64__) || defined(__i386__)
#include <immintrin.h>
#define CODE256_X86 1
#endif

namespace {

alignas(64) const uint32_t K[64] = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2};

const uint32_t IV[8] = {0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19};

inline uint32_t rotr(uint32_t x, int n) { return (x >> n) | (x << (32 - n)); }
inline uint32_t load_be32(const uint8_t* p) {
    return (uint32_t(p[0]) << 24) | (uint32_t(p[1]) << 16) | (uint32_t(p[2]) << 8) | uint32_t(p[3]);
}
inline void store_be32(uint8_t* p, uint32_t v) {
    p[0] = uint8_t(v >> 24); p[1] = uint8_t(v >> 16); p[2] = uint8_t(v >> 8); p[3] = uint8_t(v);
}

// ---------------- portable scalar SHA-256 compression ----------------
void compress_scalar(uint32_t st[8], const uint8_t blk[64]) {
    uint32_t w[64];
    for (int i = 0; i < 16; ++i) w[i] = load_be32(blk + 4 * i);
    for (int i = 16; i < 64; ++i) {
        uint32_t s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >> 3);
        uint32_t s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >> 10);
        w[i] = w[i - 16] + s0 + w[i - 7] + s1;
    }
    uint32_t a = st[0], b = st[1], c = st[2], d = st[3], e = st[4], f = st[5], g = st[6], h = st[7];
    for (int i = 0; i < 64; ++i) {
        uint32_t S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
        uint32_t ch = (e & f) ^ (~e & g);
        uint32_t t1 = h + S1 + ch + K[i] + w[i];
        uint32_t S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
        uint32_t mj = (a & b) ^ (a & c) ^ (b & c);
        uint32_t t2 = S0 + mj;
        h = g; g = f; f = e; e = d + t1; d = c; c = b; b = a; a = t1 + t2;
    }
    st[0] += a; st[1] += b; st[2] += c; st[3] += d; st[4] += e; st[5] += f; st[6] += g; st[7] += h;
}

#ifdef CODE256_X86
// ---------------- SHA-NI SHA-256 compression (Intel SHA extensions) ----------------
__attribute__((target("sha,sse4.1")))
void compress_shani(uint32_t st[8], const uint8_t blk[64]) {
    __m128i STATE0, STATE1, MSG, TMP;
    __m128i MSG0, MSG1, MSG2, MSG3;
    __m128i ABEF_SAVE, CDGH_SAVE;
    const __m128i MASK = _mm_set_epi64x(0x0c0d0e0f08090a0bULL, 0x0405060700010203ULL);

    TMP = _mm_loadu_si128(reinterpret_cast<const __m128i*>(&st[0]));
    STATE1 = _mm_loadu_si128(reinterpret_cast<const __m128i*>(&st[4]));
    TMP = _mm_shuffle_epi32(TMP, 0xB1);
    STATE1 = _mm_shuffle_epi32(STATE1, 0x1B);
    STATE0 = _mm_alignr_epi8(TMP, STATE1, 8);
    STATE1 = _mm_blend_epi16(STATE1, TMP, 0xF0);

    ABEF_SAVE = STATE0;
    CDGH_SAVE = STATE1;

    MSG0 = _mm_shuffle_epi8(_mm_loadu_si128(reinterpret_cast<const __m128i*>(blk + 0)), MASK);
    MSG1 = _mm_shuffle_epi8(_mm_loadu_si128(reinterpret_cast<const __m128i*>(blk + 16)), MASK);
    MSG2 = _mm_shuffle_epi8(_mm_loadu_si128(reinterpret_cast<const __m128i*>(blk + 32)), MASK);
    MSG3 = _mm_shuffle_epi8(_mm_loadu_si128(reinterpret_cast<const __m128i*>(blk + 48)), MASK);

#define R4(M, KK)                                                              \
    MSG = _mm_add_epi32(M, _mm_loadu_si128(reinterpret_cast<const __m128i*>(&K[KK]))); \
    STATE1 = _mm_sha256rnds2_epu32(STATE1, STATE0, MSG);                        \
    MSG = _mm_shuffle_epi32(MSG, 0x0E);                                         \
    STATE0 = _mm_sha256rnds2_epu32(STATE0, STATE1, MSG);
#define SCHED(A, B, C, D)                                                      \
    A = _mm_sha256msg1_epu32(A, B);                                            \
    TMP = _mm_alignr_epi8(D, C, 4);                                            \
    A = _mm_add_epi32(A, TMP);                                                 \
    A = _mm_sha256msg2_epu32(A, D);

    R4(MSG0, 0)
    R4(MSG1, 4)
    R4(MSG2, 8)
    R4(MSG3, 12)
    SCHED(MSG0, MSG1, MSG2, MSG3) R4(MSG0, 16)
    SCHED(MSG1, MSG2, MSG3, MSG0) R4(MSG1, 20)
    SCHED(MSG2, MSG3, MSG0, MSG1) R4(MSG2, 24)
    SCHED(MSG3, MSG0, MSG1, MSG2) R4(MSG3, 28)
    SCHED(MSG0, MSG1, MSG2, MSG3) R4(MSG0, 32)
    SCHED(MSG1, MSG2, MSG3, MSG0) R4(MSG1, 36)
    SCHED(MSG2, MSG3, MSG0, MSG1) R4(MSG2, 40)
    SCHED(MSG3, MSG0, MSG1, MSG2) R4(MSG3, 44)
    SCHED(MSG0, MSG1, MSG2, MSG3) R4(MSG0, 48)
    SCHED(MSG1, MSG2, MSG3, MSG0) R4(MSG1, 52)
    SCHED(MSG2, MSG3, MSG0, MSG1) R4(MSG2, 56)
    SCHED(MSG3, MSG0, MSG1, MSG2) R4(MSG3, 60)
#undef R4
#undef SCHED

    STATE0 = _mm_add_epi32(STATE0, ABEF_SAVE);
    STATE1 = _mm_add_epi32(STATE1, CDGH_SAVE);

    TMP = _mm_shuffle_epi32(STATE0, 0x1B);
    STATE1 = _mm_shuffle_epi32(STATE1, 0xB1);
    STATE0 = _mm_blend_epi16(TMP, STATE1, 0xF0);
    STATE1 = _mm_alignr_epi8(STATE1, TMP, 8);

    _mm_storeu_si128(reinterpret_cast<__m128i*>(&st[0]), STATE0);
    _mm_storeu_si128(reinterpret_cast<__m128i*>(&st[4]), STATE1);
}

bool cpu_has_shani() { return __builtin_cpu_supports("sha"); }
#else
bool cpu_has_shani() { return false; }
#endif

using CompressFn = void (*)(uint32_t[8], const uint8_t*);

CompressFn pick(bool scalar) {
#ifdef CODE256_X86
    if (!scalar && cpu_has_shani()) return &compress_shani;
#endif
    (void)scalar;
    return &compress_scalar;
}

// ---------------- 256-bit target (little-endian words) ----------------
struct U256 { uint32_t w[8]; }; // w[0] = least significant

// digest is SHA-256 output order; Bitcoin interprets it as little-endian integer.
inline U256 digest_to_le(const uint8_t d[32]) {
    U256 r;
    for (int i = 0; i < 8; ++i) {
        const uint8_t* p = d + 4 * i; // digest is little-endian: byte 0 is least significant
        r.w[i] = uint32_t(p[0]) | (uint32_t(p[1]) << 8) | (uint32_t(p[2]) << 16) | (uint32_t(p[3]) << 24);
    }
    return r;
}
inline bool leq(const U256& a, const U256& b) {
    for (int i = 7; i >= 0; --i) {
        if (a.w[i] < b.w[i]) return true;
        if (a.w[i] > b.w[i]) return false;
    }
    return true;
}

U256 target_from_bits(uint32_t bits) {
    U256 t{};
    uint32_t exp = bits >> 24;
    uint32_t mant = bits & 0x007fffff;
    // target = mant * 256^(exp-3)
    for (int i = 0; i < 3; ++i) {
        uint8_t byte = uint8_t(mant >> (8 * i));
        int pos = int(exp) - 3 + i; // byte position from little end
        if (pos >= 0 && pos < 32) t.w[pos / 4] |= uint32_t(byte) << (8 * (pos % 4));
    }
    if (bits & 0x00800000) t = U256{}; // negative compact -> invalid
    return t;
}

// ---------------- header hashing with midstate ----------------
struct HeaderJob {
    uint32_t mid[8];       // state after compressing header bytes 0..63
    uint8_t tail[16];      // header bytes 64..79 (nonce at 12..15, little-endian)
    CompressFn compress;
};

HeaderJob prepare(const uint8_t header[80], CompressFn c) {
    HeaderJob j;
    std::memcpy(j.mid, IV, sizeof(IV));
    c(j.mid, header);
    std::memcpy(j.tail, header + 64, 16);
    j.compress = c;
    return j;
}

inline void sha256d_nonce(const HeaderJob& j, uint32_t nonce, uint8_t out[32]) {
    uint8_t blk[64];
    std::memcpy(blk, j.tail, 16);
    blk[12] = uint8_t(nonce); blk[13] = uint8_t(nonce >> 8); blk[14] = uint8_t(nonce >> 16); blk[15] = uint8_t(nonce >> 24);
    blk[16] = 0x80;
    std::memset(blk + 17, 0, 64 - 17);
    store_be32(blk + 60, 80 * 8);
    uint32_t st[8];
    std::memcpy(st, j.mid, sizeof(st));
    j.compress(st, blk);
    uint8_t first[64];
    for (int i = 0; i < 8; ++i) store_be32(first + 4 * i, st[i]);
    first[32] = 0x80;
    std::memset(first + 33, 0, 64 - 33);
    store_be32(first + 60, 32 * 8);
    uint32_t st2[8];
    std::memcpy(st2, IV, sizeof(IV));
    j.compress(st2, first);
    for (int i = 0; i < 8; ++i) store_be32(out + 4 * i, st2[i]);
}

std::string display_hash(const uint8_t d[32]) {
    static const char* H = "0123456789abcdef";
    std::string s;
    for (int i = 31; i >= 0; --i) { s += H[d[i] >> 4]; s += H[d[i] & 15]; }
    return s;
}

bool parse_hex(const std::string& s, std::vector<uint8_t>& out, size_t want) {
    if (s.size() != want * 2) return false;
    out.resize(want);
    for (size_t i = 0; i < want; ++i) {
        auto nib = [](char c) -> int {
            if (c >= '0' && c <= '9') return c - '0';
            if (c >= 'a' && c <= 'f') return c - 'a' + 10;
            if (c >= 'A' && c <= 'F') return c - 'A' + 10;
            return -1;
        };
        int hi = nib(s[2 * i]), lo = nib(s[2 * i + 1]);
        if (hi < 0 || lo < 0) return false;
        out[i] = uint8_t(hi * 16 + lo);
    }
    return true;
}

[[noreturn]] void die(const std::string& msg) {
    std::fprintf(stderr, "code256_hasher: %s\n", msg.c_str());
    std::exit(2);
}

} // namespace

int main(int argc, char** argv) {
    std::string header_hex, target_hex, bits_hex;
    uint64_t start_nonce = 0, max_nonces = (1ULL << 32);
    unsigned threads = std::max(1u, std::thread::hardware_concurrency());
    bool bench = false, scalar = false, hash_only = false;
    double seconds = 3.0;
    for (int i = 1; i < argc; ++i) {
        std::string a = argv[i];
        auto next = [&]() -> std::string { if (i + 1 >= argc) die("missing value for " + a); return argv[++i]; };
        if (a == "--header") header_hex = next();
        else if (a == "--target") target_hex = next();
        else if (a == "--bits") bits_hex = next();
        else if (a == "--start-nonce") start_nonce = std::strtoull(next().c_str(), nullptr, 0);
        else if (a == "--max-nonces") max_nonces = std::strtoull(next().c_str(), nullptr, 0);
        else if (a == "--threads") threads = std::max(1, std::atoi(next().c_str()));
        else if (a == "--bench") bench = true;
        else if (a == "--seconds") seconds = std::atof(next().c_str());
        else if (a == "--scalar") scalar = true;
        else if (a == "--hash-only") hash_only = true; // print SHA-256d of header with its own nonce
        else if (a == "--help" || a == "-h") {
            std::printf("usage: code256_hasher --header <160 hex> (--target <64 hex>|--bits <8 hex>) [--start-nonce N] [--max-nonces N] [--threads T] [--scalar]\n"
                        "       code256_hasher --bench [--threads T] [--seconds S] [--scalar]\n");
            return 0;
        } else die("unknown argument " + a);
    }
    CompressFn compress = pick(scalar);
    const char* backend = (compress == &compress_scalar) ? "scalar" : "sha-ni";
    threads = std::min<unsigned>(threads, 1024);

    if (bench && header_hex.empty()) {
        // fixed pseudo header for benchmarking (impossible target so nothing stops early)
        header_hex = std::string(160, '0');
        for (size_t i = 0; i < 160; ++i) header_hex[i] = "0123456789abcdef"[(i * 7 + 3) & 15];
    }
    std::vector<uint8_t> header;
    if (!parse_hex(header_hex, header, 80)) die("--header must be 80 bytes (160 hex chars)");
    HeaderJob job = prepare(header.data(), compress);

    if (hash_only) {
        uint32_t n = uint32_t(header[76]) | (uint32_t(header[77]) << 8) | (uint32_t(header[78]) << 16) | (uint32_t(header[79]) << 24);
        uint8_t d[32];
        sha256d_nonce(job, n, d);
        std::printf("{\"hash\": \"%s\", \"backend\": \"%s\"}\n", display_hash(d).c_str(), backend);
        return 0;
    }

    U256 target;
    if (bench) {
        target = U256{}; // never satisfied
    } else if (!target_hex.empty()) {
        std::vector<uint8_t> t;
        if (!parse_hex(target_hex, t, 32)) die("--target must be 32 bytes (64 hex chars), big-endian display order");
        for (int i = 0; i < 8; ++i) {
            const uint8_t* p = t.data() + 28 - 4 * i;
            target.w[i] = (uint32_t(p[0]) << 24) | (uint32_t(p[1]) << 16) | (uint32_t(p[2]) << 8) | uint32_t(p[3]);
        }
    } else if (!bits_hex.empty()) {
        std::vector<uint8_t> b;
        if (!parse_hex(bits_hex, b, 4)) die("--bits must be 4 bytes (8 hex chars)");
        target = target_from_bits(load_be32(b.data()));
    } else die("need --target or --bits (or --bench)");

    if (start_nonce > 0xffffffffULL) die("--start-nonce out of range");
    max_nonces = std::min<uint64_t>(max_nonces, (1ULL << 32));
    if (bench) max_nonces = (1ULL << 32) * 1024; // effectively unbounded; stopped by time

    std::atomic<bool> found{false}, stop{false};
    std::atomic<uint32_t> found_nonce{0};
    std::atomic<uint64_t> total{0};
    std::vector<std::thread> pool;
    auto t0 = std::chrono::steady_clock::now();
    std::atomic<bool> time_up{false};

    // nonce space is split into contiguous chunks per thread, wrapping mod 2^32
    uint64_t per = (max_nonces + threads - 1) / threads;
    for (unsigned t = 0; t < threads; ++t) {
        uint64_t begin = uint64_t(t) * per;
        uint64_t end = std::min<uint64_t>(max_nonces, begin + per);
        if (begin >= end) break;
        pool.emplace_back([&, begin, end]() {
            uint8_t d[32];
            uint64_t local = 0;
            uint64_t i = begin;
            for (; i < end; ++i) {
                if ((local & 0x3fff) == 0 && (stop.load(std::memory_order_relaxed) || time_up.load(std::memory_order_relaxed))) break;
                uint32_t nonce = uint32_t((start_nonce + i) & 0xffffffffULL);
                sha256d_nonce(job, nonce, d);
                ++local;
                if (leq(digest_to_le(d), target)) {
                    bool expected = false;
                    if (found.compare_exchange_strong(expected, true)) found_nonce.store(nonce);
                    stop.store(true);
                    break;
                }
            }
            total.fetch_add(local);
        });
    }
    std::thread timer;
    if (bench) {
        timer = std::thread([&]() {
            std::this_thread::sleep_for(std::chrono::duration<double>(seconds));
            time_up.store(true);
        });
    }
    for (auto& th : pool) th.join();
    if (timer.joinable()) timer.join();
    double elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
    uint64_t hashes = total.load();
    double mhs = elapsed > 0 ? double(hashes) / elapsed / 1e6 : 0.0;

    if (found.load()) {
        uint8_t d[32];
        sha256d_nonce(job, found_nonce.load(), d);
        std::printf("{\"found\": true, \"nonce\": %u, \"hash\": \"%s\", \"hashes\": %llu, \"elapsed_sec\": %.6f, \"mh_per_sec\": %.3f, \"threads\": %u, \"backend\": \"%s\"}\n",
                    found_nonce.load(), display_hash(d).c_str(), (unsigned long long)hashes, elapsed, mhs, threads, backend);
        return 0;
    }
    std::printf("{\"found\": false, \"nonce\": null, \"hash\": null, \"hashes\": %llu, \"elapsed_sec\": %.6f, \"mh_per_sec\": %.3f, \"threads\": %u, \"backend\": \"%s\"%s}\n",
                (unsigned long long)hashes, elapsed, mhs, threads, backend, bench ? ", \"bench\": true" : "");
    return bench ? 0 : 1;
}
