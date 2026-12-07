"""Turn a results directory into degradation tables (summary.csv / summary.json).

For each scenario and C2M core count:
  c2m_degradation = mean isolated C2M throughput / mean colocated C2M throughput
  p2m_degradation = mean isolated P2M throughput / mean colocated P2M throughput
(> 1 means the app got slower when colocated, matching the paper's y-axes).
Counter-derived metrics and latency-probe results are averaged per cell too.
"""

import csv
import glob
import math
import os

from . import workloads
from .util import read_json, write_json


def _mean_std(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return None, None, 0
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) if len(xs) > 1 else 0.0
    return m, sd, len(xs)


def _ratio(a, b):
    return a / b if a is not None and b else None


def load_results(results_dir):
    out = []
    for path in sorted(glob.glob(os.path.join(results_dir, 'runs', '*', 'result.json'))):
        if '.failed-' in path:
            continue  # superseded by a --redo-failed rerun
        r = read_json(path)
        out.append(r)
    return out


def _derived(r):
    return ((r.get('counters') or {}).get('derived') or {})


def _drops(r):
    nic = r.get('nic') or {}
    return sum(nic.get('drops_and_errors', {}).values()) if nic else None


def summarize(results_dir):
    from .experiment import expand_levels
    spec = expand_levels(read_json(os.path.join(results_dir, 'spec.json')))
    results = load_results(results_dir)
    bad = [r['run_id'] for r in results if not r.get('ok')]

    c2m_iso, p2m_iso, probe_iso, coloc = {}, {}, {}, {}
    for r in results:
        if r['mode'] == 'c2m_iso':
            c2m_iso.setdefault((workloads.c2m_key(r['c2m']), r['ncores']), []).append(r)
        elif r['mode'] == 'p2m_iso':
            p2m_iso.setdefault(workloads.p2m_key(r['p2m_spec']), []).append(r)
            if r.get('probe_result'):
                probe_iso.setdefault(('p2m', workloads.p2m_key(r['p2m_spec'])), []).append(r)
        elif r['mode'] == 'probe_only':
            probe_iso.setdefault(('none', None), []).append(r)
        elif r['mode'] == 'coloc':
            coloc.setdefault((r['scenario'], r['ncores']), []).append(r)

    derived_names = sorted({k for r in results for k in _derived(r)})
    rows = []
    for sc in spec['scenarios']:
        c2m, p2m = sc.get('c2m'), sc.get('p2m')
        counts = sc.get('c2m_core_counts', spec.get('c2m_core_counts', [1]))
        for n in counts:
            col = coloc.get((sc['id'], n), [])
            iso_c = c2m_iso.get((workloads.c2m_key(c2m), n), []) if c2m else []
            iso_p = p2m_iso.get(workloads.p2m_key(p2m), []) if p2m else []
            row = {'scenario': sc['id'], 'quadrant': sc.get('quadrant', sc['id']), 'level': sc.get('level', ''),
                   'c2m_cores': n,
                   'c2m': c2m['workload'] if c2m else '', 'p2m': workloads.p2m_label(p2m) if p2m else '',
                   'n_coloc': len(col), 'n_c2m_iso': len(iso_c), 'n_p2m_iso': len(iso_p)}

            ci, ci_sd, _ = _mean_std([(r.get('c2m_result') or {}).get('MBps') for r in iso_c])
            cc, cc_sd, _ = _mean_std([(r.get('c2m_result') or {}).get('MBps') for r in col])
            pi, pi_sd, _ = _mean_std([(r.get('p2m_result') or {}).get('GBps') for r in iso_p])
            pc, pc_sd, _ = _mean_std([(r.get('p2m_result') or {}).get('GBps') for r in col])
            row.update({'c2m_iso_MBps': ci, 'c2m_iso_sd': ci_sd, 'c2m_coloc_MBps': cc, 'c2m_coloc_sd': cc_sd,
                        'c2m_degradation': _ratio(ci, cc),
                        'p2m_iso_GBps': pi, 'p2m_iso_sd': pi_sd, 'p2m_coloc_GBps': pc, 'p2m_coloc_sd': pc_sd,
                        'p2m_degradation': _ratio(pi, pc)})

            for name in derived_names:
                row['coloc.' + name] = _mean_std([_derived(r).get(name) for r in col])[0]
                row['c2m_iso.' + name] = _mean_std([_derived(r).get(name) for r in iso_c])[0]
                if iso_p:
                    row['p2m_iso.' + name] = _mean_std([_derived(r).get(name) for r in iso_p])[0]

            if sc.get('probe'):
                base = probe_iso.get(('p2m', workloads.p2m_key(p2m)) if p2m else ('none', None), [])
                for stat in ('avg_us', 'p99_us', 'p99.9_us'):
                    row['probe_coloc_' + stat] = _mean_std([(r.get('probe_result') or {}).get(stat) for r in col])[0]
                    row['probe_base_' + stat] = _mean_std([(r.get('probe_result') or {}).get(stat) for r in base])[0]
            if p2m and workloads.p2m_uses_nic(p2m):
                row['nic_drops_coloc'] = _mean_std([_drops(r) for r in col])[0]
                row['nic_drops_p2m_iso'] = _mean_std([_drops(r) for r in iso_p])[0]
                if [x['kind'] for x in workloads.p2m_sources(p2m)] == ['tcp']:
                    row['tcp_retx_coloc'] = _mean_std([(r.get('p2m_result') or {}).get('retransmits') for r in col])[0]
            rows.append(row)

    columns = []
    for r in rows:
        for k in r:
            if k not in columns:
                columns.append(k)
    with open(os.path.join(results_dir, 'summary.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        for r in rows:
            w.writerow({k: ('%.6g' % v if isinstance(v, float) else v) for k, v in r.items()})
    write_json(os.path.join(results_dir, 'summary.json'), {'rows': rows, 'failed_runs': bad})
    return rows, bad


def print_table(rows, bad):
    fmt = '%-8s %5s %10s %10s %7s %9s %9s %7s'
    print(fmt % ('scenario', 'cores', 'c2m_iso', 'c2m_col', 'c2m_x', 'p2m_iso', 'p2m_col', 'p2m_x'))
    for r in rows:
        def f(k, p='%.1f'):
            v = r.get(k)
            return p % v if v is not None else '-'
        print(fmt % (r['scenario'], r['c2m_cores'], f('c2m_iso_MBps', '%.0f'), f('c2m_coloc_MBps', '%.0f'),
                     f('c2m_degradation', '%.2f'), f('p2m_iso_GBps', '%.2f'), f('p2m_coloc_GBps', '%.2f'),
                     f('p2m_degradation', '%.2f')))
    print('(C2M in MB/s, P2M in GB/s, x = isolated/colocated)')
    if bad:
        print('WARNING: %d runs had errors: %s' % (len(bad), ', '.join(bad)))


def check_counters(results_dir, low=0.8, high=1.25):
    """Pilot sanity check: memory bandwidth from counters vs application throughput.

    For each run, app = C2M GB/s + P2M GB/s and mem = sum of the preset's derived
    memory bandwidth metrics (any derived name starting with 'mem_' and ending in
    'GBps'). They should roughly agree; a ratio far from 1 (e.g. 64x) means the
    counter preset's events or scaling are wrong. Returns True if all runs pass.
    """
    rows = []
    for r in load_results(results_dir):
        if (r.get('c2m_result') or {}).get('metric') == 'MTEPS':
            continue  # GAPBS reports edges/s, not bytes: no app GB/s to check against
        app = ((r.get('c2m_result') or {}).get('MBps') or 0) / 1e3 + ((r.get('p2m_result') or {}).get('GBps') or 0)
        derived = _derived(r)
        parts = [v for k, v in derived.items() if k.startswith('mem_') and 'GBps' in k and v is not None]
        mem = sum(parts) if parts else None
        missing = [k for k, v in derived.items() if v is None]
        rows.append((r['run_id'], app, mem, mem / app if mem and app else None, missing, r.get('errors', [])))
    ok = True
    print('%-45s %9s %9s %7s  %s' % ('run', 'app GB/s', 'mem GB/s', 'ratio', 'notes'))
    for run_id, app, mem, ratio, missing, errors in sorted(rows):
        bad = ratio is None or not (low <= ratio <= high)
        ok = ok and not bad
        notes = []
        if bad:
            notes.append('CHECK' if ratio else 'NO MEMORY COUNTERS')
        if missing:
            notes.append('derived=None: ' + ','.join(missing))
        if errors:
            notes.append('errors: ' + '; '.join(errors))
        print('%-45s %9.2f %9s %7s  %s' % (run_id, app, '%.2f' % mem if mem else '-',
                                           '%.2f' % ratio if ratio else '-', ' | '.join(notes)))
    print('\nCOUNTER CHECK %s (expected ratio %.2f-%.2f; idle-system runs with tiny traffic may read high)'
          % ('PASSED' if ok else 'NEEDS REVIEW', low, high))
    return ok
