#!/usr/bin/env python3
"""Plot results produced by `hcs analyze`.

  plot.py RESULTS_DIR                    one figure per run, like the paper's Fig. 3:
                                         per scenario, (top) degradation of C2M and P2M,
                                         (bottom) colocated throughput split into C2M / P2M
  plot.py --compare DIR_A DIR_B ...      cross-platform: per scenario, C2M and P2M
                                         degradation with one line per results dir

Single-run options: --ylim LO,HI (same degradation axis on every platform), --title TEXT.
For cross-platform analysis prefer scripts/compare.py (load- and P2M-share-normalized plots).

Writes PDF and PNG next to the summary (or to --out, which must exist). Needs matplotlib.
"""

import argparse
import csv
import os

import matplotlib

matplotlib.use('Agg')
import matplotlib.pyplot as plt  # noqa: E402

# Categorical slots in fixed order (validated: CVD dE 24.7 for slots 1-2).
SERIES = ['#2a78d6', '#eb6834', '#1baf7a', '#eda100', '#e87ba4', '#008300']
MARKERS = ['o', 's', '^', 'D', 'v', 'P']  # secondary encoding so color is never alone
INK = '#1f1f1e'
MUTED = '#6b6a64'
GRID = '#e4e3de'

plt.rcParams.update({
    'font.size': 9, 'axes.edgecolor': MUTED, 'axes.labelcolor': INK, 'xtick.color': MUTED,
    'ytick.color': MUTED, 'axes.grid': True, 'grid.color': GRID, 'grid.linewidth': 0.6,
    'axes.spines.top': False, 'axes.spines.right': False, 'legend.frameon': False,
    'lines.linewidth': 2, 'lines.markersize': 5,
})


def load(results_dir):
    with open(os.path.join(results_dir, 'summary.csv')) as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k, v in r.items():
            try:
                r[k] = float(v)
            except (TypeError, ValueError):
                pass
    return rows


def by_scenario(rows):
    out = {}
    for r in rows:
        out.setdefault(r['scenario'], []).append(r)
    for v in out.values():
        v.sort(key=lambda r: r['c2m_cores'])
    return out


def _num(r, k):
    v = r.get(k)
    return v if isinstance(v, float) else None


def _series(rows, k):
    pts = [(r['c2m_cores'], _num(r, k)) for r in rows if _num(r, k) is not None]
    return [p[0] for p in pts], [p[1] for p in pts]


def save(fig, out_base):
    fig.savefig(out_base + '.pdf', bbox_inches='tight')
    fig.savefig(out_base + '.png', dpi=200, bbox_inches='tight')
    print('wrote %s.{pdf,png}' % out_base)


def plot_single(results_dir, out_dir, ylim=None, title=None):
    scen = by_scenario(load(results_dir))
    n = len(scen)
    fig, axes = plt.subplots(2, n, figsize=(3.0 * n, 5.2), squeeze=False, sharex='col', sharey='row')
    for i, (name, rows) in enumerate(scen.items()):
        top, bot = axes[0][i], axes[1][i]
        label = '%s\nC2M-%s / P2M-%s' % (name, rows[0]['c2m'], rows[0]['p2m'])
        top.set_title(label, color=INK, fontsize=9)
        cores = [r['c2m_cores'] for r in rows]
        pos = {c: k for k, c in enumerate(cores)}  # evenly spaced like the paper's core axis
        for j, (key, lab) in enumerate((('c2m_degradation', 'C2M'), ('p2m_degradation', 'P2M'))):
            x, y = _series(rows, key)
            x = [pos[c] for c in x]
            if x:
                top.plot(x, y, color=SERIES[j], marker=MARKERS[j], label=lab)
                top.annotate(lab, (x[-1], y[-1]), xytext=(4, 0), textcoords='offset points',
                             color=INK, va='center', fontsize=8)
        top.axhline(1.0, color=MUTED, linewidth=0.8)
        top.set_ylim(*(ylim or (0.9, None)))
        if i == 0:
            top.set_ylabel('Degradation\n(isolated / colocated)')

        # Colocated app throughput, stacked: C2M (MB/s -> GB/s) then P2M.
        xs = list(range(len(rows)))
        c2m = [(_num(r, 'c2m_coloc_MBps') or 0) / 1e3 for r in rows]
        p2m = [_num(r, 'p2m_coloc_GBps') or 0 for r in rows]
        w = 0.7
        bot.bar(xs, c2m, w, color=SERIES[0], label='C2M', edgecolor='white', linewidth=1)
        bot.bar(xs, p2m, w, bottom=c2m, color=SERIES[1], label='P2M', edgecolor='white', linewidth=1)
        mem = [(_num(r, 'coloc.mem_read_GBps'), _num(r, 'coloc.mem_write_GBps')) for r in rows]
        if all(a is not None and b is not None for a, b in mem):
            bot.plot(xs, [a + b for a, b in mem], color=INK, linestyle='--', linewidth=1,
                     marker='x', label='Memory (counters)')
        bot.set_xlabel('C2M cores')
        bot.set_xticks(xs)
        bot.set_xticklabels(['%d' % c for c in cores])
        if i == 0:
            bot.set_ylabel('Colocated throughput (GB/s)')
    # one shared legend below the figure, so nothing covers the data
    h0, l0 = axes[0][0].get_legend_handles_labels()
    h1, l1 = axes[1][0].get_legend_handles_labels()
    l0 = [l + ' degradation' for l in l0]
    l1 = [l + ' colocated throughput' if l in ('C2M', 'P2M') else l for l in l1]
    fig.legend(h0 + h1, l0 + l1, loc='lower center', ncol=5, fontsize=8, bbox_to_anchor=(0.5, -0.01))
    if title:
        fig.suptitle(title, color=INK, fontsize=10)
    fig.tight_layout(rect=(0, 0.06, 1, 1))
    save(fig, os.path.join(out_dir or results_dir, 'quadrants'))


def plot_compare(dirs, labels, out_dir):
    data = [by_scenario(load(d)) for d in dirs]
    names = [s for s in data[0] if all(s in d for d in data)]
    if not names:
        raise SystemExit('no scenario ids are shared by all results directories')
    fig, axes = plt.subplots(2, len(names), figsize=(3.0 * len(names), 4.8), squeeze=False, sharex='col')
    for i, name in enumerate(names):
        for row, key, what in ((0, 'c2m_degradation', 'C2M'), (1, 'p2m_degradation', 'P2M')):
            ax = axes[row][i]
            for j, (d, lab) in enumerate(zip(data, labels)):
                x, y = _series(d[name], key)
                if x:
                    ax.plot(x, y, color=SERIES[j % len(SERIES)], marker=MARKERS[j % len(MARKERS)], label=lab)
            ax.axhline(1.0, color=MUTED, linewidth=0.8)
            ax.set_ylim(bottom=0.9)
            if row == 0:
                ax.set_title(name, color=INK, fontsize=9)
            if i == 0:
                ax.set_ylabel('%s degradation' % what)
            if row == 1:
                ax.set_xlabel('C2M cores')
    axes[0][0].legend(loc='upper left')
    fig.tight_layout()
    save(fig, os.path.join(out_dir or '.', 'compare'))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('dirs', nargs='+', help='results directories (after hcs analyze)')
    p.add_argument('--compare', action='store_true', help='overlay several platforms')
    p.add_argument('--labels', help='comma-separated legend labels for --compare')
    p.add_argument('--out', help='output directory')
    p.add_argument('--ylim', help='degradation axis range LO,HI (use the same for every platform to compare)')
    p.add_argument('--title', help='figure title (single-run mode)')
    a = p.parse_args()
    if len(SERIES) < len(a.dirs):
        raise SystemExit('at most %d platforms per comparison plot' % len(SERIES))
    if a.compare:
        labels = a.labels.split(',') if a.labels else [os.path.basename(d.rstrip('/')) for d in a.dirs]
        plot_compare(a.dirs, labels, a.out)
    else:
        ylim = tuple(float(v) for v in a.ylim.split(',')) if a.ylim else None
        for d in a.dirs:
            plot_single(d, a.out, ylim, a.title)


if __name__ == '__main__':
    main()
