#!/usr/bin/env python3
"""gapbs_run: run GAPBS PageRank as a C2M load on the harness timeline.

The paper (Sec. 2.1) runs `pr -u 25` (uniform random graph, 2^25 nodes, degree 16, ~5 GB) next to
FIO and reports the slowdown as colocated / isolated execution time. The harness instead gives
every load one timeline (warmup W, measure M, cooldown C, seconds from start), so this wrapper
runs PageRank trials back to back for W+M+C seconds with per-iteration logging (-l), timestamps
every iteration as it finishes, and reports the iteration rate inside [W, W+M]. Every pull-PageRank
iteration does the same work (one pass over all edges), so isolated / colocated rate is the same
slowdown as the paper's execution-time ratio.

The harness pins this process with numactl (cpus + memory node); OpenMP threads inherit that.

Output: the PageRank log with a time prefix on every line, then one line
  RESULT {"MBps": <MTEPS>, "metric": "MTEPS", "iters_per_s": ..., ...}
"MBps" carries million traversed edges per second (iterations/s x directed edges) so the harness's
C2M columns hold a rate whose ratios are the slowdown; it is not memory bandwidth.
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time

STEP = re.compile(r'^\s*(\d+)\s+[-+0-9.eE]+\s*$')        # "    3                0.00009"
GRAPH = re.compile(r'Graph has (\d+) nodes and (\d+) (un)?directed edges')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bin', required=True, help='GAPBS pr binary')
    ap.add_argument('--graph', required=True, help='serialized graph (.sg) from GAPBS converter')
    ap.add_argument('--threads', type=int, required=True)
    ap.add_argument('-W', type=float, required=True, help='warmup seconds')
    ap.add_argument('-d', type=float, required=True, help='measure seconds')
    ap.add_argument('-C', type=float, required=True, help='cooldown seconds')
    a = ap.parse_args()

    t0 = time.monotonic()
    env = dict(os.environ, OMP_NUM_THREADS=str(a.threads), OMP_PROC_BIND='true', OMP_PLACES='threads')
    argv = ['stdbuf', '-oL', a.bin, '-f', a.graph, '-n', '1000000', '-l']
    print('# %s (OMP_NUM_THREADS=%d)' % (' '.join(argv), a.threads), flush=True)
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                         universal_newlines=True, bufsize=1, start_new_session=True)

    def stop(*_):
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    signal.signal(signal.SIGTERM, lambda *_: (stop(), sys.exit(1)))
    signal.signal(signal.SIGINT, lambda *_: (stop(), sys.exit(1)))
    signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, max(0.1, a.W + a.d + a.C - (time.monotonic() - t0)))

    iters, loaded_at, nodes, edges, directed = [], None, None, None, True
    for line in p.stdout:  # ends when the alarm kills pr at W+M+C (or pr exits on its own)
        t = time.monotonic() - t0
        line = line.rstrip('\n')
        print('%9.3f| %s' % (t, line), flush=True)
        m = GRAPH.search(line)
        if m:
            loaded_at, nodes, edges, directed = t, int(m.group(1)), int(m.group(2)), not m.group(3)
        elif STEP.match(line):
            iters.append(t)
    signal.setitimer(signal.ITIMER_REAL, 0)
    stop()
    p.wait()

    errors = []
    if loaded_at is None:
        errors.append('graph never loaded (no "Graph has" line)')
    elif loaded_at > a.W:
        errors.append('graph loaded at %.1fs, after the %.0fs warmup' % (loaded_at, a.W))
    win = [t for t in iters if a.W <= t <= a.W + a.d]
    if len(win) < 3:
        errors.append('only %d PageRank iterations inside the measure window' % len(win))
    if errors:
        for e in errors:
            print('ERROR ' + e, flush=True)
        return 1
    rate = (len(win) - 1) / (win[-1] - win[0])
    entries = edges if directed else 2 * edges  # pull PageRank reads every in-edge once per iteration
    res = {'MBps': rate * entries / 1e6, 'metric': 'MTEPS', 'iters_per_s': rate, 'iters_in_window': len(win),
           'graph_nodes': nodes, 'graph_edge_entries': entries, 'loaded_at_s': round(loaded_at, 2),
           'threads': a.threads, 'isa': 'gapbs-pr', 'workload': 'gapbs-pr'}
    print('RESULT ' + json.dumps(res), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
