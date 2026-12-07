"""Expand an experiment spec into runs, check preconditions, and execute them.

A spec (configs/experiments/*.json) lists scenarios, each pairing a C2M load
with a P2M load. The P2M load is one source or a list of sources run together
(e.g. storage + RDMA). A scenario may also list "p2m_levels" to sweep P2M
intensity; each level becomes its own scenario "<id>-<label>" (fields quadrant
and level record where it came from):
  "p2m_levels": [{"label": "d1", "set": {"devices": 1}},       # merged into the p2m source(s)
                 {"label": "g50", "set": {"rate_gbps": 50}},
                 {"label": "both", "p2m": [{...}, {...}]}]     # or a full replacement
For every scenario and C2M core count we run:
  c2m_iso  the C2M load alone          (shared across scenarios with the same C2M load)
  p2m_iso  the P2M load alone          (shared across scenarios with the same P2M load)
  coloc    both together
so degradation = isolated throughput / colocated throughput, as in the paper.

Without --yes, `hcs run` only prints the plan and every command it would run.
"""

import copy
import glob
import json
import os
import random
import shutil
import signal
import time

from . import counters, knobs, sysinfo, workloads
from .util import capture, log, read_json, shell_join, write_json

DEFAULT_TIMING = {'warmup_s': 10, 'measure_s': 60, 'cooldown_s': 10, 'settle_s': 2, 'rest_s': 5}


def harness_dir():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_spec(path):
    spec = read_json(path)
    spec.setdefault('repetitions', 1)
    spec.setdefault('shuffle', True)
    spec.setdefault('seed', 0)
    spec.setdefault('isolated', True)
    spec['timing'] = dict(DEFAULT_TIMING, **spec.get('timing', {}))
    spec.setdefault('counters', {'enabled': True, 'slot_s': 5})
    defaults = spec.get('c2m_defaults', {})
    for sc in spec['scenarios']:
        if sc.get('c2m'):
            sc['c2m'] = dict(defaults, **sc['c2m'])
    expand_levels(spec)
    return spec


def _merge_level(p2m, level):
    if 'p2m' in level:
        return copy.deepcopy(level['p2m'])
    upd = level.get('set', {})
    if isinstance(p2m, list):
        if isinstance(upd, list):  # one override dict per source
            if len(upd) != len(p2m):
                raise ValueError('level %r: "set" has %d entries for %d P2M sources'
                                 % (level['label'], len(upd), len(p2m)))
            return [dict(src, **u) for src, u in zip(p2m, upd)]
        return [dict(src, **upd) for src in p2m]
    return dict(p2m, **upd)


def expand_levels(spec):
    """Turn scenarios with p2m_levels into one scenario per level (idempotent)."""
    out = []
    for sc in spec['scenarios']:
        levels = sc.get('p2m_levels')
        if not levels:
            out.append(sc)
            continue
        for lv in levels:
            s = {k: copy.deepcopy(v) for k, v in sc.items() if k != 'p2m_levels'}
            s.update(id='%s-%s' % (sc['id'], lv['label']), quadrant=sc.get('quadrant', sc['id']),
                     level=lv['label'], p2m=_merge_level(sc.get('p2m'), lv))
            out.append(s)
    spec['scenarios'] = out
    return spec


def expand(spec):
    """Return the ordered list of runs (dicts) for all repetitions."""
    unique = {}

    def add(rid, **kw):
        unique.setdefault(rid, dict({'id': rid, 'ncores': 0, 'c2m': None, 'p2m': None, 'probe': None}, **kw))

    for sc in spec['scenarios']:
        c2m, p2m, probe = sc.get('c2m'), sc.get('p2m'), sc.get('probe')
        counts = sc.get('c2m_core_counts', spec.get('c2m_core_counts', [1]))
        if c2m and (p2m or probe):
            for n in counts:
                add('%s-coloc-c%d' % (sc['id'], n), mode='coloc', scenario=sc['id'], ncores=n,
                    c2m=c2m, p2m=p2m, probe=probe)
        if not spec['isolated'] and c2m and (p2m or probe):
            continue
        # Baselines. The latency probe rides along with the P2M baseline, and also
        # gets a probe-only baseline so both "C2M only" and "P2M only" effects show.
        if c2m:
            for n in counts:
                add('%s-iso-c%d' % (workloads.c2m_key(c2m), n), mode='c2m_iso', ncores=n, c2m=c2m)
        if p2m:
            rid = '%s-iso' % workloads.p2m_key(p2m)
            add(rid + ('-probe' if probe else ''), mode='p2m_iso', p2m=p2m, probe=probe)
        if probe:
            add('probe-%s-iso' % probe.get('name', 'sockperf'), mode='probe_only', probe=probe)

    runs = []
    rng = random.Random(spec['seed'])
    for rep in range(spec['repetitions']):
        batch = [dict(copy.deepcopy(r), rep=rep, run_id='%s-r%d' % (r['id'], rep)) for r in unique.values()]
        if spec['shuffle']:
            rng.shuffle(batch)
        runs.extend(batch)
    return runs


# ---- per-run command construction --------------------------------------------------


def build(run, spec, plat, preset):
    """All timed actions for one run: commands, counter windows, NIC snapshots."""
    t = spec['timing']
    W, M = t['warmup_s'], t['measure_s']
    items = []
    if run['c2m']:
        items += workloads.c2m_cmds(run['c2m'], run['ncores'], plat, t, harness_dir())
    if run['p2m']:
        items += workloads.p2m_cmds(run['p2m'], plat, t)
    if run.get('probe'):
        items += workloads.probe_cmds(run['probe'], plat, t)

    if preset and spec['counters'].get('enabled', True):
        slot = spec['counters'].get('slot_s', 5)
        start = W + t['settle_s']
        c2m_cpus = plat['c2m_cpus'][:run['ncores']] if run['c2m'] else []
        k = 0
        for g in preset['groups']:
            if g.get('scope') == 'c2m_cpus' and not c2m_cpus:
                continue
            if g.get('scope') == 'p2m_cpus' and not run['p2m']:
                continue
            cpus = counters.group_cpus(g, plat, c2m_cpus)
            items.append({'name': 'perf-' + g['name'], 'delay': start + k * slot, 'remote': False,
                          'log': 'perf-%s.log' % g['name'], 'group': g['name'],
                          'argv': counters.perf_argv(g, 'perf-%s.csv' % g['name'], slot - 0.5, cpus)})
            k += 1

    iface = plat.get('nic', {}).get('iface')
    if iface and (workloads.p2m_uses_nic(run['p2m']) or run.get('probe')):
        items.append({'name': 'nic-before', 'delay': W, 'action': 'nic_snapshot', 'file': 'nic-before.json'})
        items.append({'name': 'nic-after', 'delay': W + M, 'action': 'nic_snapshot', 'file': 'nic-after.json'})
    return sorted(items, key=lambda i: i['delay'])


def validate(spec, plat, preset):
    """Errors that block the whole experiment (all read-only checks)."""
    errors = []
    t = spec['timing']
    if preset and spec['counters'].get('enabled', True):
        need = t['settle_s'] + len(preset['groups']) * spec['counters'].get('slot_s', 5)
        if need > t['measure_s']:
            errors.append('counter groups need %ds but measure_s is %ds' % (need, t['measure_s']))
    overlap = set(plat['c2m_cpus']) & set(plat['p2m_cpus'])
    if overlap:
        errors.append('c2m_cpus and p2m_cpus overlap: %s' % sorted(overlap))
    binary = os.path.join(harness_dir(), plat.get('c2m_binary', 'c2m/c2m'))
    tools = {'numactl'}
    if preset and spec['counters'].get('enabled', True):
        tools.add('perf')
    for sc in spec['scenarios']:
        if sc.get('c2m'):
            n = max(sc.get('c2m_core_counts', spec.get('c2m_core_counts', [1])) or [0])
            if n > len(plat['c2m_cpus']):
                errors.append('%s: needs %d C2M cpus, platform lists %d' % (sc['id'], n, len(plat['c2m_cpus'])))
            if sc['c2m'].get('workload') == workloads.GAPBS:
                for f in workloads.gapbs_paths(sc['c2m'], harness_dir()):
                    if not os.path.exists(f):
                        errors.append('%s: %s missing (run scripts/setup_gapbs.sh --yes)' % (sc['id'], f))
                tools.add('stdbuf')
            elif not os.path.exists(binary):
                errors.append('C2M binary %s not built (run make in harness/c2m)' % binary)
        if sc.get('p2m'):
            errors += ['%s: %s' % (sc['id'], e) for e in workloads.p2m_preflight(sc['p2m'], plat)]
            tools.update(workloads.p2m_tools(sc['p2m']))
        if sc.get('probe'):
            tools.add('sockperf')
            if not plat.get('remote', {}).get('ssh'):
                errors.append('%s: latency probe needs remote.ssh' % sc['id'])
            pc = sc['probe'].get('dut_cpu', plat.get('probe_cpu'))
            if pc is None:
                errors.append('%s: latency probe needs platform probe_cpu (a core no load uses)' % sc['id'])
            elif pc in plat['c2m_cpus'] or pc in plat['p2m_cpus']:
                errors.append('%s: probe_cpu %s is also a C2M/P2M cpu' % (sc['id'], pc))
            rpc = plat.get('remote', {}).get('probe_cpu')
            if rpc is not None and rpc in plat.get('remote', {}).get('cpus', []):
                errors.append('%s: remote.probe_cpu %s is also a remote load cpu' % (sc['id'], rpc))
    for tool in sorted(tools):
        if not shutil.which(tool):
            errors.append('%s not found in PATH' % tool)
    return sorted(set(errors))


# ---- execution ------------------------------------------------------------------------


class Interrupted(Exception):
    pass


def execute_run(run, spec, plat, preset, rundir):
    from .util import ProcGroup
    t = spec['timing']
    total = t['warmup_s'] + t['measure_s'] + t['cooldown_s']
    items = build(run, spec, plat, preset)
    os.makedirs(rundir, exist_ok=True)
    meta = {'run': run, 'commands': [], 'started': time.time()}
    pg = ProcGroup()
    t0 = time.monotonic()
    interrupted = False

    def on_sigint(signum, frame):
        raise Interrupted()

    old = signal.signal(signal.SIGINT, on_sigint)
    try:
        for it in items:
            delay = t0 + it['delay'] - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            at = round(time.monotonic() - t0, 3)
            if it.get('action') == 'nic_snapshot':
                write_json(os.path.join(rundir, it['file']), workloads.nic_counters(plat['nic']['iface']))
                meta['commands'].append({'name': it['name'], 'at': at})
                continue
            argv = it['argv']
            if it['name'].startswith('perf-'):
                argv = [a if not a.endswith('.csv') else os.path.join(rundir, a) for a in argv]
            pg.spawn(it['name'], argv, os.path.join(rundir, it['log']))
            meta['commands'].append({'name': it['name'], 'at': at, 'remote': it.get('remote', False),
                                     'cmd': shell_join(argv)})
        pg.wait(t0 + total + 30)
    except Interrupted:
        interrupted = True
    finally:
        signal.signal(signal.SIGINT, old)
        stragglers = [p.name for p in pg.running()]
        if stragglers:
            log('killing processes still running: %s' % ', '.join(stragglers))
        pg.kill()
        pg.close()
    meta['finished'] = time.time()
    meta['exit_codes'] = {p.name: p.popen.returncode for p in pg.procs}
    meta['killed'] = stragglers
    write_json(os.path.join(rundir, 'meta.json'), meta)
    if interrupted:
        raise KeyboardInterrupt()
    return parse_run(run, spec, plat, preset, rundir, meta)


def parse_run(run, spec, plat, preset, rundir, meta):
    """Build result.json from the logs in rundir (also used by `hcs reparse`)."""
    items = build(run, spec, plat, preset)
    result = {'run_id': run['run_id'], 'mode': run['mode'], 'scenario': run.get('scenario'),
              'ncores': run['ncores'], 'rep': run['rep'], 'c2m': run['c2m'], 'p2m_spec': run['p2m'],
              'errors': []}
    cmds = [i for i in items if 'argv' in i]

    def section(name, fn):
        try:
            result[name] = fn()
        except Exception as e:  # keep going; one broken parser should not lose the run
            result[name] = None
            result['errors'].append('%s: %s' % (name, e))

    if run['c2m']:
        section('c2m_result', lambda: workloads.c2m_parse(rundir, [c for c in cmds if c['name'].startswith('c2m-')]))
    if run['p2m']:
        section('p2m_result', lambda: workloads.p2m_parse(rundir, cmds, run['p2m']))
    if run.get('probe'):
        section('probe_result', lambda: workloads.probe_parse(rundir, cmds))
    if os.path.exists(os.path.join(rundir, 'nic-after.json')):
        section('nic', lambda: workloads.nic_diff(read_json(os.path.join(rundir, 'nic-before.json')),
                                                    read_json(os.path.join(rundir, 'nic-after.json'))))
    if preset:
        def parse_counters():
            groups = {}
            for g in preset['groups']:
                path = os.path.join(rundir, 'perf-%s.csv' % g['name'])
                if os.path.exists(path):
                    groups[g['name']] = counters.parse_perf(path, g)
            consts = dict(preset.get('constants', {}))
            consts.update(plat.get('counter_constants', {}))
            write_json(os.path.join(rundir, 'counters.json'), groups)
            return {'derived': counters.derive(preset, groups, consts),
                    'totals': {k: g['totals'] for k, g in groups.items()},
                    'not_counted': {k: g['not_counted'] for k, g in groups.items() if g['not_counted']}}
        section('counters', parse_counters)
    ok_exit = {i['name']: i.get('ok_exit', []) for i in items if 'argv' in i}
    bad_exit = {k: v for k, v in meta['exit_codes'].items()
                if v not in (0, None) and k not in meta['killed'] and v not in ok_exit.get(k, [])}
    if bad_exit:
        result['errors'].append('nonzero exit: %s' % bad_exit)
    result['ok'] = not result['errors']
    write_json(os.path.join(rundir, 'result.json'), result)
    return result


def print_plan(runs, spec, plat, preset):
    """Print every run, and the full command timeline the first time each run appears."""
    t = spec['timing']
    per_run = t['warmup_s'] + t['measure_s'] + t['cooldown_s'] + t['rest_s']
    print('Experiment %s on %s: %d runs (%d repetition%s), ~%.1f h'
          % (spec['name'], plat['name'], len(runs), spec['repetitions'],
             's' * (spec['repetitions'] != 1), len(runs) * per_run / 3600.0))
    seen = set()
    for r in runs:
        print('  %-45s mode=%-10s cores=%d' % (r['run_id'], r['mode'], r['ncores']))
        if r['id'] in seen:
            continue
        seen.add(r['id'])
        for it in build(r, spec, plat, preset):
            where = 'remote' if it.get('remote') else 'local '
            what = it.get('action') or shell_join(it['argv'])
            print('      t=%5.1fs %s %s' % (it['delay'], where, what))


def clamp_core_counts(spec, plat):
    """Drop C2M core counts the platform cannot provide (e.g. the -wide sweep on a
    16-core node), so one spec works across machines of different sizes."""
    limit = len(plat['c2m_cpus'])
    holders = [spec] + [sc for sc in spec['scenarios'] if 'c2m_core_counts' in sc]
    for h in holders:
        counts = h.get('c2m_core_counts')
        if not counts:
            continue
        kept = [n for n in counts if n <= limit]
        if len(kept) != len(counts):
            log('platform has %d C2M cpus; dropping core counts %s%s'
                % (limit, [n for n in counts if n > limit], ' for ' + h['id'] if 'id' in h else ''))
            h['c2m_core_counts'] = kept


def clamp_p2m_levels(spec, plat):
    """Drop sweep levels that ask for more storage devices than the platform has (so one
    sweep spec works on 1-, 2-, 4- and 8-drive machines)."""
    have = len(plat.get('nvme_devices', []))
    kept = []
    for sc in spec['scenarios']:
        want = [s.get('devices') for s in workloads.p2m_sources(sc.get('p2m')) if s['kind'] == 'storage']
        if any(w and w > have for w in want):
            log('platform has %d storage devices; dropping %s' % (have, sc['id']))
            continue
        kept.append(sc)
    spec['scenarios'] = kept


def run_experiment(spec_path, platform_path, out_dir=None, resume=None, really=False,
                   ignore_expect=False, only=None, redo_failed=False, deadline=None, after_run=None):
    """Plan (really=False) or execute an experiment.

    deadline: epoch seconds; no run is started that would not finish before it.
    after_run: callable(out_dir) invoked after every finished run (used by the queue
    to copy results to persistent storage).
    Returns {'out', 'done', 'failed', 'stopped_at_deadline'} when executed, else None.
    """
    spec = load_spec(spec_path)
    plat = read_json(platform_path)
    clamp_core_counts(spec, plat)
    clamp_p2m_levels(spec, plat)
    preset = None
    if spec['counters'].get('enabled', True) and plat.get('counter_preset'):
        preset = counters.load_preset(os.path.join(harness_dir(), plat['counter_preset']))
        if not preset.get('verified'):
            log('WARNING: counter preset %s is not marked verified for this machine; '
                'check event names with `hcs probe --perf-list`' % plat['counter_preset'])
    runs = expand(spec)
    if only:
        keep = set(only.split(','))
        runs = [r for r in runs if r['mode'] in keep or r.get('scenario') in keep or r['id'] in keep]

    errors = validate(spec, plat, preset)
    mismatch = knobs.check(plat, spec.get('expect_system'))
    for k, want, have in mismatch:
        msg = 'system knob %s is %r, spec expects %r' % (k, have, want)
        errors.append(msg) if not ignore_expect else log('WARNING: ' + msg)

    if not really:
        print_plan(runs, spec, plat, preset)
        for e in errors:
            print('BLOCKER: ' + e)
        print('\nDry run only. Re-run with --yes to execute.')
        return None
    if errors:
        for e in errors:
            log('BLOCKER: ' + e)
        raise SystemExit(1)

    if resume:
        out = resume
    else:
        stamp = time.strftime('%Y%m%d-%H%M%S')
        out = out_dir or os.path.join(harness_dir(), 'results', '%s-%s-%s' % (spec['name'], plat['name'], stamp))
    os.makedirs(os.path.join(out, 'runs'), exist_ok=True)
    if not resume:
        write_json(os.path.join(out, 'spec.json'), spec)
        write_json(os.path.join(out, 'platform.json'), plat)
        if preset:
            write_json(os.path.join(out, 'counter_preset.json'), preset)
        snap = sysinfo.snapshot()
        snap['knobs'] = knobs.current(plat)
        snap['harness_git'] = (capture(['git', '-C', harness_dir(), 'rev-parse', 'HEAD']) or '').strip()
        snap['harness_dirty'] = bool((capture(['git', '-C', harness_dir(), 'status', '--porcelain']) or '').strip())
        write_json(os.path.join(out, 'system.json'), snap)
    log('results -> %s' % out)

    t = spec['timing']
    per_run = t['warmup_s'] + t['measure_s'] + t['cooldown_s'] + t['rest_s'] + 30
    done = failed = 0
    stopped = False
    for i, run in enumerate(runs):
        rundir = os.path.join(out, 'runs', run['run_id'])
        res_path = os.path.join(rundir, 'result.json')
        if os.path.exists(res_path):
            if not (redo_failed and not read_json(res_path).get('ok')):
                continue
            shutil.move(rundir, rundir + '.failed-%s' % time.strftime('%H%M%S'))
        if deadline and time.time() + per_run > deadline:
            log('deadline reached; not starting %s (resume later with --resume %s)' % (run['run_id'], out))
            stopped = True
            break
        log('[%d/%d] %s' % (i + 1, len(runs), run['run_id']))
        try:
            res = execute_run(run, spec, plat, preset, rundir)
        except KeyboardInterrupt:
            give_back(out)
            log('interrupted; resume later with: hcs run %s --platform %s --resume %s --yes'
                % (spec_path, platform_path, out))
            raise SystemExit(130)
        done += 1
        failed += 0 if res['ok'] else 1
        if after_run:
            give_back(out)
            after_run(out)
        summary = []
        if res.get('c2m_result'):
            unit = 'MTEPS' if res['c2m_result'].get('metric') == 'MTEPS' else 'MB/s'
            summary.append('c2m %.0f %s' % (res['c2m_result']['MBps'], unit))
        if res.get('p2m_result'):
            summary.append('p2m %.2f GB/s' % res['p2m_result']['GBps'])
        if res['errors']:
            summary.append('ERRORS: %s' % '; '.join(res['errors']))
        log('    ' + ', '.join(summary))
        time.sleep(spec['timing']['rest_s'])
    give_back(out)
    log('finished %d runs (%d with errors) -> %s' % (done, failed, out))
    return {'out': out, 'done': done, 'failed': failed, 'stopped_at_deadline': stopped}


def give_back(path):
    """Under sudo, hand the results tree back to the invoking user so that
    reparse/analyze/rsync work without root."""
    uid, gid = os.environ.get('SUDO_UID'), os.environ.get('SUDO_GID')
    if os.geteuid() != 0 or uid is None:
        return
    uid, gid = int(uid), int(gid or uid)
    for root, dirs, files in os.walk(path):
        for name in [root] + [os.path.join(root, n) for n in dirs + files]:
            os.lchown(name, uid, gid)


def reparse_experiment(results_dir, preset_path=None):
    """Re-run all parsers over the saved logs of a finished experiment (no measurement).

    By default the counter preset saved with the results is used, so reparsing reproduces the
    original numbers. preset_path substitutes a corrected preset (event names must still match
    the recorded perf CSVs; only derived formulas should differ) and replaces the saved copy,
    keeping the old one as counter_preset.json.orig."""
    spec = expand_levels(read_json(os.path.join(results_dir, 'spec.json')))
    plat = read_json(os.path.join(results_dir, 'platform.json'))
    saved = os.path.join(results_dir, 'counter_preset.json')
    if preset_path:
        preset = counters.load_preset(preset_path)
        if os.path.exists(saved) and not os.path.exists(saved + '.orig'):
            shutil.copy(saved, saved + '.orig')
        write_json(saved, preset)
        log('reparsing with %s (previous preset kept as counter_preset.json.orig)' % preset_path)
    else:
        preset = read_json(saved) if os.path.exists(saved) else None
    n_ok = n_bad = 0
    for meta_path in sorted(glob.glob(os.path.join(results_dir, 'runs', '*', 'meta.json'))):
        if '.failed-' in meta_path:
            continue
        meta = read_json(meta_path)
        res = parse_run(meta['run'], spec, plat, preset, os.path.dirname(meta_path), meta)
        if res['ok']:
            n_ok += 1
        else:
            n_bad += 1
            log('%s: %s' % (res['run_id'], '; '.join(res['errors'])))
    log('reparsed %d runs (%d ok, %d with errors)' % (n_ok + n_bad, n_ok, n_bad))


def describe(spec_path):
    spec = load_spec(spec_path)
    print(json.dumps([{k: r[k] for k in ('run_id', 'mode', 'ncores')} for r in expand(spec)], indent=1))
