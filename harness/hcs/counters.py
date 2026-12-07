"""Hardware performance counters through Linux `perf stat`.

The baseline repo uses Intel PCM with hardcoded Cascade Lake encodings. Here
the events live in JSON presets under configs/counters/, one per platform
family, so Intel, AMD and ARM machines all go through the same code path.

Preset format:
{
  "name": "...",
  "verified": false,              # set true once checked against `perf list` on the target
  "groups": [
    {"name": "membw",
     "scope": "system" | "c2m_cpus" | "p2m_cpus",
     "events": {"cas_rd": "uncore_imc/event=0x04,umask=0x03/", ...}}
  ],
  "derived": {"mem_read_GBps": "cas_rd * 64 / window_s / 1e9", ...}
}

Each group is one `perf stat` invocation (no multiplexing within uncore PMUs),
run back to back inside the measurement window. Derived metrics are ratios of
window totals, which is what Little's law needs (occupancy / inserts).
"""

import math

from .util import cpulist_str, eval_expr, read_json

UNIT_SCALE = {'B': 1.0, 'KiB': 1024.0, 'MiB': 1048576.0, 'GiB': 1073741824.0,
              'KB': 1e3, 'MB': 1e6, 'GB': 1e9}


def load_preset(path):
    preset = read_json(path)
    for g in preset['groups']:
        if len(g['events']) > 8:
            raise ValueError('counter group %s has %d events; split it' % (g['name'], len(g['events'])))
    return preset


def group_cpus(group, platform_cfg, c2m_cpus_in_use):
    scope = group.get('scope', 'system')
    if scope == 'system':
        return None
    if scope == 'c2m_cpus':
        return c2m_cpus_in_use or None
    if scope == 'p2m_cpus':
        return platform_cfg['p2m_cpus']
    raise ValueError('unknown counter scope %r' % scope)


def perf_argv(group, out_path, seconds, cpus, interval_ms=1000):
    argv = ['perf', 'stat', '-x', ';', '-I', str(interval_ms), '-o', out_path]
    argv += ['-a'] if cpus is None else ['-C', cpulist_str(cpus)]
    for ev in group['events'].values():
        argv += ['-e', ev]
    argv += ['--', 'sleep', str(seconds)]
    return argv


def parse_perf(path, group):
    """Parse `perf stat -x ';' -I` output into per-interval values keyed by our event names.

    Lines: time;count;unit;event;run_time;pct;... Values reported with a byte
    unit (e.g. MiB for some uncore aliases) are normalized to bytes.
    Returns {'intervals': [{'t': .., name: value}], 'totals': {name: sum},
             'window_s': .., 'not_counted': [...]}.
    """
    names = list(group['events'].keys())
    by_string = {v: k for k, v in group['events'].items()}
    rows = {}
    order = []
    not_counted = set()
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            cols = line.split(';')
            if len(cols) < 4:
                continue
            try:
                t = float(cols[0])
            except ValueError:
                continue
            if t not in rows:
                rows[t] = []
                order.append(t)
            rows[t].append((cols[1], cols[2], cols[3]))

    intervals = []
    prev_t = 0.0
    for t in order:
        entries = rows[t]
        rec = {'t': t, 'dt': t - prev_t}
        prev_t = t
        for i, (count, unit, ev) in enumerate(entries):
            key = by_string.get(ev)
            if key is None and len(entries) == len(names):
                key = names[i]  # perf printed the alias differently; order is preserved
            if key is None:
                key = ev
            if count.startswith('<'):
                not_counted.add(key)
                rec[key] = None
                continue
            val = float(count)
            if unit in UNIT_SCALE:
                val *= UNIT_SCALE[unit]
            rec[key] = val
        intervals.append(rec)

    totals = {}
    for rec in intervals:
        for k, v in rec.items():
            if k in ('t', 'dt') or v is None:
                continue
            totals[k] = totals.get(k, 0.0) + v
    return {
        'intervals': intervals,
        'totals': totals,
        'window_s': sum(r['dt'] for r in intervals),
        'not_counted': sorted(not_counted),
    }


def derive(preset, groups, constants):
    """Evaluate derived metrics. Each expression is evaluated against the first
    group whose totals contain every name it uses (plus window_s and constants)."""
    out = {}
    for name, expr in preset.get('derived', {}).items():
        val = None
        for g in groups.values():
            ns = dict(constants)
            ns.update(g['totals'])
            ns['window_s'] = g['window_s']
            val = eval_expr(expr, ns)
            if val is not None and not math.isnan(val):
                break
        out[name] = val
    return out
