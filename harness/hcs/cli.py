"""Command line: python3 -m hcs <command> ...

  probe     read-only: describe this machine, suggest a platform config
  knobs     show / apply / restore system knobs (apply and restore need --yes)
  run       print the plan for an experiment; execute it only with --yes
  queue     run several experiments unattended on one node (plan unless --yes)
  reparse   rebuild result.json files from a results directory's saved logs
  analyze   build summary.csv from a results directory
"""

import argparse
import json
import os
import re
import sys
import time

from . import analyze, campaign, experiment, knobs, sysinfo
from .util import capture, read_json, write_json


def cmd_probe(args):
    snap = sysinfo.snapshot()
    cpu = snap['cpu']
    print('%s  %s (%s)  %d socket(s), %d cores, %d cpus, ISA: %s'
          % (snap['hostname'], cpu['model_name'], cpu['vendor_class'], cpu['sockets'],
             cpu['physical_cores'], cpu['online_cpus'], ' '.join(cpu['isa']) or '-'))
    for n, info in snap['numa'].items():
        print('  NUMA %d: package %s, %s GB, cpus %s'
              % (n, info['package'], info['mem_total_gb'], info['primary_cpus']))
    for d in snap['nvme']:
        print('  NVMe %-14s numa=%s %s GB %s link=%s x%s%s'
              % (d['dev'], d['numa_node'], d['size_gb'], d['model'], d['link_speed'], d['link_width'],
                 '  IN USE (mounted/holder)' if d['in_use'] else ''))
    for n in snap['nics']:
        print('  NIC  %-14s numa=%s %s Mb/s driver=%s rdma=%s ip=%s'
              % (n['iface'], n['numa_node'], n['speed_mbps'], n['driver'], n['rdma_devices'] or '-', n['ipv4']))
    print('  PMUs: %s' % ', '.join(p for p in snap['pmus'] if not p.startswith(('breakpoint', 'software', 'tracepoint', 'kprobe', 'uprobe'))))
    print('  tunables: %s' % json.dumps({k: v for k, v in snap['tunables'].items() if k != 'cmdline'}))
    print('  tools: %s' % ', '.join('%s=%s' % (k, 'yes' if v else 'MISSING') for k, v in snap['tools'].items()))

    if args.perf_list:
        out = capture(['perf', 'list', '--no-desc'], timeout=60) or ''
        pat = re.compile(r'imc|cas_count|rpq|wpq|tor_|cha|iio|irp|umc|df|dram|mab|l1d_pend|fill|'
                         r'ls_|mem_access|bus_|ll_cache|pcie|data_beats|dmnd', re.I)
        print('\nperf events matching memory/uncore keywords:')
        for line in out.splitlines():
            if pat.search(line):
                print('  ' + line.strip())

    if args.json:
        write_json(args.json, snap)
        print('\nsnapshot written to %s' % args.json)
    if args.out:
        if os.path.exists(args.out) and not args.force:
            sys.exit('%s exists; pass --force to overwrite' % args.out)
        write_json(args.out, sysinfo.suggest_platform(snap, args.node, args.name))
        print('\nsuggested platform config written to %s -- review every field before running' % args.out)


def _parse_sets(pairs):
    out = {}
    for p in pairs or []:
        k, v = p.split('=', 1)
        out[k] = v
    return out


def cmd_knobs(args):
    plat = read_json(args.platform)
    state = args.state or os.path.join(experiment.harness_dir(), '.knobs-saved-%s.json' % plat['name'])
    if args.action == 'show':
        for k, v in knobs.current(plat).items():
            print('%-15s %s' % (k, 'unsupported/not configured' if v is None else v))
        return
    if args.action == 'apply':
        desired = {}
        if args.from_spec:
            desired.update(experiment.load_spec(args.from_spec).get('expect_system', {}))
        desired.update(_parse_sets(args.set))
        if not desired:
            sys.exit('nothing to apply: use --set knob=value or --from-spec')
        knobs.apply(plat, desired, state, really=args.yes)
    elif args.action == 'restore':
        knobs.restore(plat, state, really=args.yes)


def cmd_run(args):
    experiment.run_experiment(args.spec, args.platform, out_dir=args.out, resume=args.resume,
                              really=args.yes, ignore_expect=args.ignore_expect, only=args.only,
                              redo_failed=args.redo_failed)


def cmd_queue(args):
    deadline = None
    if args.deadline:
        deadline = campaign.parse_deadline(args.deadline)
    if args.stop_after_hours:
        deadline = time.time() + args.stop_after_hours * 3600
    c = campaign.Campaign(args.queue, deadline=deadline, ignore_expect=args.ignore_expect)
    c.run() if args.yes else c.plan()


def cmd_reparse(args):
    experiment.reparse_experiment(args.results, preset_path=args.preset)


def cmd_check_counters(args):
    ok = analyze.check_counters(args.results)
    sys.exit(0 if ok else 1)


def cmd_remote(args):
    from . import remote
    remote.main(args)


def cmd_analyze(args):
    rows, bad = analyze.summarize(args.results)
    analyze.print_table(rows, bad)
    print('\nwrote %s' % os.path.join(args.results, 'summary.csv'))


def main(argv=None):
    p = argparse.ArgumentParser(prog='hcs', description='Host contention study harness')
    sub = p.add_subparsers(dest='command')
    sub.required = True

    sp = sub.add_parser('probe', help='describe this machine (read-only)')
    sp.add_argument('--out', help='write a suggested platform config here')
    sp.add_argument('--node', type=int, help='NUMA node to use (default: the one with free NVMe)')
    sp.add_argument('--name', help='platform name used in result folders, e.g. sm110p-node0')
    sp.add_argument('--json', help='also dump the full snapshot as JSON')
    sp.add_argument('--perf-list', action='store_true', help='list perf events relevant to the counter presets')
    sp.add_argument('--force', action='store_true')
    sp.set_defaults(fn=cmd_probe)

    sp = sub.add_parser('knobs', help='show/apply/restore governor, boost, prefetch, THP, NUMA balancing, NIC IRQs')
    sp.add_argument('action', choices=['show', 'apply', 'restore'])
    sp.add_argument('--platform', required=True)
    sp.add_argument('--set', action='append', metavar='KNOB=VALUE',
                    help='e.g. governor=performance boost=off prefetch=off thp=never numa_balancing=0')
    sp.add_argument('--from-spec', help='apply the expect_system block of an experiment spec')
    sp.add_argument('--state', help='where original values are saved (default harness/.knobs-saved-<name>.json)')
    sp.add_argument('--yes', action='store_true', help='actually write (default is a dry run)')
    sp.set_defaults(fn=cmd_knobs)

    sp = sub.add_parser('run', help='plan (default) or execute (--yes) an experiment')
    sp.add_argument('spec')
    sp.add_argument('--platform', required=True)
    sp.add_argument('--out', help='results directory (default harness/results/<name>-<platform>-<time>)')
    sp.add_argument('--resume', help='existing results directory; skips runs that already have result.json')
    sp.add_argument('--only', help='comma list of modes/scenarios/run ids, e.g. q1,c2m_iso')
    sp.add_argument('--ignore-expect', action='store_true', help='warn instead of abort on knob mismatches')
    sp.add_argument('--redo-failed', action='store_true',
                    help='with --resume: re-run runs whose result.json has errors (old run dir is kept as *.failed-*)')
    sp.add_argument('--yes', action='store_true', help='actually run (default prints the plan)')
    sp.set_defaults(fn=cmd_run)

    sp = sub.add_parser('queue', help='run a queue of experiments unattended (plan unless --yes)')
    sp.add_argument('queue', help='queue file, e.g. configs/queues/sm110p-node0.json')
    sp.add_argument('--deadline', help='override: ISO time with UTC offset, e.g. 2026-11-16T03:30:00-05:00')
    sp.add_argument('--stop-after-hours', type=float, help='override: stop starting runs after this many hours')
    sp.add_argument('--ignore-expect', action='store_true', help='warn instead of abort on knob mismatches')
    sp.add_argument('--yes', action='store_true', help='actually run (default prints the plan)')
    sp.set_defaults(fn=cmd_queue)

    sp = sub.add_parser('reparse', help='rebuild result.json files from saved logs (no measurement)')
    sp.add_argument('results')
    sp.add_argument('--preset', help='use this counter preset instead of the copy saved with the results '
                    '(e.g. after fixing a derived formula); it is saved as the results\' new counter_preset.json')
    sp.set_defaults(fn=cmd_reparse)

    sp = sub.add_parser('check-counters', help='pilot check: counter memory bandwidth vs app throughput')
    sp.add_argument('results')
    sp.set_defaults(fn=cmd_check_counters)

    sp = sub.add_parser('remote', help='laptop side: drive both CloudLab nodes of a session')
    sp.add_argument('session', help='session file, e.g. sessions/test.json')
    sp.add_argument('step', choices=['bootstrap', 'prep', 'pilot', 'launch', 'watch', 'status'])
    sp.add_argument('--yes', action='store_true', help='actually do it (default prints what would happen)')
    sp.set_defaults(fn=cmd_remote)

    sp = sub.add_parser('analyze', help='summarize a results directory')
    sp.add_argument('results')
    sp.set_defaults(fn=cmd_analyze)

    args = p.parse_args(argv)
    args.fn(args)
