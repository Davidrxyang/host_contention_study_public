# Runbook: one CloudLab session, end to end

Everything is driven from the laptop with `python3 -m hcs remote sessions/<plat>.json <step>`,
run from `~/Desktop/Git/host_contention_study/harness`. Each step prints its plan; add `--yes`
to act. Queues run in tmux on the nodes, so the laptop can sleep or disconnect.

## 0. Before the session

- If `cloudlab/profile.py` changed since the last upload, re-upload it to the portal profile.
- Stage the session: `sessions/<plat>.json` (nodes, knobs, `until`, `pilot_spec`),
  `configs/queues/<plat>-node0.json` / `-node1.json` (steps, `deadline` with a UTC offset).
  `until` (laptop time, when the pull gives up) and `deadline` (no run starts that would end
  after it) both sit a little before the reservation ends.

## 1. Start the experiment

1. Portal: instantiate the profile with the reserved `hwtype` and `nodes=2`, Disk image `default`
   (picks Ubuntu 24.04 x86, or Ubuntu 22.04 ARM on m400).
2. Paste the node list to Claude; it fills the hostnames into the session file.
3. Laptop: `ssh-add ~/.ssh/id_rsa`, then `ssh <host> true` once per node to accept host keys.

## 2. Bootstrap, review, prep

```bash
python3 -m hcs remote sessions/<plat>.json bootstrap --yes 2>&1 | tee ~/bootstrap-<plat>.txt
```
Copies the repo (your working tree, committed or not) to both nodes, runs `setup_node.sh`,
`hcs probe --perf-list`, and records lsblk, memory speed, cpufreq driver, AMD prefetch MSR,
RoCE GIDs and counter PMUs. Probe outputs and generated platform configs land in
`results/<plat>/review/`. **Claude reviews them** and edits `configs/platforms/<plat>-node*.json`:

- NVMe: never the boot disk (which drive boots can differ between nodes of one type);
  `raw_write_ok_devices` only after confirming the drive is blank (`wipefs -n`, `blkid -p`).
- NIC: the 10.10.1.x interface, RDMA device, port / GID index on multi-port NICs.
- Cores and memory: the NUMA node of the devices (or `"all"` / a chosen node on AMD NPS4).
- Counters: preset, `counter_constants` (`core_hz`, `dclk_hz`), event names against perf list.
- Knobs: prefetch MSR, `boost_msr` if there is no cpufreq driver, `--ignore-expect` if a knob
  cannot be set.

```bash
python3 -m hcs remote sessions/<plat>.json prep --yes 2>&1 | tee ~/prep-<plat>.txt
```
Pushes the reviewed configs, applies the session knobs on both nodes, sets up node0 -> node1
ssh (`setup_node_ssh.sh`, uses your forwarded agent), and dry-runs both queues. It stops if any
`BLOCKER` appears.

## 3. Pilot

```bash
python3 -m hcs remote sessions/<plat>.json pilot --yes 2>&1 | tee ~/pilot-<plat>.txt
```
Runs the session's `pilot_spec` on node0 (default `pilot-quadrants`; `pilot-sweep` before
sweeps, `pilot-network` on network-only nodes) and prints `check-counters`. Claude checks that
counter memory GB/s ~= application GB/s (ratio ~1.0) and, for `pilot-sweep`, that the RDMA rate
levels hold and that P2M-only RDMA runs show DRAM traffic ~= NIC rate. A new preset is marked
`"verified": true` only after this.

## 4. Precondition the drives (storage P2M only, destroys their data)

Blank drives return zeros on reads, which inflates P2M-Write. Write every listed drive once,
in parallel, on each node that runs storage experiments (use that node's
`raw_write_ok_devices`; ~7 min per 800 GB at ~1.8 GB/s):
```bash
ssh <user>@<host> "tmux new -d -s precond 'for d in /dev/nvmeXn1 /dev/nvmeYn1; do sudo fio --name=pre\$(basename \$d) --filename=\$d --ioengine=libaio --direct=1 --rw=write --bs=1M --iodepth=32 --size=100% > ~/precond-\$(basename \$d).txt 2>&1 & done; wait'"
# done when tmux session "precond" is gone and every file shows err= 0 and io= the full drive:
ssh <user>@<host> 'tmux ls; grep -h -E "WRITE:|err=" ~/precond-*.txt'
```

## 5. Launch and watch

```bash
python3 -m hcs remote sessions/<plat>.json launch --yes      # node1's queue, then node0's, in tmux "hcsq"
python3 -m hcs remote sessions/<plat>.json watch             # laptop tmux "hcs-<plat>": both logs, pull, status
python3 -m hcs remote sessions/<plat>.json status            # one-shot status of both main queues
```
The **laptop pull** runs in the `watch` dashboard: it copies results to `results/<plat>/` every
5 min and exits when all queues are final or at `until`, keeping the laptop awake meanwhile.
Detaching (`Ctrl-b d`) or closing the terminal keeps it running; shutting the laptop down stops
it. Restart it after a shutdown with
`scripts/pull_results.sh --dest results/<plat> --interval 300 --until "<until>" <user@node0> <user@node1>`
(or `watch` again). The queues also copy everything to
`/proj/<project>/hcs-results/<plat>/<host>/` after every run, which outlives the experiment.

## 6. Finish

Ask Claude for the final check (completeness, failed runs, `check-counters`, first summary);
then terminate the experiment in the portal (no need to restore knobs; nodes are reimaged).

## Changing plans mid-session

- **Push config changes:** `prep` copies the repo, but `launch` does not. To change a queue that
  has not started, re-run `prep --yes` before `launch`. A running queue keeps the steps it read
  at start.
- **Append work behind a running queue:** write a queue whose first step is
  `{"wait_for_local_queue": "<running queue name>"}`, copy it with
  `rsync -a hcs configs <host>:~/host_contention_study/harness/`, then start it in its own tmux:
  `ssh <host> "tmux new -d -s hcsq2 'cd ~/host_contention_study/harness && sudo python3 -m hcs queue configs/queues/<new>.json [--ignore-expect] --yes 2>&1 | tee ~/queue-<new>.txt; exec bash'"`.
  `watch` / `status` show only the main queues; follow the new one with `ssh <host> 'tail -f ~/queue-<new>.txt'`.
  The laptop pull sees its status file and keeps pulling until it finishes.

## If something goes wrong

- **ssh hangs after "Server accepts key":** run `ssh-add ~/.ssh/id_rsa` again (even if `ssh-add -l` lists the key).
- **Instantiation fails, "OS ... does not run on this hardware type":** wrong image for the
  architecture (ARM needs `urn:publicid:IDN+utah.cloudlab.us+image+emulab-ops:UBUNTU22-64-ARM`).
- **A node is missing hardware (e.g. no experiment NIC):** start a new experiment before
  terminating the bad one, so the same node isn't handed back.
- **A queue step shows `blocked`:** see `~/queue.txt` for the `BLOCKER` lines; fix, then re-run
  that spec with `hcs run ... --yes`.
- **Runs failed or were cut off:** `hcs run SPEC --platform P --resume <results dir> --redo-failed --yes`.
- **RDMA does not connect:** set `nic.gid_index` (RoCE v2 GID, often 3) and, on multi-port
  NICs, `nic.ib_port` / `remote.ib_port` in the platform config.
- **Results not writable after a root run:** `sudo chown -R $USER results/<dir>` (the harness
  normally hands files back to the invoking user).
- **A derived counter formula was wrong:** fix the preset, then
  `hcs reparse <dir> --preset configs/counters/<preset>.json` (keeps `counter_preset.json.orig`).
- **Reset a node's knobs:** `sudo python3 -m hcs knobs restore --platform configs/platforms/<name>.json --yes`.

## Session log

| When | Nodes | Session / queues | What ran | Notes |
|---|---|---|---|---|
| 2026-11-11 | m510 (Utah) | manual | `pilot`, `pilot-quadrants` | shakeout; P2M used a file (`/var/tmp/hcs-fio.dat`) on the boot disk |
| 2026-11-13 | 2x c6525-25g (Utah) | `test` | pipeline test, `test-*` queues | first pair had a node without the experiment NIC; Zen 2 preset verified |
| 2026-11-15/16 | 2x sm110p (Wisconsin) | `sm110p` | quadrants-storage(-wide), tcp-receive, quadrants-rdma, pilot: 434 runs, 0 failed | ICX preset verified; RDMA ran with DDIO on |
| 2026-11-16/17 | 2x r6615 (Clemson) | `r6615`, `r6615-node1-nps4` | quadrants-storage(-wide) socket-interleaved + 3-channel variant, tcp-receive, quadrants-rdma, pilot: 656 runs, 0 failed | Zen 4 preset verified; NPS4; boost via HWCR |
| 2026-11-17/18 | 2x m400 (Utah) | `m400`, `m400-node0-4k` | pilot-network, quadrants-rdma-m400 (64K), tcp-receive-m400, quadrants-rdma-m400-4k: 362 runs, 8 with errors (all TCP: sockperf 3.7 no summary / iperf3 timeout) | ARM; throughput only; TCP CPU-bound, not used |
| 2026-11-18 11:06-19:06 | 2x r6615 (Clemson) | `r6615b` | pilot-sweep, sweep-p2m-max, sweep-rdma-lite: 299 runs, 0 failed | memory on NUMA node 1 (3 channels, NIC's node); P2M up to 19.5 GB/s; red regime in Q3/Q4 (P2M 2x at 16+ cores) |
| 2026-11-18 17:00 - 11-19 ~08:00 | 2x m510 (Utah) | `m510` | pilot-sweep-m510, sweep-p2m-max, quadrants-storage, quadrants-rdma, sweep-m510, tcp-receive (40 of 42): 627 runs, 0 with errors | Xeon D Broadwell-DE, 2x DDR4-2400; storage via a file on the boot NVMe; new intel-bdx preset verified; DDIO keeps 30-57% of RDMA traffic out of DRAM. Experiment ended ~8 AM, before the noon reservation end (duration set too short at instantiation); last 2 TCP runs only in /proj at Utah |
| 2026-11-19 10:00 - 11-20 12:00 | 2x sm220u (Wisconsin) | `sm220u` | pilot-sweep; node1 sweep-storage; node0 sweep-rdma, sweep-p2m-max | done: pilot 23, sweep-storage 348, sweep-rdma 240, sweep-p2m-max 96, 0 errors, all pulled to results/sm220u (finished 11-20 04:52). node1 nvme2n1/nvme3n1 write ~800 MiB/s vs ~1440 for the other drives |
| 2026-11-25 10:06 - 11-26 02:06 | 2x r6615 (Clemson) | `r6615c` | pilot-sweep, pilot-gapbs; node0 sweep-p2m-max-fine (186 runs), gapbs-p2m (93), sweep-rdma-lite (144) | planned: replicates the r6615b AMD 3-channel red regime (P2M ~2x in Q3/Q4) on a new node pair, adds 10/14/20 cores; then gapbs-p2m (93 runs, GAPBS PageRank real-app C2M). Extra steps: after prep, `scripts/setup_gapbs.sh --yes` on node0, then pilot-gapbs on node0, before precondition/launch. Platform configs copied from r6615b, check at bootstrap |
