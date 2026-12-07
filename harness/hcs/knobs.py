"""System knobs that affect measurements: frequency governor, boost, hardware prefetchers,
THP, NUMA balancing, and where the experiment NIC's interrupts run (nic_irqs).

Boost uses cpufreq when the machine has a driver, else the platform's optional boost_msr
(e.g. AMD HWCR bit 25 on nodes without _CPC). Prefetch uses the platform's prefetch_msr.

This is the ONLY module that writes system state. Every change is computed as
a plan first; nothing is written unless the caller passes apply=True (the CLI
requires --yes). Original values are saved so `hcs knobs restore` can undo.

Experiment runs never call apply(); they only call check() to verify that the
machine is in the state the experiment spec expects.
"""

import glob
import os
import subprocess

from .util import capture, log, parse_cpulist, read_file, read_json, write_json

SYS_CPU = '/sys/devices/system/cpu'


def _cpus():
    return parse_cpulist(read_file(SYS_CPU + '/online', ''))


# ---- individual knobs -------------------------------------------------------
# Each knob has read() -> current value (or None if unsupported) and
# writes(value) -> list of (path_or_cmd, value) actions.

def _governor_read():
    vals = {read_file('%s/cpu%d/cpufreq/scaling_governor' % (SYS_CPU, c)) for c in _cpus()}
    vals.discard(None)
    if not vals:
        return None
    return vals.pop() if len(vals) == 1 else 'mixed'


def _governor_writes(value):
    return [('%s/cpu%d/cpufreq/scaling_governor' % (SYS_CPU, c), value) for c in _cpus()
            if os.path.exists('%s/cpu%d/cpufreq/scaling_governor' % (SYS_CPU, c))]


def _boost_paths():
    """(path, value_meaning_off). intel_pstate uses no_turbo=1; cpufreq uses boost=0."""
    if os.path.exists(SYS_CPU + '/intel_pstate/no_turbo'):
        return [(SYS_CPU + '/intel_pstate/no_turbo', '1', '0')]
    if os.path.exists(SYS_CPU + '/cpufreq/boost'):
        return [(SYS_CPU + '/cpufreq/boost', '0', '1')]
    per_policy = sorted(glob.glob(SYS_CPU + '/cpufreq/policy*/boost'))
    return [(p, '0', '1') for p in per_policy]


def _boost_read():
    paths = _boost_paths()
    if not paths:
        return None
    states = {'off' if read_file(p) == off else 'on' for p, off, _ in paths}
    return states.pop() if len(states) == 1 else 'mixed'


def _boost_writes(value):
    return [(p, off if value == 'off' else on) for p, off, on in _boost_paths()]


def _thp_read():
    s = read_file('/sys/kernel/mm/transparent_hugepage/enabled')
    if not s or '[' not in s:
        return None
    return s.split('[')[1].split(']')[0]


def _thp_writes(value):
    return [('/sys/kernel/mm/transparent_hugepage/enabled', value)]


def _numa_balancing_read():
    return read_file('/proc/sys/kernel/numa_balancing')


def _numa_balancing_writes(value):
    return [('/proc/sys/kernel/numa_balancing', str(value))]


class PrefetchKnob:
    """Hardware prefetcher control through an MSR, configured per platform.

    Intel: MSR 0x1a4 (MISC_FEATURE_CONTROL), 0xf disables all four prefetchers.
    AMD Zen 3+: `hcs probe` suggests 0xc0000108 = 0x2f (PrefetchControl; not in AMD's public
    docs, confirmed on Zen 4 by the 1-core C2M-Read drop). ARM: no control.
    The class is a generic "MSR holds X for off / Y for on" knob, also used for boost_msr.
    """

    def __init__(self, cfg):
        self.cfg = cfg

    def read(self):
        if not self.cfg:
            return None
        out = capture(['rdmsr', '-a', '-x', self.cfg['msr']])
        if out is None:
            return 'unknown (needs msr-tools and the msr module)'
        vals = {int(v, 16) for v in out.split()}
        if vals == {int(self.cfg['disable'], 16)}:
            return 'off'
        if vals == {int(self.cfg['enable'], 16)}:
            return 'on'
        return 'raw:' + ','.join(hex(v) for v in sorted(vals))

    def writes(self, value):
        if not self.cfg:
            return []
        v = self.cfg['disable'] if value == 'off' else self.cfg['enable']
        return [(['wrmsr', '-a', self.cfg['msr'], v], None)]


class NicIrqKnob:
    """Where the experiment NIC's interrupts (and so its kernel RX processing) run.

    'p2m': every IRQ of the NIC is pinned to the platform's p2m_cpus, so kernel
    network processing never lands on a C2M core (otherwise TCP experiments
    measure softirq interference instead of memory contention).
    'spread': the IRQs may run anywhere (any other state reads as 'spread').
    IRQs are found in /proc/interrupts by the NIC's PCI address (mlx5:
    mlx5_comp0@pci:0000:41:00.0) or its interface name (ice/i40e: ice-<iface>-TxRx-0).
    """

    def __init__(self, platform_cfg):
        self.iface = (platform_cfg.get('nic') or {}).get('iface')
        self.p2m = platform_cfg.get('p2m_cpus') or []

    def irqs(self):
        if not self.iface or not os.path.exists('/sys/class/net/%s/device' % self.iface):
            return []
        pci = os.path.basename(os.path.realpath('/sys/class/net/%s/device' % self.iface))
        out = []
        for line in (read_file('/proc/interrupts', '') or '').splitlines():
            head = line.split(':', 1)[0].strip()
            if head.isdigit() and (pci in line or self.iface in line.split()[-1]):
                out.append(int(head))
        return out

    def read(self):
        irqs = self.irqs()
        if not irqs:
            return None
        allowed = set(self.p2m)
        for i in irqs:
            cpus = set(parse_cpulist(read_file('/proc/irq/%d/smp_affinity_list' % i, '')))
            if not cpus or not cpus <= allowed:
                return 'spread'
        return 'p2m'

    def writes(self, value):
        cpus = self.p2m if value == 'p2m' else _cpus()
        target = ','.join(str(c) for c in cpus)
        return [('/proc/irq/%d/smp_affinity_list' % i, target) for i in self.irqs()]


def knobs_for(platform_cfg):
    boost = (_boost_read, _boost_writes)
    if not _boost_paths() and platform_cfg.get('boost_msr'):
        # No cpufreq driver (e.g. AMD without _CPC): control boost through an MSR instead.
        # PrefetchKnob is a generic "MSR holds value X for off / Y for on" knob.
        boost = (PrefetchKnob(platform_cfg['boost_msr']).read, PrefetchKnob(platform_cfg['boost_msr']).writes)
    return {
        'governor': (_governor_read, _governor_writes),
        'boost': boost,
        'thp': (_thp_read, _thp_writes),
        'numa_balancing': (_numa_balancing_read, _numa_balancing_writes),
        'prefetch': (PrefetchKnob(platform_cfg.get('prefetch_msr')).read,
                     PrefetchKnob(platform_cfg.get('prefetch_msr')).writes),
        'nic_irqs': (NicIrqKnob(platform_cfg).read, NicIrqKnob(platform_cfg).writes),
    }


# ---- public API ---------------------------------------------------------------

def current(platform_cfg):
    return {name: r() for name, (r, _) in knobs_for(platform_cfg).items()}


def check(platform_cfg, expected):
    """Return list of (knob, expected, actual) mismatches. None = unsupported."""
    cur = current(platform_cfg)
    bad = []
    for k, want in (expected or {}).items():
        have = cur.get(k)
        if str(have) != str(want):
            bad.append((k, want, have))
    return bad


def plan(platform_cfg, desired):
    """List of (knob, current, desired, actions) for knobs that need changing."""
    ks = knobs_for(platform_cfg)
    out = []
    for name, want in desired.items():
        if name not in ks:
            raise ValueError('unknown knob %r (known: %s)' % (name, ', '.join(ks)))
        read, writes = ks[name]
        have = read()
        if have is None or str(have).startswith('unknown'):
            out.append((name, have, want, []))  # unsupported on this machine (or the MSR is unreadable)
        elif str(have) != str(want):
            out.append((name, have, want, writes(want)))
    return out


def _do(action):
    target, value = action
    if isinstance(target, list):
        subprocess.check_call(target)
        return
    try:
        with open(target, 'w') as f:
            f.write(str(value))
    except OSError as e:
        if not target.startswith('/proc/irq/'):
            raise
        # Kernel-managed IRQs refuse affinity changes; `knobs show` reports the result.
        log('    could not set %s: %s' % (target, e))


def apply(platform_cfg, desired, state_path, really=False):
    """Print the plan; write it only if really=True. Saves originals to state_path."""
    steps = plan(platform_cfg, desired)
    if not steps:
        log('all knobs already in the desired state')
        return steps
    for name, have, want, actions in steps:
        if not actions:
            log('%-15s unsupported here (wanted %s)' % (name, want))
            continue
        log('%-15s %s -> %s  (%d write%s)' % (name, have, want, len(actions), 's' * (len(actions) != 1)))
        for a in actions[:3]:
            log('    %s' % (' '.join(a[0]) if isinstance(a[0], list) else '%s <- %s' % a))
        if len(actions) > 3:
            log('    ... %d more' % (len(actions) - 3))
    if not really:
        log('dry run: nothing changed (pass --yes to apply)')
        return steps

    saved = read_json(state_path) if os.path.exists(state_path) else {}
    for name, have, want, actions in steps:
        if not actions:
            continue
        saved.setdefault(name, have)  # keep the very first original value
        for a in actions:
            _do(a)
    write_json(state_path, saved)
    log('applied; originals saved to %s' % state_path)
    return steps


def restore(platform_cfg, state_path, really=False):
    if not os.path.exists(state_path):
        log('no saved state at %s' % state_path)
        return []
    saved = read_json(state_path)
    restorable = {k: v for k, v in saved.items() if v not in (None, 'mixed') and not str(v).startswith(('raw:', 'unknown'))}
    skipped = set(saved) - set(restorable)
    for k in skipped:
        log('%s: original value %r cannot be restored automatically' % (k, saved[k]))
    steps = apply(platform_cfg, restorable, state_path + '.restore-scratch', really=really)
    if really:
        os.remove(state_path)
        if os.path.exists(state_path + '.restore-scratch'):
            os.remove(state_path + '.restore-scratch')
    return steps
