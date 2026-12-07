#!/usr/bin/env python3
"""Results figures for the report (ACM acmart, grayscale-legible, Linux Libertine).

    python3 scripts/paper_figures.py            # from harness/; writes figures/*.pdf (+ .png previews)

Reads only summary.csv files under results/ and results/compare-1204/share.csv
(P2M DRAM share against theoretical peaks). Numbers match results/compare-1204/numbers.md.
"""

import csv
import os
import sys

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
RES = os.path.join(HERE, '..', 'results')
OUT = os.path.join(HERE, '..', 'figures')

COL_W = 3.33   # acmart sigconf column width, inches
TXT_W = 7.0    # text width

plt.rcParams.update({
    'font.family': 'serif',
    'font.serif': ['Linux Libertine O', 'Linux Libertine', 'DejaVu Serif'],
    'font.size': 8, 'axes.labelsize': 8, 'axes.titlesize': 8,
    'xtick.labelsize': 7, 'ytick.labelsize': 7, 'legend.fontsize': 7,
    'axes.spines.top': False, 'axes.spines.right': False,
    'axes.linewidth': 0.6, 'xtick.major.width': 0.6, 'ytick.major.width': 0.6,
    'axes.grid': True, 'grid.color': '0.88', 'grid.linewidth': 0.5,
    'lines.linewidth': 1.2, 'lines.markersize': 4,
    'legend.frameon': False, 'pdf.fonttype': 42, 'savefig.bbox': 'tight',
    'savefig.pad_inches': 0.02,
})

# Experiment directories (short names as in results/compare-1204/numbers.md).
D = {
    'sm110p': 'sm110p/sm110p-10s10615/quadrants-storage-wide-sm110p-node1-20261115-140741',
    'sm220u': 'sm220u/sm220u-10s10535/sweep-p2m-max-sm220u-node0-20261120-013439',
    'sm220u-rdma': 'sm220u/sm220u-10s10535/sweep-rdma-sm220u-node0-20261119-195245',
    'm510': 'm510/ms0837/sweep-p2m-max-m510-node0-20261118-162714',
    'amd3c': 'r6615c/clnode331/sweep-p2m-max-fine-r6615c-node0-20261125-105157',
    'amd3b': 'r6615b/clnode378/sweep-p2m-max-r6615b-node0-20261118-115733',
    'amdsock': 'r6615/clnode368/quadrants-storage-wide-r6615-node1-20261116-144258',
    'm400': 'm400/ms0622/quadrants-rdma-m400-m400-node0-20261117-083141',
    'amd3c-rdma': 'r6615c/clnode331/sweep-rdma-lite-r6615c-node0-20261125-183230',
    'amd3b-rdma': 'r6615b/clnode378/sweep-rdma-lite-r6615b-node0-20261118-150619',
    'gapbs': 'r6615c/clnode331/gapbs-p2m-r6615c-node0-20261125-151831',
}

# Platform styles: identity by marker + line style, grayscale only.
# Colors: validated categorical palette (CVD-safe in this order); each platform keeps its color in
# every figure, and markers + line styles keep lines distinguishable in grayscale print.
C_BLUE, C_ORANGE, C_AQUA, C_YELLOW, C_MAGENTA, C_GREEN = (
    '#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17')
PLAT = [  # key, label, color, marker, linestyle, filled
    ('amd3c',   'AMD Zen 4, 3-ch',      C_BLUE,    'D', '-',  True),
    ('sm220u',  'Intel ICX (sm220u)',   C_ORANGE,  's', '--', True),
    ('sm110p',  'Intel ICX (sm110p)',   C_AQUA,    'o', '-',  True),
    ('m510',    'Intel BDW-DE (m510)',  C_YELLOW,  '^', '--', True),
    ('m400',    'ARM X-Gene (m400)',    C_MAGENTA, 'X', ':',  True),
    ('amdsock', 'AMD Zen 4, socket',    C_GREEN,   'v', '-.', False),
]
CORE_TICKS = [1, 2, 4, 8, 12, 16, 24]


def core_axis(ax):
    # log2 spacing spreads the crowded 1-4 core region where every platform has points
    ax.set_xscale('log', base=2)
    ax.set_xticks(CORE_TICKS)
    ax.set_xticklabels([str(t) for t in CORE_TICKS])
    ax.minorticks_off()
    ax.set_xlim(0.85, 28)


def load(key):
    rows = []
    with open(os.path.join(RES, D[key], 'summary.csv')) as f:
        for r in csv.DictReader(f):
            r['q'] = r.get('quadrant') or r['scenario'][:2]
            r['cores'] = int(r['c2m_cores']) if r.get('c2m_cores') else None
            rows.append(r)
    return rows


def series(rows, q, col, level=None, scenario=None):
    pts = []
    for r in rows:
        if r['q'] != q or r['cores'] is None or not r.get(col):
            continue
        if level is not None and r.get('level') != level:
            continue
        if scenario is not None and r['scenario'] != scenario:
            continue
        pts.append((r['cores'], float(r[col])))
    return sorted(pts)


def save(fig, name):
    os.makedirs(OUT, exist_ok=True)
    fig.savefig(os.path.join(OUT, name + '.pdf'))
    fig.savefig(os.path.join(OUT, name + '.png'), dpi=200)
    plt.close(fig)
    print('wrote', os.path.join(OUT, name + '.pdf'))


def style(ax, xlabel=None, ylabel=None):
    if xlabel:
        ax.set_xlabel(xlabel)
    if ylabel:
        ax.set_ylabel(ylabel)
    ax.tick_params(length=2)


def fig_quadrants(col, name, ylabel, ylim):
    """F2 (C2M) and the P2M companion: slowdown vs C2M cores, Q1-Q4, every platform."""
    data = {k: load(k) for k, *_ in PLAT}
    fig, axes = plt.subplots(1, 4, figsize=(TXT_W, 2.15), sharey=True)
    titles = {'q1': 'Q1: C2M-Read, P2M-Write', 'q2': 'Q2: C2M-Read, P2M-Read',
              'q3': 'Q3: C2M-ReadWrite, P2M-Write', 'q4': 'Q4: C2M-ReadWrite, P2M-Read'}
    for ax, q in zip(axes, ['q1', 'q2', 'q3', 'q4']):
        for k, label, c, m, ls, filled in PLAT:
            pts = series(data[k], q, col)
            if not pts:
                continue
            x, y = zip(*pts)
            ax.plot(x, y, color=c, marker=m, linestyle=ls, label=label, linewidth=1.4,
                    markersize=4.5, markerfacecolor=c if filled else 'white', markeredgecolor=c,
                    markeredgewidth=0.9)
        ax.axhline(1.0, color='0.35', linewidth=0.6, zorder=0)
        ax.set_title(titles[q])
        core_axis(ax)
        style(ax, 'C2M cores', ylabel if q == 'q1' else None)
    axes[0].set_ylim(*ylim)
    h, lab = axes[0].get_legend_handles_labels()
    fig.legend(h, lab, loc='upper center', ncol=6, bbox_to_anchor=(0.5, 1.03),
               handlelength=2.2, columnspacing=1.2)
    fig.tight_layout(rect=(0, 0, 1, 0.93), w_pad=0.6)
    save(fig, name)


def fig_share():
    """F3: C2M slowdown at 1 C2M core vs P2M DRAM share (theoretical peak), Q1/Q3."""
    # Same point set as the fit in results/compare-1204/numbers.md (in_fit_set == 1:
    # Q1/Q3, P2M-Write, 1 C2M core, Intel + AMD 3-ch), plus AMD socket-wide held out.
    keymap = {'sm110p': 'sm110p', 'sm220u': 'sm220u', 'm510': 'm510',
              'AMD 3ch': 'amd3c', 'AMD socket': 'amdsock'}
    pts, fitx, fity = {}, [], []
    with open(os.path.join(RES, 'compare-1204', 'share.csv')) as f:
        for r in csv.DictReader(f):
            key = keymap.get(r['platform'])
            in_fit = r['in_fit_set'] == '1'
            held_out = (key == 'amdsock' and r['cores'] == '1' and r['quadrant'] in ('q1', 'q3')
                        and r['p2m_direction'] == 'P2M-Write' and r['p2m_share'])
            if not (in_fit or held_out):
                continue
            x, y = float(r['p2m_share']), float(r['c2m_slowdown'])
            pts.setdefault((key, r['quadrant']), []).append((x, y))
            if in_fit:
                fitx.append(x)
                fity.append(y)
    fig, ax = plt.subplots(figsize=(COL_W, 2.3))
    for k, label, c, m, ls, filled in PLAT:
        for q in ('q1', 'q3'):
            p = pts.get((k, q), [])
            if not p:
                continue
            x, y = zip(*p)
            ax.plot(x, y, linestyle='none', marker=m, color=c,
                    markerfacecolor=(c if q == 'q1' else 'white'), markeredgecolor=c,
                    label=label if q == 'q1' else None)
    n = len(fitx)
    mx, my = sum(fitx) / n, sum(fity) / n
    b = sum((a - mx) * (v - my) for a, v in zip(fitx, fity)) / sum((a - mx) ** 2 for a in fitx)
    a0 = my - b * mx
    ss_res = sum((v - (a0 + b * a)) ** 2 for a, v in zip(fitx, fity))
    ss_tot = sum((v - my) ** 2 for v in fity)
    xs = [0, 0.2]
    ax.plot(xs, [a0 + b * v for v in xs], color='0.5', linestyle='--', linewidth=0.8,
            label='fit (Intel, AMD 3-ch): $R^2$=%.2f' % (1 - ss_res / ss_tot))
    style(ax, 'P2M DRAM share of theoretical peak', 'C2M slowdown (1 C2M core)')
    ax.set_xlim(-0.005, 0.2)
    ax.legend(loc='upper center', bbox_to_anchor=(0.5, -0.22), ncol=2, handletextpad=0.3,
              columnspacing=0.8)
    ax.text(0.02, 0.96, 'filled: Q1, open: Q3', transform=ax.transAxes, ha='left', va='top', fontsize=6.5)
    save(fig, 'share')
    print('  fit: slowdown = %.4f + %.3f x share, n=%d' % (a0, b, n))


def fig_load():
    """F4: C2M slowdown vs RDMA-write rate (Q1), AMD 3-ch vs Intel sm220u (DDIO)."""
    amd = load('amd3c-rdma')
    intel = load('sm220u-rdma')
    rate = {'g25': 25, 'g50': 50, 'g75': 75, 'max': 100}
    fig, ax = plt.subplots(figsize=(COL_W, 2.0))
    for rows, name, c, cores_list, m in ((amd, 'AMD 3-ch', C_BLUE, (1, 8, 16), 'D'),
                                         (intel, 'Intel sm220u', C_ORANGE, (1, 8, 12), 's')):
        for cores, ls in zip(cores_list, (':', '--', '-')):
            pts = sorted((rate[r['level']], float(r['c2m_degradation'])) for r in rows
                         if r['q'] == 'q1' and r['cores'] == cores and r['level'] in rate)
            if not pts:
                continue
            x, y = zip(*pts)
            ax.plot(x, y, color=c, marker=m, linestyle=ls,
                    label='%s, %d core%s' % (name, cores, '' if cores == 1 else 's'))
    ax.axhline(1.0, color='0.3', linewidth=0.6)
    ax.set_xticks([25, 50, 75, 100])
    ax.set_xticklabels(['25', '50', '75', 'max'])
    style(ax, 'RDMA write rate (Gb/s)', 'Q1 C2M slowdown')
    ax.legend(loc='upper left', ncol=2, handletextpad=0.3, columnspacing=0.8)
    ax.set_ylim(0.98, 1.40)
    save(fig, 'load')


def fig_amd_step():
    """F5: AMD 3-ch P2M slowdown (Q3, Q4) and Q3 C2M slowdown vs cores, both node pairs."""
    c, b = load('amd3c'), load('amd3b')
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(COL_W, 1.9), sharex=True)
    for rows, pair, filled in ((c, 'pair 1', True), (b, 'pair 2', False)):
        for q, m, ls in (('q3', 'D', '-'), ('q4', 'o', '--')):
            pts = series(rows, q, 'p2m_degradation')
            x, y = zip(*pts)
            ax1.plot(x, y, color=C_BLUE if filled else '#84b9f3', marker=m, linestyle=ls,
                     markerfacecolor=(C_BLUE if filled else 'white'), markeredgecolor=C_BLUE if filled else '#2370cd',
                     label='%s, %s' % (q.upper(), pair))
        pts = series(rows, 'q3', 'c2m_degradation')
        x, y = zip(*pts)
        ax2.plot(x, y, color=C_BLUE if filled else '#84b9f3', marker='D', linestyle='-',
                 markerfacecolor=(C_BLUE if filled else 'white'), markeredgecolor=C_BLUE if filled else '#2370cd',
                 label='Q3, %s' % pair)
    for ax in (ax1, ax2):
        ax.axhline(1.0, color='0.3', linewidth=0.6)
        ax.set_xticks([1, 4, 8, 12, 16, 20, 24])  # linear: the step at 12-14 cores needs room
    style(ax1, 'C2M cores', 'P2M slowdown')
    style(ax2, 'C2M cores', 'Q3 C2M slowdown')
    ax1.set_ylim(0.95, 2.3)
    ax2.set_ylim(0.98, 1.4)
    h, lab = ax1.get_legend_handles_labels()
    fig.legend(h, lab, loc='upper center', ncol=4, bbox_to_anchor=(0.5, 1.06),
               handletextpad=0.3, columnspacing=0.8, fontsize=6.5)
    fig.tight_layout(rect=(0, 0, 1, 0.93), w_pad=0.8)
    save(fig, 'amd_step')


def fig_gapbs():
    """F6: GAPBS PageRank slowdown vs cores for the three P2M loads (AMD 3-ch)."""
    rows = load('gapbs')
    fig, ax = plt.subplots(figsize=(COL_W, 1.9))
    for sc, label, c, m, ls in (
            ('gapbs-w-max', 'P2M-Write max (NVMe + RDMA writes)', C_BLUE, 's', '-'),
            ('gapbs-r-max', 'P2M-Read max (NVMe + RDMA reads)', '#84b9f3', 'o', '--'),
            ('gapbs-fio', 'P2M-Write, storage only', C_BLUE, '^', ':')):
        pts = sorted((r['cores'], float(r['c2m_degradation'])) for r in rows if r['scenario'] == sc)
        x, y = zip(*pts)
        ax.plot(x, y, color=c, marker=m, linestyle=ls, label=label)
    ax.axhline(1.0, color='0.3', linewidth=0.6)
    ax.set_xticks([1, 4, 8, 12, 16, 20, 24])
    style(ax, 'GAPBS cores (threads)', 'GAPBS slowdown')
    ax.set_ylim(0.98, 1.62)
    ax.legend(loc='upper left', handletextpad=0.3)
    save(fig, 'gapbs')


if __name__ == '__main__':
    figs = {
        'quadrants_c2m': lambda: fig_quadrants('c2m_degradation', 'quadrants_c2m', 'C2M slowdown', (0.97, 1.5)),
        'quadrants_p2m': lambda: fig_quadrants('p2m_degradation', 'quadrants_p2m', 'P2M slowdown', (0.95, 2.3)),
        'share': fig_share, 'load': fig_load, 'amd_step': fig_amd_step, 'gapbs': fig_gapbs}
    for name in sys.argv[1:] or list(figs):
        figs[name]()
