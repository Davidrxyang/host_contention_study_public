# Host Network Contention Across Processor Architectures

[![Data DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.24958161.svg)](https://doi.org/10.5281/zenodo.24958161)

Code for a measurement study that repeats the host network contention experiments of
Vuppalapati et al., *Understanding the Host Network* (ACM SIGCOMM 2024,
[paper](https://doi.org/10.1145/3651890.3672271),
[code](https://github.com/host-architecture/understanding-the-host-network)) on Intel,
AMD, and ARM servers. The original study measured Intel servers only.

CPU-to-memory (C2M) traffic from cores and peripheral-to-memory (P2M) traffic from NICs and
NVMe drives share a server's memory. We measure how much each slows the other on six
platforms from three vendors, all on [CloudLab](https://www.cloudlab.us) bare-metal nodes.

## Main findings

- **The blue regime holds on every platform.** CPU throughput drops by 1.03–1.45×
  while device throughput is unaffected.
- **P2M DRAM share predicts CPU slowdown across Intel and AMD.** The share of memory
  bandwidth that devices use, not the device rate, sets the slowdown
  (slowdown ≈ 1.00 + 1.06 × share, R² = 0.91). Memory channels, interleaving and cache
  injection (DDIO) matter because they change this share.
- **On AMD, CPU write traffic can halve device throughput.** Once C2M-ReadWrite traffic
  alone saturates a 3-channel NUMA node, P2M throughput drops by 2.0–2.2× and the NIC
  drops packets. On Intel, device throughput drops gradually and only with storage writes
  to memory.

## Platforms

| CloudLab node | CPU | Memory | Cache injection |
|---|---|---|---|
| sm110p, sm220u | Intel Xeon Silver 4314 (Ice Lake) | 8 × DDR4-2666 | DDIO |
| m510 | Intel Xeon D-1548 (Broadwell-DE) | 2 × DDR4-2400 | DDIO |
| r6615 | AMD EPYC 9354P (Zen 4), 3-channel node and socket-wide | 3 or 12 × DDR5-4800 | none |
| m400 | APM X-Gene 1 (ARM) | DDR3-1600 | none |

## Repository layout

| Path | Contents |
|---|---|
| `harness/hcs/` | `hcs`, the measurement harness: `probe`, `knobs`, `run`, `queue`, `reparse`, `check-counters`, `analyze`, `remote` |
| `harness/c2m/` | `c2m`, a portable STREAM-style C2M traffic generator (AVX-512, AVX2, NEON, scalar) |
| `harness/configs/` | perf counter presets per CPU family, experiment specs, platform configs, queues |
| `harness/cloudlab/profile.py` | CloudLab profile for a pair of bare-metal nodes |
| `harness/scripts/` | node setup, result pulling, analysis and figure scripts |
| `harness/sessions/example.json` | template for `hcs remote` sessions |

[harness/README.md](harness/README.md) documents the harness and its configuration
files, and [harness/RUNBOOK.md](harness/RUNBOOK.md) gives the step-by-step procedure
for a CloudLab session.

## Running experiments

The harness needs Python 3 (standard library only) on the nodes and root access for
perf uncore counters, MSRs, raw NVMe access and `numactl`.

1. Instantiate `harness/cloudlab/profile.py` on CloudLab with two nodes of one type.
2. Copy `harness/sessions/example.json`, fill in your user name and node hosts, and
   fill `<user>` and `<project>` in the platform and queue configs you plan to use.
3. From `harness/`, follow [RUNBOOK.md](harness/RUNBOOK.md). For example:
   ```
   python3 -m hcs remote sessions/<yours>.json bootstrap --yes   # copy code, set up and probe nodes
   python3 -m hcs remote sessions/<yours>.json prep --yes        # apply knobs, dry-run the queues
   python3 -m hcs remote sessions/<yours>.json pilot --yes       # short run to check counters
   python3 -m hcs remote sessions/<yours>.json launch --yes      # start the queues in tmux
   python3 -m hcs remote sessions/<yours>.json status
   ```
   Every command prints its plan and acts only with `--yes`.

## Data and figures

Raw results for all 3,113 runs and the verified summary numbers
(`results/compare-1204/numbers.md`, `share.csv`) are on
Zenodo: **DOI: [10.5281/zenodo.24958161](https://doi.org/10.5281/zenodo.24958161)**.
The archive is 120 MB compressed and about 1.1 GB extracted.

To regenerate the figures (requires matplotlib), download
`host_contention_results.tar.gz` from the record, then from the repository root:

```
tar -xzf host_contention_results.tar.gz -C harness/    # creates harness/results/
cd harness && python3 scripts/paper_figures.py
```

Figures are written to `harness/figures/`.

## License

Apache License 2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE). The C2M generator and
the Cascade Lake counter encodings are derived from the
[SIGCOMM'24 artifact](https://github.com/host-architecture/understanding-the-host-network).
