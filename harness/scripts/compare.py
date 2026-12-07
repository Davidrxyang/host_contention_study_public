#!/usr/bin/env python3
"""Cross-platform comparison: which contention findings generalize across chips.

  compare.py LABEL=RESULTS_DIR [LABEL=RESULTS_DIR ...] [--out DIR]

Each RESULTS_DIR holds a summary.csv from `hcs analyze` (quadrant experiments).
Chips differ a lot in memory bandwidth, so the x-axis is memory load as a fraction
of that chip's measured peak: (memory read + write GB/s in the colocated run) /
(highest memory GB/s seen in any run of that directory). This puts a 100 GB/s
Ice Lake and a 235 GB/s Genoa on one axis.

Sweep results (specs with p2m_levels, e.g. sweep-storage / sweep-rdma) have several P2M levels per
quadrant: the per-core plots use the strongest level, and share/ plots use all of them, with the
x-axis = P2M-alone DRAM traffic (memory counters) / the chip's peak ("P2M share"); the app rate
overstates it on Intel, where DDIO keeps part of the inbound DMA in the LLC. Directories without memory counters
(e.g. m400) use the best C2M-alone throughput as the peak.

Writes to --out (default results/compare):
  slowdown_vs_load            per quadrant: C2M (solid) and P2M (dashed) slowdown vs memory load
  cores/q1..q4                one file per quadrant: every platform vs C2M cores, own y scale
  platform/<label>            one platform: C2M vs P2M per quadrant
  c2m_all_platforms           C2M only, every platform, per quadrant
  p2m_all_platforms           P2M only, every platform, per quadrant
  share/<label>               one platform: C2M (solid) / P2M (dashed) slowdown vs P2M share, a line per core count
  share/c2m_vs_share          every platform at its lowest and highest C2M load, plus the paper's points
  findings.csv / findings.md  per platform and quadrant: slowdown at the lowest load,
                              max slowdowns, load where C2M first slows >= 5%
"""

import argparse
import csv
import os

try:
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
except ImportError:  # the findings table still works without matplotlib
    plt = None

SERIES = ['#2a78d6', '#eb6834', '#1baf7a', '#eda100', '#e87ba4', '#008300']
MARKERS = ['o', 's', '^', 'D', 'v', 'P']
INK, MUTED, GRID = '#1f1f1e', '#6b6a64', '#e4e3de'
if plt: plt.rcParams.update({
    'font.size': 9, 'axes.edgecolor': MUTED, 'axes.labelcolor': INK, 'xtick.color': MUTED,
    'ytick.color': MUTED, 'axes.grid': True, 'grid.color': GRID, 'grid.linewidth': 0.6,
    'axes.spines.top': False, 'axes.spines.right': False, 'legend.frameon': False,
    'lines.linewidth': 2, 'lines.markersize': 5,
})

ONSET = 1.05  # C2M slowdown that counts as "contention has started"
QUADRANT_TITLES = {
    'q1': 'Q1: C2M-Read + P2M-Write',
    'q2': 'Q2: C2M-Read + P2M-Read',
    'q3': 'Q3: C2M-ReadWrite + P2M-Write',
    'q4': 'Q4: C2M-ReadWrite + P2M-Read',
}


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def load(results_dir):
    with open(os.path.join(results_dir, 'summary.csv')) as f:
        rows = [{k: (_f(v) if _f(v) is not None else v) for k, v in r.items()} for r in csv.DictReader(f)]
    peak = 0.0
    for r in rows:
        for pre in ('coloc.', 'c2m_iso.', 'p2m_iso.'):
            rd, wr = r.get(pre + 'mem_read_GBps'), r.get(pre + 'mem_write_GBps')
            if isinstance(rd, float) and isinstance(wr, float):
                peak = max(peak, rd + wr)
    if not peak:  # no memory counters: best C2M-alone throughput stands in for the peak
        peak = max([r['c2m_iso_MBps'] / 1e3 for r in rows if isinstance(r.get('c2m_iso_MBps'), float)] or [0])
    for r in rows:
        rd, wr = r.get('coloc.mem_read_GBps'), r.get('coloc.mem_write_GBps')
        r['mem_GBps'] = rd + wr if isinstance(rd, float) and isinstance(wr, float) else None
        r['load'] = r['mem_GBps'] / peak if r['mem_GBps'] and peak else None
        # P2M share = DRAM traffic of the P2M-alone run (counters), not the app rate: on Intel, DDIO
        # keeps part of the inbound DMA in the LLC, so the app rate overstates what reaches memory.
        # Without counters (m400) the app rate stands in.
        prd, pwr = r.get('p2m_iso.mem_read_GBps'), r.get('p2m_iso.mem_write_GBps')
        r['p2m_dram_GBps'] = prd + pwr if isinstance(prd, float) and isinstance(pwr, float) else None
        p2m_bw = r['p2m_dram_GBps'] if r['p2m_dram_GBps'] is not None else r.get('p2m_iso_GBps')
        r['p2m_share'] = p2m_bw / peak if isinstance(p2m_bw, float) and peak else None
        if not isinstance(r.get('quadrant'), str) or not r['quadrant']:
            r['quadrant'] = r['scenario']  # results from before sweep support
    quads, levels = {}, {}
    for r in rows:
        if r['quadrant'] in QUADRANT_TITLES and isinstance(r.get('c2m_degradation'), float):
            levels.setdefault(r['quadrant'], []).append(r)
    for q, rs in levels.items():
        best = {}  # per core count, the strongest P2M level
        for r in rs:
            n = r['c2m_cores']
            if n not in best or (r.get('p2m_iso_GBps') or 0) > (best[n].get('p2m_iso_GBps') or 0):
                best[n] = r
        quads[q] = sorted(best.values(), key=lambda r: r['c2m_cores'])
    ALL_LEVELS[results_dir] = levels
    return quads, peak


ALL_LEVELS = {}  # results_dir -> {quadrant: every row, all P2M levels}


def findings(label, quads, peak):
    out = []
    for q, rows in sorted(quads.items()):
        first = rows[0]
        onset = next((r for r in rows if r['c2m_degradation'] >= ONSET), None)
        p2m = [r['p2m_degradation'] for r in rows if isinstance(r.get('p2m_degradation'), float)]
        out.append({
            'platform': label, 'quadrant': q, 'peak_mem_GBps': round(peak, 1),
            'p2m_iso_GBps': round(first.get('p2m_iso_GBps') or 0, 2),
            'p2m_dram_GBps': round(first['p2m_dram_GBps'], 2) if first.get('p2m_dram_GBps') is not None else None,
            'p2m_share_of_peak': round(first['p2m_share'], 3) if first.get('p2m_share') is not None else None,
            'c2m_slowdown_at_min_cores': round(first['c2m_degradation'], 3),
            'load_at_min_cores': round(first['load'], 2) if first.get('load') else None,
            'max_c2m_slowdown': round(max(r['c2m_degradation'] for r in rows), 3),
            'max_p2m_slowdown': round(max(p2m), 3) if p2m else None,
            'onset_cores': int(onset['c2m_cores']) if onset else None,
            'onset_load': round(onset['load'], 2) if onset and onset.get('load') else None,
        })
    return out


def saturation_index(rows):
    """First point after which more C2M cores add < 3% memory bandwidth (None if it never flattens)."""
    mem = [r.get('mem_GBps') for r in rows]
    for i in range(len(rows) - 1):
        if mem[i] and all(m is not None and m < mem[i] * 1.03 for m in mem[i + 1:]):
            return i
    return None


def plot(datasets, xkey, xlabel, path, label_cores=False):
    fig, axes = plt.subplots(2, 2, figsize=(10, 7.5), sharey=True)
    for ax, q in zip(axes.flat, ['q1', 'q2', 'q3', 'q4']):
        for i, (label, quads, _) in enumerate(datasets):
            rows = [r for r in quads.get(q, []) if r.get(xkey) is not None]
            if not rows:
                continue
            x = [r[xkey] for r in rows]
            y = [r['c2m_degradation'] for r in rows]
            c, m = SERIES[i % len(SERIES)], MARKERS[i % len(MARKERS)]
            ax.plot(x, y, color=c, marker=m, label=label + ' C2M')
            p = [(xx, r['p2m_degradation']) for xx, r in zip(x, rows) if isinstance(r.get('p2m_degradation'), float)]
            if p:
                ax.plot(*zip(*p), color=c, marker=m, linestyle='--', markerfacecolor='white',
                        label=label + ' P2M')
            if label_cores:  # core count next to each C2M point
                for xx, yy, r in zip(x, y, rows):
                    ax.annotate('%d' % r['c2m_cores'], (xx, yy), textcoords='offset points', xytext=(0, 5),
                                ha='center', fontsize=6, color=c)
            s_i = saturation_index(rows)
            if s_i is not None:  # ring: memory bandwidth stops growing from here on
                ax.plot([x[s_i]], [y[s_i]], marker='o', markersize=13, markerfacecolor='none',
                        markeredgecolor=c, markeredgewidth=1.2, linestyle='none')
        ax.axhline(1.0, color=MUTED, linewidth=0.8)
        if xkey == 'load':
            ax.set_xlim(0, 1.05)
            ax.axvspan(0.9, 1.05, color=GRID, alpha=0.6, linewidth=0)
        else:
            ax.set_xlim(left=0)
        ax.set_title(QUADRANT_TITLES[q], fontsize=9, color=INK, loc='left')
        ax.set_xlabel(xlabel)
    for ax in axes[:, 0]:
        ax.set_ylabel('slowdown (isolated / colocated)')
    h, l = axes.flat[0].get_legend_handles_labels()
    h.append(plt.Line2D([], [], marker='o', markersize=11, markerfacecolor='none', markeredgecolor=MUTED,
                        linestyle='none'))
    l.append('memory saturated (more cores add < 3% bandwidth)')
    if xkey == 'load':
        h.append(plt.Rectangle((0, 0), 1, 1, color=GRID, alpha=0.6))
        l.append('load > 90% of measured peak')
    note = ('Numbers on points = C2M cores. Lines start at the load of 1 C2M core + full P2M traffic; '
            'ReadWrite (Q3/Q4) saturates below the read-only peak.' if label_cores else
            'Rings mark where memory bandwidth stops growing.')
    fig.legend(h, l, loc='lower center', ncol=4, fontsize=8, bbox_to_anchor=(0.5, 0.025))
    fig.text(0.5, 0.005, note, ha='center', fontsize=7, color=MUTED)
    fig.tight_layout(rect=(0, 0.11, 1, 1))
    for ext in ('pdf', 'png'):
        fig.savefig(path + '.' + ext, dpi=160)
    plt.close(fig)


def _slug(label):
    return ''.join(ch if ch.isalnum() else '-' for ch in label.lower()).strip('-')


def _fit_y(ax, ys):
    """Y range from the data (always showing 1.0), with a floor on the span so noise isn't magnified."""
    ys = [y for y in ys if y is not None] + [1.0]
    lo, hi = min(ys), max(ys)
    span = max(hi - lo, 0.06)
    ax.set_ylim(lo - 0.12 * span, lo + span * 1.15)


def _save(fig, path):
    for ext in ('pdf', 'png'):
        fig.savefig(path + '.' + ext, dpi=160, bbox_inches='tight')
    plt.close(fig)


def _draw(ax, rows, color, marker, label, which):
    """One platform's C2M (solid) and/or P2M (dashed) slowdown against C2M cores; returns plotted y values."""
    ys = []
    x = [r['c2m_cores'] for r in rows]
    if 'c2m' in which:
        y = [r['c2m_degradation'] for r in rows]
        ax.plot(x, y, color=color, marker=marker, label=label + ('' if which == 'c2m' else ' C2M'))
        ys += y
        s_i = saturation_index(rows)
        if s_i is not None:
            ax.plot([x[s_i]], [y[s_i]], marker='o', markersize=13, markerfacecolor='none',
                    markeredgecolor=color, markeredgewidth=1.2, linestyle='none')
    if 'p2m' in which:
        p = [(xx, r['p2m_degradation']) for xx, r in zip(x, rows) if isinstance(r.get('p2m_degradation'), float)]
        if p:
            ax.plot(*zip(*p), color=color, marker=marker, linestyle='--', markerfacecolor='white',
                    label=label + ('' if which == 'p2m' else ' P2M'))
            ys += [v for _, v in p]
    return ys


def _finish(ax, title, ys):
    ax.axhline(1.0, color=MUTED, linewidth=0.8)
    ax.set_xlim(left=0)
    ax.set_xlabel('C2M cores')
    ax.set_ylabel('slowdown (isolated / colocated)')
    ax.set_title(title, fontsize=9, color=INK, loc='left')
    _fit_y(ax, ys)


RING = 'ring = memory saturated (more cores add < 3% bandwidth)'


def plot_quadrant_files(datasets, out):
    """cores/qN: every platform, C2M and P2M, one file per quadrant with its own y scale."""
    os.makedirs(os.path.join(out, 'cores'), exist_ok=True)
    for q in ('q1', 'q2', 'q3', 'q4'):
        fig, ax = plt.subplots(figsize=(6, 4))
        ys = []
        for i, (label, quads, _) in enumerate(datasets):
            if quads.get(q):
                ys += _draw(ax, quads[q], SERIES[i % len(SERIES)], MARKERS[i % len(MARKERS)], label, ('c2m', 'p2m'))
        _finish(ax, QUADRANT_TITLES[q], ys)
        ax.legend(fontsize=7, loc='center left', bbox_to_anchor=(1.01, 0.5))
        fig.text(0.01, -0.02, 'solid = C2M, dashed = P2M; ' + RING, fontsize=7, color=MUTED)
        _save(fig, os.path.join(out, 'cores', q))


def plot_platform_files(datasets, out):
    """platform/<label>: one platform, C2M vs P2M, a panel per quadrant with independent y scales."""
    os.makedirs(os.path.join(out, 'platform'), exist_ok=True)
    for label, quads, _ in datasets:
        fig, axes = plt.subplots(2, 2, figsize=(9, 6.5))
        for ax, q in zip(axes.flat, ('q1', 'q2', 'q3', 'q4')):
            rows = quads.get(q, [])
            ys = []
            if rows:
                x = [r['c2m_cores'] for r in rows]
                ax.plot(x, [r['c2m_degradation'] for r in rows], color=SERIES[0], marker=MARKERS[0], label='C2M')
                ys += [r['c2m_degradation'] for r in rows]
                p = [(xx, r['p2m_degradation']) for xx, r in zip(x, rows) if isinstance(r.get('p2m_degradation'), float)]
                if p:
                    ax.plot(*zip(*p), color=SERIES[1], marker=MARKERS[1], label='P2M')
                    ys += [v for _, v in p]
                s_i = saturation_index(rows)
                if s_i is not None:
                    ax.axvline(x[s_i], color=MUTED, linestyle=':', linewidth=1)
            _finish(ax, QUADRANT_TITLES[q], ys)
        axes.flat[0].legend(fontsize=8)
        fig.suptitle(label + ': C2M vs P2M slowdown', fontsize=10, color=INK)
        fig.text(0.5, -0.01, 'dotted line = memory saturated (more cores add < 3% bandwidth)', ha='center',
                 fontsize=7, color=MUTED)
        fig.tight_layout()
        _save(fig, os.path.join(out, 'platform', _slug(label)))


def plot_one_side(datasets, out, which):
    """c2m_all_platforms / p2m_all_platforms: one traffic class, every platform, independent y per quadrant."""
    fig, axes = plt.subplots(2, 2, figsize=(9, 6.5))
    for ax, q in zip(axes.flat, ('q1', 'q2', 'q3', 'q4')):
        ys = []
        for i, (label, quads, _) in enumerate(datasets):
            if quads.get(q):
                ys += _draw(ax, quads[q], SERIES[i % len(SERIES)], MARKERS[i % len(MARKERS)], label, which)
        _finish(ax, QUADRANT_TITLES[q], ys)
    h, l = axes.flat[0].get_legend_handles_labels()
    fig.legend(h, l, loc='lower center', ncol=len(l), fontsize=8, bbox_to_anchor=(0.5, -0.03))
    fig.suptitle('%s slowdown across platforms' % which.upper(), fontsize=10, color=INK)
    if which == 'c2m':
        fig.text(0.5, -0.07, RING, ha='center', fontsize=7, color=MUTED)
    fig.tight_layout()
    _save(fig, os.path.join(out, '%s_all_platforms' % which))


# Paper (Cascade Lake, prefetch and DDIO off), read off Fig. 3 by eye: C2M slowdown at 1 and 6 C2M
# cores, and P2M bandwidth ~13 GB/s of a ~40 GB/s measured peak (right column) -> share ~0.3.
PAPER = {'q1': (0.3, 1.25, 1.7), 'q2': (0.3, 1.1, 1.48), 'q3': (0.3, 1.3, 1.38), 'q4': (0.3, 1.2, 1.5)}


def plot_share(datasets, dirs, out):
    os.makedirs(os.path.join(out, 'share'), exist_ok=True)
    seq = ['#9ec5f0', '#5b9fe3', '#2a78d6', '#1b5aa6', '#0f3d75', '#071f3f', '#000000']  # light -> dark = more cores
    for (label, _, _), d in zip(datasets, dirs):
        levels = ALL_LEVELS[d]
        fig, axes = plt.subplots(2, 2, figsize=(9, 6.5))
        for ax, q in zip(axes.flat, ('q1', 'q2', 'q3', 'q4')):
            ys = []
            rows = levels.get(q, [])
            cores = sorted({r['c2m_cores'] for r in rows})
            for j, n in enumerate(cores):
                pts = sorted((r['p2m_share'], r['c2m_degradation'], r.get('p2m_degradation'))
                             for r in rows if r['c2m_cores'] == n and r.get('p2m_share') is not None)
                if not pts:
                    continue
                c = seq[min(j, len(seq) - 1)] if len(cores) > 1 else SERIES[0]
                ax.plot([p[0] for p in pts], [p[1] for p in pts], color=c, marker='o', label='%d cores' % n)
                pp = [(p[0], p[2]) for p in pts if isinstance(p[2], float)]
                if pp:
                    ax.plot(*zip(*pp), color=c, marker='o', linestyle='--', markerfacecolor='white')
                ys += [p[1] for p in pts] + [p[1] for p in pp]
            _finish(ax, QUADRANT_TITLES[q], ys)
            ax.set_xlabel('P2M share of memory bandwidth (P2M-alone DRAM GB/s / peak)')
        h, l = axes.flat[0].get_legend_handles_labels()
        fig.legend(h, l, loc='lower center', ncol=min(len(l), 7), fontsize=8, bbox_to_anchor=(0.5, -0.03))
        fig.suptitle(label + ': slowdown vs P2M share (solid = C2M, dashed = P2M)', fontsize=10, color=INK)
        fig.tight_layout()
        _save(fig, os.path.join(out, 'share', _slug(label)))

    fig, axes = plt.subplots(2, 2, figsize=(9.5, 7))
    for ax, q in zip(axes.flat, ('q1', 'q2', 'q3', 'q4')):
        ys = []
        for i, ((label, _, _), d) in enumerate(zip(datasets, dirs)):
            rows = [r for r in ALL_LEVELS[d].get(q, []) if r.get('p2m_share') is not None]
            if not rows:
                continue
            c, m = SERIES[i % len(SERIES)], MARKERS[i % len(MARKERS)]
            lo, hi = min(r['c2m_cores'] for r in rows), max(r['c2m_cores'] for r in rows)
            for n, style, tag in ((lo, '-', 'min'), (hi, ':', 'max')):
                pts = sorted((r['p2m_share'], r['c2m_degradation']) for r in rows if r['c2m_cores'] == n)
                ax.plot([p[0] for p in pts], [p[1] for p in pts], color=c, marker=m, linestyle=style,
                        markerfacecolor=c if tag == 'min' else 'white',
                        label='%s, %d core%s' % (label, n, 's' * (n != 1)))
                ys += [p[1] for p in pts]
        px, p1, p6 = PAPER[q]
        ax.plot([px], [p1], marker='*', markersize=12, color=INK, linestyle='none', label='paper, 1 core (approx.)')
        ax.plot([px], [p6], marker='*', markersize=12, color='white', markeredgecolor=INK, linestyle='none',
                label='paper, 6 cores (approx.)')
        _finish(ax, QUADRANT_TITLES[q], ys + [p1, p6])
        ax.set_xlim(0, max(0.35, ax.get_xlim()[1]))
        ax.set_xlabel('P2M share of memory bandwidth')
    h, l = axes.flat[0].get_legend_handles_labels()
    fig.legend(h, l, loc='lower center', ncol=3, fontsize=7.5, bbox_to_anchor=(0.5, -0.06))
    fig.suptitle('C2M slowdown vs P2M share: lowest (solid) and highest (dotted) C2M load per platform',
                 fontsize=10, color=INK)
    fig.text(0.5, -0.1, "Paper points read off its Fig. 3 by eye (Cascade Lake, 2 channels, prefetch and DDIO off).",
             ha='center', fontsize=7, color=MUTED)
    fig.tight_layout()
    _save(fig, os.path.join(out, 'share', 'c2m_vs_share'))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('datasets', nargs='+', help='LABEL=RESULTS_DIR')
    ap.add_argument('--out', default='results/compare')
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    datasets, table, dirs = [], [], []
    for spec in a.datasets:
        label, _, d = spec.partition('=')
        if not d:
            ap.error('expected LABEL=RESULTS_DIR, got %r' % spec)
        quads, peak = load(d)
        datasets.append((label, quads, peak))
        dirs.append(d)
        table += findings(label, quads, peak)
    if plt is None:
        print('matplotlib not installed: skipping plots (pip install matplotlib)')
    else:
        plot(datasets, 'load', 'memory load (fraction of measured peak)', os.path.join(a.out, 'slowdown_vs_load'),
             label_cores=True)
        plot_quadrant_files(datasets, a.out)
        plot_platform_files(datasets, a.out)
        plot_one_side(datasets, a.out, 'c2m')
        plot_one_side(datasets, a.out, 'p2m')
        plot_share(datasets, dirs, a.out)
    keys = list(table[0])
    with open(os.path.join(a.out, 'findings.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, keys)
        w.writeheader()
        w.writerows(table)
    with open(os.path.join(a.out, 'findings.md'), 'w') as f:
        f.write('| ' + ' | '.join(keys) + ' |\n|' + '---|' * len(keys) + '\n')
        for r in table:
            f.write('| ' + ' | '.join('' if r[k] is None else str(r[k]) for k in keys) + ' |\n')
    print(open(os.path.join(a.out, 'findings.md')).read())
    print('wrote %s/: findings.{csv,md}%s' % (a.out, '' if plt is None else
          ', slowdown_vs_load, cores/q1-q4, platform/<label>, c2m_all_platforms, p2m_all_platforms, '
          'share/<label>, share/c2m_vs_share (.pdf/.png)'))


if __name__ == '__main__':
    main()
