/*
 * c2m: compute-to-memory (C2M) traffic generator.
 *
 * Portable re-implementation of the STREAM* workloads from Vuppalapati et al.
 * (SIGCOMM'24, stream/stream.c in https://github.com/host-architecture/understanding-the-host-network). One process drives one
 * core; the harness pins it with numactl and binds its memory to a NUMA node.
 *
 * Workloads (all touch every 64-byte cache line of the buffer once per pass):
 *   read       one 64B load per line           -> 100% memory reads   (C2M-Read)
 *   readwrite  load + store per line           -> ~50/50 rd/wr memory (C2M-ReadWrite)
 *   write      regular store per line          -> RFO read + writeback
 *   ntwrite    non-temporal store per line     -> 100% memory writes  (x86 only)
 *
 * Byte accounting matches STREAM*: read/write/ntwrite count buf_size bytes per
 * pass, readwrite counts 2 * buf_size.
 *
 * Vector width is chosen at compile time (see Makefile): AVX-512 (one 64B op
 * per line), AVX2 (two 32B ops), NEON (four 16B ops) or scalar (eight 8B ops).
 * The selected ISA is reported in the output so results can be compared fairly.
 *
 * Output: optional per-interval lines on stderr, and a final single-line JSON
 * object on stdout prefixed with "RESULT ".
 */
#define _GNU_SOURCE
#include <errno.h>
#include <getopt.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#if defined(__x86_64__)
#include <immintrin.h>
#elif defined(__aarch64__)
#include <arm_neon.h>
#endif

#ifndef MAP_HUGE_SHIFT
#define MAP_HUGE_SHIFT 26
#endif
#ifndef MAP_HUGE_1GB
#define MAP_HUGE_1GB (30 << MAP_HUGE_SHIFT)
#endif
#ifndef MAP_HUGE_2MB
#define MAP_HUGE_2MB (21 << MAP_HUGE_SHIFT)
#endif

#define LINE 64
/* Time is checked after every chunk so short durations stay accurate. */
#define CHUNK_BYTES (4UL << 20)

#if defined(__AVX512F__) && !defined(C2M_FORCE_AVX2) && !defined(C2M_FORCE_SCALAR)
#define ISA "avx512"
#elif defined(__AVX2__) && !defined(C2M_FORCE_SCALAR)
#define ISA "avx2"
#elif defined(__aarch64__) && !defined(C2M_FORCE_SCALAR)
#define ISA "neon"
#else
#define ISA "scalar"
#endif

enum workload { W_READ, W_READWRITE, W_WRITE, W_NTWRITE };
enum pattern { P_SEQ, P_RAND };

static const char *workload_names[] = {"read", "readwrite", "write", "ntwrite"};

static double now_s(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec + ts.tv_nsec * 1e-9;
}

/* Sink for loaded data so the compiler cannot drop the loads. */
static volatile uint64_t g_sink;

/* ---- per-line kernels ---------------------------------------------------- */

static inline void line_write(char *p)
{
#if defined(__AVX512F__) && !defined(C2M_FORCE_AVX2) && !defined(C2M_FORCE_SCALAR)
	_mm512_store_si512((void *)p, _mm512_set1_epi64(0x07CB07D207CB07D2LL));
#elif defined(__AVX2__) && !defined(C2M_FORCE_SCALAR)
	__m256i v = _mm256_set1_epi64x(0x07CB07D207CB07D2LL);
	_mm256_store_si256((__m256i *)p, v);
	_mm256_store_si256((__m256i *)(p + 32), v);
#elif defined(__aarch64__) && !defined(C2M_FORCE_SCALAR)
	uint64x2_t v = vdupq_n_u64(0x07CB07D207CB07D2ULL);
	vst1q_u64((uint64_t *)p, v);
	vst1q_u64((uint64_t *)(p + 16), v);
	vst1q_u64((uint64_t *)(p + 32), v);
	vst1q_u64((uint64_t *)(p + 48), v);
#else
	uint64_t *q = (uint64_t *)p;
	for (int i = 0; i < 8; i++)
		q[i] = 0x07CB07D207CB07D2ULL;
#endif
}

static inline void line_readwrite(char *p)
{
#if defined(__AVX512F__) && !defined(C2M_FORCE_AVX2) && !defined(C2M_FORCE_SCALAR)
	__m512i v = _mm512_load_si512((const void *)p);
	_mm512_store_si512((void *)p, _mm512_add_epi32(v, _mm512_set1_epi32(1995)));
#elif defined(__AVX2__) && !defined(C2M_FORCE_SCALAR)
	__m256i inc = _mm256_set1_epi32(1995);
	__m256i v0 = _mm256_load_si256((const __m256i *)p);
	__m256i v1 = _mm256_load_si256((const __m256i *)(p + 32));
	_mm256_store_si256((__m256i *)p, _mm256_add_epi32(v0, inc));
	_mm256_store_si256((__m256i *)(p + 32), _mm256_add_epi32(v1, inc));
#elif defined(__aarch64__) && !defined(C2M_FORCE_SCALAR)
	uint32x4_t inc = vdupq_n_u32(1995);
	for (int i = 0; i < 4; i++) {
		uint32x4_t v = vld1q_u32((const uint32_t *)(p + 16 * i));
		vst1q_u32((uint32_t *)(p + 16 * i), vaddq_u32(v, inc));
	}
#else
	uint64_t *q = (uint64_t *)p;
	for (int i = 0; i < 8; i++)
		q[i] += 1995;
#endif
}

static inline void line_ntwrite(char *p)
{
#if defined(__AVX512F__) && !defined(C2M_FORCE_AVX2) && !defined(C2M_FORCE_SCALAR)
	_mm512_stream_si512((void *)p, _mm512_set1_epi64(0x07CB07D207CB07D2LL));
#elif defined(__AVX2__) && !defined(C2M_FORCE_SCALAR)
	__m256i v = _mm256_set1_epi64x(0x07CB07D207CB07D2LL);
	_mm256_stream_si256((__m256i *)p, v);
	_mm256_stream_si256((__m256i *)(p + 32), v);
#else
	(void)p;
#endif
}

/* ---- passes over a range of lines ---------------------------------------- */

static uint64_t xorshift64(uint64_t *s)
{
	uint64_t x = *s;
	x ^= x << 13;
	x ^= x >> 7;
	x ^= x << 17;
	*s = x;
	return x;
}

/*
 * Read kernel: full-width loads folded into a vector accumulator (as in
 * STREAM*), so the compiler cannot narrow or drop any load.
 */
static uint64_t read_lines(const char *buf, enum pattern pat, uint64_t first, uint64_t nlines,
			   uint64_t mask, uint64_t *rng)
{
#define NEXT_LINE() (buf + ((pat == P_SEQ) ? first + i : (xorshift64(rng) & mask)) * LINE)
#if defined(__AVX512F__) && !defined(C2M_FORCE_AVX2) && !defined(C2M_FORCE_SCALAR)
	__m512i s = _mm512_setzero_si512();
	for (uint64_t i = 0; i < nlines; i++)
		s = _mm512_add_epi64(s, _mm512_load_si512((const void *)NEXT_LINE()));
	return (uint64_t)_mm512_reduce_add_epi64(s);
#elif defined(__AVX2__) && !defined(C2M_FORCE_SCALAR)
	__m256i s = _mm256_setzero_si256();
	for (uint64_t i = 0; i < nlines; i++) {
		const char *p = NEXT_LINE();
		s = _mm256_add_epi64(s, _mm256_load_si256((const __m256i *)p));
		s = _mm256_add_epi64(s, _mm256_load_si256((const __m256i *)(p + 32)));
	}
	uint64_t o[4];
	_mm256_storeu_si256((__m256i *)o, s);
	return o[0] + o[1] + o[2] + o[3];
#elif defined(__aarch64__) && !defined(C2M_FORCE_SCALAR)
	uint64x2_t s = vdupq_n_u64(0);
	for (uint64_t i = 0; i < nlines; i++) {
		const uint64_t *p = (const uint64_t *)NEXT_LINE();
		s = vaddq_u64(s, vaddq_u64(vaddq_u64(vld1q_u64(p), vld1q_u64(p + 2)),
					   vaddq_u64(vld1q_u64(p + 4), vld1q_u64(p + 6))));
	}
	return vgetq_lane_u64(s, 0) + vgetq_lane_u64(s, 1);
#else
	uint64_t s = 0;
	for (uint64_t i = 0; i < nlines; i++) {
		const volatile uint64_t *q = (const volatile uint64_t *)NEXT_LINE();
		s += q[0] + q[1] + q[2] + q[3] + q[4] + q[5] + q[6] + q[7];
	}
	return s;
#endif
#undef NEXT_LINE
}

/*
 * Process `nlines` lines. Sequential pattern walks [first, first + nlines);
 * random pattern picks lines uniformly from the whole buffer (power-of-two
 * line count is enforced in main).
 */
static void run_chunk(enum workload w, enum pattern pat, char *buf, uint64_t first,
		      uint64_t nlines, uint64_t total_lines, uint64_t *rng, uint64_t *acc)
{
	uint64_t mask = total_lines - 1;
	if (w == W_READ) {
		*acc += read_lines(buf, pat, first, nlines, mask, rng);
		return;
	}
	for (uint64_t i = 0; i < nlines; i++) {
		uint64_t idx = (pat == P_SEQ) ? first + i : (xorshift64(rng) & mask);
		char *p = buf + idx * LINE;
		switch (w) {
		case W_READ: break;
		case W_READWRITE: line_readwrite(p); break;
		case W_WRITE: line_write(p); break;
		case W_NTWRITE: line_ntwrite(p); break;
		}
	}
}

/* ---- main ---------------------------------------------------------------- */

static void usage(const char *prog)
{
	fprintf(stderr,
		"usage: %s -w read|readwrite|write|ntwrite [options]\n"
		"  -w WORKLOAD   access type (required)\n"
		"  -p seq|rand   access pattern (default seq)\n"
		"  -s BYTES      buffer size, accepts K/M/G suffix (default 1G)\n"
		"  -W SECONDS    warmup before measuring (default 0)\n"
		"  -d SECONDS    measured duration (default 10)\n"
		"  -C SECONDS    cooldown after measuring, load keeps running (default 0)\n"
		"  -i SECONDS    print per-interval throughput to stderr (default off)\n"
		"  -H 2M|1G      back buffer with explicit hugepages (default: regular pages)\n",
		prog);
}

static uint64_t parse_size(const char *s)
{
	char *end;
	double v = strtod(s, &end);
	switch (*end) {
	case 'k': case 'K': v *= 1024.0; break;
	case 'm': case 'M': v *= 1024.0 * 1024; break;
	case 'g': case 'G': v *= 1024.0 * 1024 * 1024; break;
	case '\0': break;
	default: return 0;
	}
	return (uint64_t)v;
}

int main(int argc, char **argv)
{
	enum workload w = W_READ;
	int have_w = 0;
	enum pattern pat = P_SEQ;
	uint64_t size = 1UL << 30;
	double warmup = 0, duration = 10, cooldown = 0, interval = 0;
	const char *huge = NULL;
	int opt;

	while ((opt = getopt(argc, argv, "w:p:s:W:d:C:i:H:h")) != -1) {
		switch (opt) {
		case 'w':
			have_w = 1;
			if (!strcmp(optarg, "read")) w = W_READ;
			else if (!strcmp(optarg, "readwrite")) w = W_READWRITE;
			else if (!strcmp(optarg, "write")) w = W_WRITE;
			else if (!strcmp(optarg, "ntwrite")) w = W_NTWRITE;
			else { usage(argv[0]); return 2; }
			break;
		case 'p':
			if (!strcmp(optarg, "seq")) pat = P_SEQ;
			else if (!strcmp(optarg, "rand")) pat = P_RAND;
			else { usage(argv[0]); return 2; }
			break;
		case 's': size = parse_size(optarg); break;
		case 'W': warmup = atof(optarg); break;
		case 'd': duration = atof(optarg); break;
		case 'C': cooldown = atof(optarg); break;
		case 'i': interval = atof(optarg); break;
		case 'H': huge = optarg; break;
		default: usage(argv[0]); return 2;
		}
	}
	if (!have_w || size < CHUNK_BYTES || duration <= 0) {
		usage(argv[0]);
		return 2;
	}
	if (w == W_NTWRITE && (!strcmp(ISA, "neon") || !strcmp(ISA, "scalar"))) {
		fprintf(stderr, "ntwrite is only implemented for x86 (built ISA: %s)\n", ISA);
		return 2;
	}
	size -= size % CHUNK_BYTES;
	uint64_t total_lines = size / LINE;
	if (pat == P_RAND && (total_lines & (total_lines - 1))) {
		fprintf(stderr, "random pattern needs a power-of-two buffer size\n");
		return 2;
	}

	char *buf;
	if (huge) {
		int flags = MAP_PRIVATE | MAP_ANONYMOUS | MAP_HUGETLB;
		flags |= !strcmp(huge, "1G") ? MAP_HUGE_1GB : MAP_HUGE_2MB;
		buf = mmap(NULL, size, PROT_READ | PROT_WRITE, flags, -1, 0);
		if (buf == MAP_FAILED) {
			fprintf(stderr, "hugepage mmap failed: %s\n", strerror(errno));
			return 1;
		}
	} else if (posix_memalign((void **)&buf, 4096, size) != 0) {
		fprintf(stderr, "allocation of %lu bytes failed\n", (unsigned long)size);
		return 1;
	}
	/* First touch on the pinned core places pages on the bound NUMA node. */
	for (uint64_t off = 0; off < size; off += 4096)
		buf[off] = (char)off;

	uint64_t chunk_lines = CHUNK_BYTES / LINE;
	uint64_t rng = 0x9E3779B97F4A7C15ULL ^ (uint64_t)getpid();
	uint64_t acc = 0, pos = 0;
	double bytes_per_line = (w == W_READWRITE) ? 2.0 * LINE : LINE;

	/* Phase 0 = warmup, 1 = measure, 2 = cooldown. */
	int phase = warmup > 0 ? 0 : 1;
	double t_start = now_s();
	double t_phase = t_start, t_measure = 0, t_end_measure = 0;
	double t_ivl = t_start;
	uint64_t lines_measured = 0, lines_ivl = 0;

	for (;;) {
		run_chunk(w, pat, buf, pos, chunk_lines, total_lines, &rng, &acc);
		pos += chunk_lines;
		if (pos >= total_lines)
			pos = 0;

		if (phase == 1) {
			lines_measured += chunk_lines;
			lines_ivl += chunk_lines;
		}
		double t = now_s();
		if (phase == 0 && t - t_phase >= warmup) {
			phase = 1;
			t_phase = t_measure = t_ivl = t;
		} else if (phase == 1) {
			if (t_measure == 0)
				t_measure = t_phase;
			if (interval > 0 && t - t_ivl >= interval) {
				fprintf(stderr, "INTERVAL t=%.3f MBps=%.1f\n", t - t_measure,
					lines_ivl * bytes_per_line / (t - t_ivl) / 1e6);
				lines_ivl = 0;
				t_ivl = t;
			}
			if (t - t_phase >= duration) {
				t_end_measure = t;
				phase = 2;
				t_phase = t;
				if (cooldown <= 0)
					break;
			}
		} else if (phase == 2 && t - t_phase >= cooldown) {
			break;
		}
	}

	g_sink = acc;
	double secs = t_end_measure - t_measure;
	double bytes = lines_measured * bytes_per_line;
	printf("RESULT {\"workload\": \"%s\", \"pattern\": \"%s\", \"isa\": \"%s\", "
	       "\"buffer_bytes\": %lu, \"hugepages\": \"%s\", \"cpu\": %d, "
	       "\"seconds\": %.6f, \"bytes\": %.0f, \"lines\": %lu, \"MBps\": %.3f}\n",
	       workload_names[w], pat == P_SEQ ? "seq" : "rand", ISA, (unsigned long)size,
	       huge ? huge : "none", sched_getcpu(), secs, bytes, (unsigned long)lines_measured,
	       bytes / secs / 1e6);
	fflush(stdout);
	return 0;
}
