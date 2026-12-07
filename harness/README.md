# Host contention harness (`hcs`)

Measurement harness for the host contention study (see [../README.md](../README.md)).
It reproduces the C2M/P2M contention experiments of Vuppalapati et al., SIGCOMM'24
([paper](https://doi.org/10.1145/3651890.3672271), [code](https://github.com/host-architecture/understanding-the-host-network)) in a way that runs on Intel, AMD and ARM
servers, adds network P2M (TCP, RDMA) with NIC drop counters and a latency probe, and can
sweep P2M intensity so chips are compared at equal P2M share of memory bandwidth.

Node side: Python 3 standard library only, run as root (perf uncore events, raw NVMe access,
MSRs and numactl binding need it). Laptop side: `hcs remote` drives both nodes over ssh;
plotting needs matplotlib (`python3 -m venv .venv && .venv/bin/pip install matplotlib`).

For the step-by-step session procedure see [RUNBOOK.md](RUNBOOK.md).

## Layout

| Path | What it is |
|---|---|
| `c2m/` | `c2m`, a portable STREAM* replacement (read / readwrite / write / ntwrite; AVX-512, AVX2, NEON or scalar) |
| `hcs/` | the harness: `probe`, `knobs`, `run`, `queue`, `reparse`, `check-counters`, `analyze`, `remote` |
| `configs/counters/` | perf presets per CPU family (verified: `intel-icx-spr`, `amd-zen2-zen3`, `amd-zen4`, `arm-xgene` core events, `generic`; not yet: `intel-skx-clx`) |
| `configs/experiments/` | experiment specs (below) |
| `configs/platforms/` | one config per machine; `example.json` documents every field |
| `configs/queues/` | unattended per-node experiment queues for `hcs queue` |
| `sessions/` | one file per CloudLab reservation for `hcs remote` (nodes, knobs, pull end time) |
| `cloudlab/profile.py` | CloudLab profile: N bare-metal nodes of one type on a 10.10.1.x link |
| `scripts/setup_node.sh` | installs dependencies and builds `c2m` (dry run unless `--yes`) |
| `scripts/setup_gapbs.sh` | builds GAPBS `pr` into `apps/` and writes the paper's `-u 25` graph (dry run unless `--yes`; ~20 GB RAM, gitignored, not pushed) |
| `scripts/setup_node_ssh.sh` | lets node0 ssh to node1 without your laptop (for overnight network runs) |
| `scripts/pull_results.sh` | laptop side: pulls results from the nodes until their queues finish |
| `scripts/compare.py` | cross-platform analysis: slowdown vs cores, vs memory load, vs P2M share |
| `scripts/plot.py` | per-run figure in the paper's Fig. 3 layout |
| `RUNBOOK.md` | per-session procedure, troubleshooting, session log |

### Experiment specs

| Spec | Purpose |
|---|---|
| `pilot`, `pilot-quadrants`, `pilot-network` | short checks: counters, storage quadrants, TCP/RDMA/probe |
| `pilot-sweep` | short check of the sweep features (rate limits, DDIO bypass, combined sources) |
| `quadrants-storage`, `quadrants-storage-wide` | the paper's four quadrants with NVMe P2M, 1-6 / up to 24 C2M cores |
| `quadrants-rdma`, `tcp-receive` | network P2M (RDMA quadrants; TCP receive + sockperf probe) |
| `quadrants-rdma-m400`, `quadrants-rdma-m400-4k`, `tcp-receive-m400` | ARM m400 versions (4 C2M cores, 10G) |
| `sweep-storage`, `sweep-rdma`, `sweep-rdma-lite`, `sweep-p2m-max` | P2M intensity sweeps (see below) |

## Workflow

The normal way is laptop-driven: `python3 -m hcs remote sessions/<plat>.json <step>` with steps
`bootstrap`, `prep`, `pilot`, `launch`, `watch`, `status` (each prints its plan and needs
`--yes` to act). The steps wrap the node-side commands below; [RUNBOOK.md](RUNBOOK.md) has
the full sequence including review checkpoints and drive preconditioning.

Node-side commands, from `~/host_contention_study/harness`:

```bash
scripts/setup_node.sh --yes                                         # install + build c2m
sudo python3 -m hcs probe --perf-list --name NAME --out configs/platforms/NAME.json   # then review it
sudo python3 -m hcs knobs show  --platform configs/platforms/NAME.json
sudo python3 -m hcs knobs apply --platform configs/platforms/NAME.json --set governor=performance --set boost=off --set prefetch=off --set nic_irqs=p2m --yes
sudo python3 -m hcs run   configs/experiments/SPEC.json --platform configs/platforms/NAME.json         # plan only
sudo python3 -m hcs run   configs/experiments/SPEC.json --platform configs/platforms/NAME.json --yes   # execute
sudo python3 -m hcs queue configs/queues/QUEUE.json --yes                                             # unattended
python3 -m hcs check-counters results/<dir>      # counter memory GB/s vs app throughput (~1.0 = preset OK)
python3 -m hcs analyze results/<dir>             # summary.csv / summary.json
python3 -m hcs reparse results/<dir> [--preset configs/counters/X.json]   # rebuild results from logs
sudo python3 -m hcs knobs restore --platform configs/platforms/NAME.json --yes
```

Interrupted runs resume with `hcs run ... --resume results/<dir> --yes` (finished runs are
skipped; add `--redo-failed` to repeat failed ones). `--ignore-expect` turns knob mismatches
into warnings (needed where a knob has no control, e.g. AMD nodes without a cpufreq driver).

Laptop-side analysis (`.venv/bin/python` for matplotlib):

```bash
.venv/bin/python scripts/compare.py "Intel ICX=results/.../dir" "AMD=results/.../dir" ...   # -> results/compare/
.venv/bin/python scripts/plot.py results/<dir> --out <existing dir> --ylim 0.9,1.3 --title "..."
```

## What a run does

For each scenario (a C2M load paired with a P2M load) and each C2M core count, the harness
runs the C2M load alone, the P2M load alone, and both together, so that
`degradation (slowdown) = isolated throughput / colocated throughput` as in the paper. Runs
are repeated and shuffled. Every run shares one timeline:

```
t=0          start C2M (one c2m process per core) and P2M (fio / iperf3 / perftest)
t=W          measurement starts for all loads; NIC counters snapshotted
t=W+settle   perf counter groups run back to back, slot_s seconds each
t=W+M        measurement ends; NIC counters snapshotted
t=W+M+C      C2M cooldown ends, everything stopped
```

Each results directory holds `spec.json`, `platform.json`, `counter_preset.json`,
`system.json` (CPU, NUMA, NVMe, NIC, tunables, knob state, tool versions and the harness git
commit) and one folder per run with all raw logs, `perf-*.csv`, `counters.json` and a parsed
`result.json`. `hcs reparse` rebuilds every `result.json` from those logs; by default it uses
the saved `counter_preset.json`, or `--preset` to apply a corrected formula.

## Load mapping (memory's point of view, as in the paper)

| Paper name | Spec | Storage | TCP | RDMA |
|---|---|---|---|---|
| C2M-Read | `c2m.workload: read` | | | |
| C2M-ReadWrite | `c2m.workload: readwrite` | | | |
| C2M app (paper Sec. 2.1) | `c2m.workload: gapbs-pr` | | | |
| P2M-Write | `p2m.mem_op: write` | fio sequential read | DUT receives | remote `ib_write_bw` into DUT |
| P2M-Read | `p2m.mem_op: read` | fio sequential **write (destroys device data)** | DUT sends (`iperf3 -R`) | remote `ib_read_bw` from DUT |

Quadrants: Q1 = C2M-Read + P2M-Write, Q2 = C2M-Read + P2M-Read, Q3 = C2M-ReadWrite + P2M-Write,
Q4 = C2M-ReadWrite + P2M-Read.

Notes: the baseline repo's fio wrapper uses `randread`/`randwrite` with 8 MB blocks even
though the paper says sequential; set `"pattern": "rand"` on a P2M spec to match the code.
Blank drives return zeros on reads, which inflates P2M-Write; precondition drives with one
full write first (RUNBOOK), as the baseline's `reset_ssds.sh` does.

## Sweeping P2M intensity (fair cross-chip comparisons)

Chips differ in how large a share of memory bandwidth their devices can drive, which changes
slowdowns more than the chip does. The sweep specs vary P2M intensity so results can be
compared at equal **P2M share** (P2M-alone GB/s / the chip's peak memory GB/s):

| Spec | P2M source | Levels |
|---|---|---|
| `sweep-storage` | local NVMe | 1, 2, 3, 4, 6, 8 drives (levels beyond the platform's drives are dropped) |
| `sweep-rdma` | RDMA, 2 MB messages, 16 QPs/stream, a buffer per QP (beats DDIO) | 25 / 50 / 75 Gb/s and unlimited |
| `sweep-rdma-lite` | same, trimmed for short windows | 25 / 50 Gb/s and unlimited; 1, 8, 16 C2M cores |
| `sweep-p2m-max` | all drives + RDMA at once | one level, full C2M core range |
| `pilot-sweep` | all of the above, briefly | checks rate limits, DDIO bypass, combined sources |
| `sweep-p2m-max-fine` | as `sweep-p2m-max` | adds 10 / 14 / 20 C2M cores (AMD red-regime transition) |
| `gapbs-p2m`, `pilot-gapbs` | GAPBS PageRank vs storage only / all drives + RDMA, each direction | one level each |

`gapbs-pr` (`c2m/gapbs_run.py`) runs one multi-threaded PageRank process over the run's C2M cores on the
paper's graph, back to back for W+M+C, and counts iterations finishing inside [W, W+M]. Its C2M
"MBps" column holds MTEPS (iterations/s x edges), so isolated / colocated is the paper's
execution-time slowdown; `check-counters` skips these runs.

Spec features they use (all optional; older specs are unchanged):

- `"p2m": [{...}, {...}]` runs several P2M sources together (different kinds, e.g. storage + RDMA);
  results report the total and each source.
- `"p2m_levels": [{"label": "d2", "set": {"devices": 2}}, ...]` expands a scenario into
  `<id>-<label>` scenarios (`set` merges into the source, or into every source of a list;
  `"p2m": ...` in a level replaces it). Summaries gain `quadrant` and `level` columns.
- Storage: `devices` (first N of `nvme_devices`), `rate_MBps` (total, split over devices).
- RDMA: `rate_gbps` (total over streams, perftest SW rate limiter), `mr_per_qp`, `extra_args`;
  platform `nic.ib_port` / `nic.gid_index` (and `remote.ib_port`) for multi-port NICs.

`scripts/compare.py` plots `share/<platform>` (slowdown vs P2M share, a line per core count) and
`share/c2m_vs_share` (all platforms plus the paper's Fig. 3 points, read off by eye).

Queues: steps are `{"spec": ...}`, `{"wait_for_remote_queue": NAME}` (peer node, over ssh) or
`{"wait_for_local_queue": NAME}` (another queue on the same node, to append work behind a
running queue). Progress goes to `results/queue-<name>.status.json`, which the laptop pull watches.

## Safety

- `run`, `queue`, `knobs apply`, `knobs restore`, `setup_node.sh` and the `hcs remote` steps
  that change anything (`bootstrap`, `prep`, `pilot`, `launch`) do nothing without `--yes`;
  `watch` and `status` only read.
- P2M-Read on storage refuses any device not listed in `raw_write_ok_devices`, and any
  device that is mounted, used as swap, or has a holder (LVM, RAID).
- The harness kills only processes it started (the baseline used `pkill -9 -f stream`).
- `run` checks the spec's `expect_system` knobs and stops on a mismatch (`--ignore-expect`
  turns that into a warning).

## Platform notes (what we learned on CloudLab)

- **Intel Ice Lake (sm110p; sm220u has the same CPU but is untested):** all knobs work (governor, `no_turbo`, prefetch MSR 0x1a4).
  DDIO cannot be disabled on Ice Lake (as the paper notes); small RDMA buffers stay in the LLC,
  so `quadrants-rdma` Q1/Q3 show no DRAM traffic. `sweep-rdma` uses large per-QP buffers instead.
- **AMD Zen 4 (r6615):** BIOS is NPS4 (4 NUMA nodes, 3 channels each). `mem_numa_node: "all"`
  interleaves over the socket; a single node gives a 3-channel memory system that saturates.
  No cpufreq driver (no `_CPC`): boost is controlled through HWCR (`boost_msr`), the governor
  cannot be, so runs need `--ignore-expect`. Prefetch MSR 0xc0000108 = 0x2f is not in AMD's
  public docs but measurably works. Only one NVMe per node is free (the other is the boot disk,
  and which one differs per node).
- **AMD Zen 2 (c6525-25g):** used for the pipeline test; preset verified, SATA only.
- **ARM X-Gene (m400):** Ubuntu 22.04 ARM image; no memory-controller PMU (no `xgene_pmu`),
  no cpufreq/boost/prefetch control; only the boot flash drive, so network P2M only. The
  experiment link is port 2 of a shared dual-port ConnectX-3 (`ib_port` 2, `gid_index` 3).
  10G TCP receive is CPU-bound on these cores, and sockperf 3.7 aborts in ping-pong mode.
- AMD exposes no equivalents of Intel's IIO/CHA occupancy counters: C2M domain latency comes
  from MAB occupancy (`amd-zen4`), P2M domain latency is not measurable.
