"""Read-only discovery of the host: CPUs, NUMA, NVMe, NICs, PMUs and tunables.

Nothing in this module changes system state. It is used by `hcs probe` to
suggest a platform config and by every run to record a system snapshot next
to the results.
"""

import glob
import os
import platform as py_platform
import re

from .util import capture, parse_cpulist, read_file

SYS_CPU = '/sys/devices/system/cpu'
SYS_NODE = '/sys/devices/system/node'


def cpu_info():
    info = {'arch': py_platform.machine(), 'kernel': py_platform.release()}
    fields = {}
    text = read_file('/proc/cpuinfo', '')
    for line in text.splitlines():
        if ':' not in line:
            if fields:
                break  # first processor block is enough
            continue
        k, v = [x.strip() for x in line.split(':', 1)]
        fields.setdefault(k, v)
    info['vendor'] = fields.get('vendor_id') or fields.get('CPU implementer', 'unknown')
    info['model_name'] = fields.get('model name') or read_file(
        '/sys/firmware/devicetree/base/model', '') or fields.get('CPU part', 'unknown')
    info['family'] = fields.get('cpu family')
    info['model'] = fields.get('model')
    flags = set((fields.get('flags') or fields.get('Features') or '').split())
    info['isa'] = sorted(flags & {'avx2', 'avx512f', 'asimd', 'sve', 'sve2'})
    info['vendor_class'] = vendor_class(info['vendor'])

    cpus = parse_cpulist(read_file(SYS_CPU + '/online', ''))
    info['online_cpus'] = len(cpus)
    packages = set()
    cores = set()
    for c in cpus:
        pkg = read_file('%s/cpu%d/topology/physical_package_id' % (SYS_CPU, c))
        core = read_file('%s/cpu%d/topology/core_id' % (SYS_CPU, c))
        packages.add(pkg)
        cores.add((pkg, core))
    info['sockets'] = len(packages)
    info['physical_cores'] = len(cores)
    info['smt'] = read_file(SYS_CPU + '/smt/control')

    lscpu = capture(['lscpu'])
    if lscpu:
        for line in lscpu.splitlines():
            m = re.match(r'(L[123]\w* cache|NUMA node\(s\)|Model name|CPU max MHz|CPU min MHz):\s+(.*)', line)
            if m:
                info.setdefault('lscpu', {})[m.group(1)] = m.group(2).strip()
    return info


def vendor_class(vendor):
    v = (vendor or '').lower()
    if 'intel' in v:
        return 'intel'
    if 'amd' in v:
        return 'amd'
    if v.startswith('0x41') or 'arm' in v:  # 0x41 = ARM Ltd implementer
        return 'arm'
    if os.uname().machine in ('aarch64', 'arm64'):  # other implementers: 0x50 APM (m400), 0xc0 Ampere, ...
        return 'arm'
    return 'unknown'


def primary_threads(cpus):
    """Keep one hardware thread per physical core (the lowest-numbered sibling)."""
    out = []
    for c in cpus:
        sib = parse_cpulist(read_file('%s/cpu%d/topology/thread_siblings_list' % (SYS_CPU, c), str(c)))
        if c == min(sib):
            out.append(c)
    return out


def numa_nodes():
    nodes = {}
    for path in sorted(glob.glob(SYS_NODE + '/node[0-9]*')):
        n = int(path.rsplit('node', 1)[1])
        cpus = parse_cpulist(read_file(path + '/cpulist', ''))
        mem_kb = None
        meminfo = read_file(path + '/meminfo', '')
        m = re.search(r'MemTotal:\s+(\d+) kB', meminfo)
        if m:
            mem_kb = int(m.group(1))
        nodes[n] = {
            'cpus': cpus,
            'primary_cpus': primary_threads(cpus),
            'mem_total_gb': round(mem_kb / 1048576.0, 1) if mem_kb else None,
            'package': read_file('%s/cpu%d/topology/physical_package_id' % (SYS_CPU, cpus[0])) if cpus else None,
        }
    return nodes


def _pci_info(dev_path):
    """PCIe details for a sysfs device directory (resolved symlink)."""
    real = os.path.realpath(dev_path)
    numa = read_file(real + '/numa_node')
    return {
        'pci_addr': os.path.basename(real),
        'numa_node': int(numa) if numa not in (None, '') else None,
        'link_speed': read_file(real + '/current_link_speed'),
        'link_width': read_file(real + '/current_link_width'),
        'max_link_speed': read_file(real + '/max_link_speed'),
        'max_link_width': read_file(real + '/max_link_width'),
    }


def mounted_devices():
    """Set of block device basenames that are mounted, swapped, or hold the root fs."""
    names = set()
    for line in (read_file('/proc/mounts', '') + '\n' + read_file('/proc/swaps', '')).splitlines():
        dev = line.split()[0] if line.split() else ''
        if dev.startswith('/dev/'):
            names.add(os.path.basename(os.path.realpath(dev)))
    return names


def block_device_in_use(dev):
    """True if `dev` (e.g. /dev/nvme1n1), any partition, or any holder is in use."""
    base = os.path.basename(os.path.realpath(dev))
    used = mounted_devices()
    members = {base}
    for part in glob.glob('/sys/block/%s/%s*' % (base, base)):
        members.add(os.path.basename(part))
    for m in list(members):
        for holder in glob.glob('/sys/class/block/%s/holders/*' % m):
            members.add(os.path.basename(holder))
    # holders like dm-0 / md0 may themselves be mounted
    return bool(members & used) or any(glob.glob('/sys/class/block/%s/holders/*' % m) for m in members)


def nvme_devices():
    devs = []
    for path in sorted(glob.glob('/sys/block/nvme*n*')):
        name = os.path.basename(path)
        if re.search(r'p\d+$', name):
            continue
        ctrl = os.path.realpath(path + '/device')
        d = {
            'dev': '/dev/' + name,
            'model': read_file(ctrl + '/model'),
            'size_gb': None,
            'in_use': block_device_in_use('/dev/' + name),
        }
        sectors = read_file(path + '/size')
        if sectors:
            d['size_gb'] = round(int(sectors) * 512 / 1e9, 1)
        d.update(_pci_info(ctrl + '/device'))
        devs.append(d)
    return devs


def nics():
    out = []
    for path in sorted(glob.glob('/sys/class/net/*')):
        name = os.path.basename(path)
        if not os.path.exists(path + '/device'):
            continue  # virtual interface
        d = {
            'iface': name,
            'driver': os.path.basename(os.path.realpath(path + '/device/driver')),
            'speed_mbps': read_file(path + '/speed'),
            'mtu': read_file(path + '/mtu'),
            'operstate': read_file(path + '/operstate'),
            'rdma_devices': [os.path.basename(p) for p in glob.glob(path + '/device/infiniband/*')],
        }
        d.update(_pci_info(path + '/device'))
        addrs = capture(['ip', '-o', '-4', 'addr', 'show', 'dev', name])
        d['ipv4'] = re.findall(r'inet (\S+)', addrs or '')
        out.append(d)
    return out


def pmus():
    """Perf PMUs exposed by the kernel (e.g. uncore_imc_0, amd_df, amd_umc_0, arm_cmn_0)."""
    return sorted(os.path.basename(p) for p in glob.glob('/sys/bus/event_source/devices/*'))


def tunables():
    """Current values of everything that affects measurements (read-only)."""
    cpus = parse_cpulist(read_file(SYS_CPU + '/online', ''))
    governors = {}
    for c in cpus:
        g = read_file('%s/cpu%d/cpufreq/scaling_governor' % (SYS_CPU, c))
        governors.setdefault(g, []).append(c)
    t = {
        'scaling_driver': read_file(SYS_CPU + '/cpu0/cpufreq/scaling_driver'),
        'governors': {str(k): len(v) for k, v in governors.items()},
        'intel_no_turbo': read_file(SYS_CPU + '/intel_pstate/no_turbo'),
        'cpufreq_boost': read_file(SYS_CPU + '/cpufreq/boost'),
        'amd_pstate_status': read_file(SYS_CPU + '/amd_pstate/status'),
        'smt_control': read_file(SYS_CPU + '/smt/control'),
        'thp_enabled': read_file('/sys/kernel/mm/transparent_hugepage/enabled'),
        'numa_balancing': read_file('/proc/sys/kernel/numa_balancing'),
        'perf_event_paranoid': read_file('/proc/sys/kernel/perf_event_paranoid'),
        'cmdline': read_file('/proc/cmdline'),
        'hugepages_2M': {},
        'hugepages_1G': {},
        'irqbalance': (capture(['systemctl', 'is-active', 'irqbalance']) or '').strip() or None,
        'iommu_groups': len(glob.glob('/sys/kernel/iommu_groups/*')),
    }
    for path in glob.glob(SYS_NODE + '/node[0-9]*'):
        n = os.path.basename(path)
        t['hugepages_2M'][n] = read_file(path + '/hugepages/hugepages-2048kB/nr_hugepages')
        t['hugepages_1G'][n] = read_file(path + '/hugepages/hugepages-1048576kB/nr_hugepages')
    return t


def tool_versions():
    out = {}
    for name, argv in [('gcc', ['gcc', '--version']), ('fio', ['fio', '--version']),
                       ('perf', ['perf', '--version']), ('numactl', ['numactl', '--show']),
                       ('iperf3', ['iperf3', '--version']), ('ib_write_bw', ['ib_write_bw', '--version']),
                       ('sockperf', ['sockperf', '--version']), ('ethtool', ['ethtool', '--version'])]:
        s = capture(argv)
        out[name] = s.splitlines()[0].strip() if s else None
    return out


def snapshot():
    return {
        'hostname': py_platform.node(),
        'cpu': cpu_info(),
        'numa': numa_nodes(),
        'nvme': nvme_devices(),
        'nics': nics(),
        'pmus': pmus(),
        'tunables': tunables(),
        'tools': tool_versions(),
        'dmi': {k: read_file('/sys/class/dmi/id/' + k) for k in
                ('sys_vendor', 'product_name', 'board_name', 'bios_version')},
    }


def _amd_family(cpu):
    try:
        return int(cpu.get('family') or -1)
    except ValueError:
        return -1


def counter_preset_for(cpu):
    """Pick a counter preset from CPU family/model (x86 /proc/cpuinfo values)."""
    try:
        family, model = int(cpu.get('family') or -1), int(cpu.get('model') or -1)
    except ValueError:
        family, model = -1, -1
    if cpu['vendor_class'] == 'intel' and family == 6:
        if model == 85:  # 0x55: Skylake-SP, Cascade Lake-SP
            return 'intel-skx-clx'
        if model in (106, 108, 143, 207):  # Ice Lake-SP, Ice Lake-D, Sapphire/Emerald Rapids
            return 'intel-icx-spr'
    if cpu['vendor_class'] == 'amd':
        if family == 23:  # Zen 1/2
            return 'amd-zen2-zen3'
        if family == 25:  # Zen 3 (models 0x00-0x0f, 0x20-0x5f) or Zen 4 (0x10-0x1f, 0x60-0xaf)
            return 'amd-zen4' if (0x10 <= model <= 0x1f or 0x60 <= model <= 0xaf) else 'amd-zen2-zen3'
        if family == 26:  # Zen 5
            return 'amd-zen4'
    return 'generic'


def suggest_platform(snap, node=None, name=None):
    """Build a starting platform config from a snapshot. The user should review it."""
    numa = snap['numa']
    if node is None:
        # Prefer the node with the most NVMe devices, then the one with a fast NIC.
        score = {n: 0 for n in numa}
        for d in snap['nvme']:
            if d['numa_node'] in score and not d['in_use']:
                score[d['numa_node']] += 10
        for nic in snap['nics']:
            if nic['numa_node'] in score and nic['rdma_devices']:
                score[nic['numa_node']] += 1
        node = max(sorted(score), key=lambda n: score[n]) if score else 0
    cpus = numa.get(node, {}).get('primary_cpus', [])
    # First core for the OS / harness, 2 for P2M drivers, 1 for the latency probe.
    p2m = cpus[1:3]
    probe_cpu = cpus[3] if len(cpus) > 3 else None
    c2m = cpus[4:]
    nvme = [d['dev'] for d in snap['nvme'] if d['numa_node'] == node and not d['in_use']]
    # Prefer the experiment link from cloudlab/profile.py (10.10.1.0/24) over the
    # control network, then an RDMA-capable NIC on the chosen NUMA node.
    def on_link(n):
        return any(a.startswith('10.10.') for a in n['ipv4'])
    nic = next((n for n in snap['nics'] if on_link(n)), None)
    nic = nic or next((n for n in snap['nics'] if n['numa_node'] == node and n['rdma_devices']), None)
    nic = nic or next((n for n in snap['nics'] if n['numa_node'] == node and n['ipv4']), None)
    cls = snap['cpu']['vendor_class']
    return {
        'name': name or '%s-%s' % (snap['hostname'].split('.')[0], cls),
        'vendor_class': cls,
        'numa_node': node,
        'mem_numa_node': node,
        'c2m_cpus': c2m,
        'p2m_cpus': p2m,
        'probe_cpu': probe_cpu,
        'nvme_devices': nvme,
        'raw_write_ok_devices': [],
        'nic': {
            'iface': nic['iface'] if nic else None,
            'rdma_device': nic['rdma_devices'][0] if nic and nic['rdma_devices'] else None,
            'local_ip': nic['ipv4'][0].split('/')[0] if nic and nic['ipv4'] else None,
        },
        'remote': {
            'ssh': ['ssh', '-o', 'BatchMode=yes',
                    'node0' if snap['hostname'].split('.')[0] == 'node1' else 'node1'],
            'cpus': [2, 3],
            'probe_cpu': 4,
        },
        'c2m_binary': 'c2m/c2m',
        'counter_preset': 'configs/counters/%s.json' % counter_preset_for(snap['cpu']),
        'counter_constants': {},
        'prefetch_msr': {
            'intel': {'msr': '0x1a4', 'disable': '0xf', 'enable': '0x0',
                      'note': 'MSR_MISC_FEATURE_CONTROL, valid on Intel server cores since Nehalem'},
            'amd': {'msr': '0xc0000108', 'disable': '0x2f', 'enable': '0x0',
                    'note': 'UNVERIFIED: AMD PrefetchControl MSRC000_0108 (some family 19h+ server parts). '
                            'Bits, 1 = disabled: 0 L1Stream, 1 L1Stride, 2 L1Region, 3 L2Stream, 5 L2UpDown. '
                            'Check that rdmsr works, the knob reads off after apply, and 1-core C2M-Read drops.'}
            if _amd_family(snap['cpu']) >= 25 else None,
        }.get(cls),
    }
