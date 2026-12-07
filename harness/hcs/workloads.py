"""Workload definitions: how to launch each load and how to parse its output.

Naming follows the paper, from the memory's point of view:
  C2M-Read       c2m.workload = "read"
  C2M-ReadWrite  c2m.workload = "readwrite"
  P2M-Write      p2m.mem_op = "write"   (device -> memory DMA: storage reads, NIC receive, RDMA write into us)
  P2M-Read       p2m.mem_op = "read"    (memory -> device DMA: storage writes, NIC transmit, RDMA read from us)

Every launcher returns a list of Cmd dicts:
  {'name', 'argv', 'delay', 'remote': bool, 'log'}
All loads share one timeline: warmup W, measure M, cooldown C (seconds from
t=0). Each tool is configured so that its own measured window is [W, W+M].
"""

import json
import os
import re
import stat

from .sysinfo import block_device_in_use
from .util import as_invoking_user, read_file, shell_join

# ---- helpers -------------------------------------------------------------------


def numactl(cpu, mem_node):
    # "all": interleave pages over every NUMA node (e.g. AMD NPS4 parts, to use the whole socket's channels)
    mem = ['--interleave', 'all'] if str(mem_node) == 'all' else ['--membind', str(mem_node)]
    return ['numactl'] + mem + ['--physcpubind', str(cpu)]


def remote_argv(platform_cfg, argv, timeout_s):
    """Wrap a command to run on the remote node over ssh; it self-terminates via timeout."""
    ssh = platform_cfg.get('remote', {}).get('ssh')
    if not ssh:
        raise ValueError('this workload needs platform.remote.ssh')
    return as_invoking_user(list(ssh) + [shell_join(['timeout', '--signal=INT', str(int(timeout_s)), *argv])])


def _first_json(text):
    """Parse the first top-level JSON object in a log (tools may print warnings first)."""
    start = text.find('\n{')
    start = 0 if text.startswith('{') else (start + 1 if start >= 0 else -1)
    if start < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(text[start:])[0]
    except ValueError:
        return None


def parse_size(s):
    s = str(s).strip()
    mult = {'K': 1 << 10, 'M': 1 << 20, 'G': 1 << 30}.get(s[-1:].upper())
    return int(float(s[:-1]) * mult) if mult else int(s)


# ---- C2M -------------------------------------------------------------------------


GAPBS = 'gapbs-pr'  # C2M workload: GAPBS PageRank (paper Sec. 2.1), run by c2m/gapbs_run.py


def c2m_key(c2m):
    if c2m['workload'] == GAPBS:
        return 'c2m-%s-%s' % (GAPBS, c2m.get('graph_label', 'graph'))
    return 'c2m-%s-%s' % (c2m['workload'], c2m.get('pattern', 'seq'))


def gapbs_paths(c2m, harness_dir):
    """(pr binary, graph file); relative paths are under the harness dir (scripts/setup_gapbs.sh)."""
    return tuple(os.path.join(harness_dir, c2m.get(k, d)) for k, d in
                 (('gapbs_bin', 'apps/gapbs/pr'), ('graph', 'apps/graphs/u25.sg')))


def gapbs_cmds(c2m, cpus, platform_cfg, timing, harness_dir):
    """One multi-threaded PageRank process over all the run's C2M cpus (the paper shares one graph)."""
    mem = platform_cfg['mem_numa_node']
    pr, graph = gapbs_paths(c2m, harness_dir)
    argv = ['numactl'] + (['--interleave', 'all'] if str(mem) == 'all' else ['--membind', str(mem)]) + [
        '--physcpubind', ','.join(str(c) for c in cpus),
        'python3', os.path.join(harness_dir, 'c2m', 'gapbs_run.py'), '--bin', pr, '--graph', graph,
        '--threads', str(len(cpus)),
        '-W', str(timing['warmup_s']), '-d', str(timing['measure_s']), '-C', str(timing['cooldown_s'])]
    return [{'name': 'c2m-gapbs', 'argv': argv, 'delay': 0, 'remote': False, 'log': 'c2m-gapbs.log'}]


def c2m_cmds(c2m, ncores, platform_cfg, timing, harness_dir):
    cpus = platform_cfg['c2m_cpus'][:ncores]
    if len(cpus) < ncores:
        raise ValueError('need %d C2M cpus, platform has %d' % (ncores, len(cpus)))
    if c2m['workload'] == GAPBS:
        return gapbs_cmds(c2m, cpus, platform_cfg, timing, harness_dir)
    binary = os.path.join(harness_dir, platform_cfg.get('c2m_binary', 'c2m/c2m'))
    cmds = []
    for cpu in cpus:
        argv = numactl(cpu, platform_cfg['mem_numa_node']) + [
            binary, '-w', c2m['workload'], '-p', c2m.get('pattern', 'seq'),
            '-s', str(c2m.get('buffer', '1G')),
            '-W', str(timing['warmup_s']), '-d', str(timing['measure_s']), '-C', str(timing['cooldown_s'])]
        if c2m.get('hugepages'):
            argv += ['-H', c2m['hugepages']]
        if c2m.get('report_interval_s'):
            argv += ['-i', str(c2m['report_interval_s'])]
        cmds.append({'name': 'c2m-cpu%d' % cpu, 'argv': argv, 'delay': 0, 'remote': False,
                     'log': 'c2m-cpu%d.log' % cpu})
    return cmds


def c2m_parse(rundir, cmds):
    per_core = []
    for c in cmds:
        text = read_file(os.path.join(rundir, c['log']), '')
        m = re.search(r'^RESULT (\{.*\})$', text, re.M)
        if not m:
            raise RuntimeError('%s: no RESULT line' % c['log'])
        per_core.append(json.loads(m.group(1)))
    # For gapbs-pr, 'MBps' is MTEPS (see c2m/gapbs_run.py); 'metric' says which.
    return {
        'MBps': sum(r['MBps'] for r in per_core),
        'MBps_per_core': [r['MBps'] for r in per_core],
        'metric': per_core[0].get('metric', 'MBps') if per_core else None,
        'isa': per_core[0]['isa'] if per_core else None,
        'per_core': per_core,
    }


# ---- P2M: storage (fio) ---------------------------------------------------------


def p2m_sources(p2m):
    """A scenario's P2M load is one source (dict) or several run concurrently (list),
    e.g. storage + RDMA together to reach a higher share of memory bandwidth."""
    if not p2m:
        return []
    return list(p2m) if isinstance(p2m, list) else [p2m]


def p2m_label(p2m):
    """Short human label, e.g. 'storage-write' or 'storage-write+rdma-write'."""
    return '+'.join('%s-%s' % (s['kind'], s['mem_op']) for s in p2m_sources(p2m))


def _one_key(p2m):
    parts = [p2m['kind'], p2m['mem_op']]
    for k in ('bs', 'iodepth', 'pattern', 'streams', 'msg_size', 'qps', 'devices', 'rate_MBps', 'rate_gbps'):
        if k in p2m:
            parts.append('%s%s' % (k, p2m[k]))
    if p2m.get('mr_per_qp'):
        parts.append('mrqp')
    return '-'.join(str(p) for p in parts)


def p2m_key(p2m):
    return 'p2m-' + '+'.join(_one_key(s) for s in p2m_sources(p2m))


def storage_targets(p2m, platform_cfg):
    devs = platform_cfg.get('nvme_devices', [])
    n = p2m.get('devices', len(devs))
    return devs[:n]


def storage_preflight(p2m, platform_cfg):
    """Errors that must block a run. Storage writes to raw devices destroy data."""
    errors = []
    targets = storage_targets(p2m, platform_cfg)
    if not targets:
        errors.append('no nvme_devices configured for storage P2M')
    for t in targets:
        if not t.startswith('/dev/'):
            errors += _file_target_errors(t, p2m)
            continue
        if not os.path.exists(t):
            errors.append('%s does not exist' % t)
            continue
        if p2m['mem_op'] == 'read':
            if t not in platform_cfg.get('raw_write_ok_devices', []):
                errors.append('%s: P2M-Read writes the raw device; add it to raw_write_ok_devices '
                              'only after confirming it holds nothing you need' % t)
            if block_device_in_use(t):
                errors.append('%s (or a partition/holder) is mounted or in use; refusing to write' % t)
    return errors


def _file_target_errors(path, p2m):
    """File targets are safe to write, but a root-run fio cannot open another user's
    file in a sticky world-writable directory such as /tmp or /var/tmp for writing
    (fs.protected_regular), so P2M-Read would fail with EACCES."""
    parent = os.path.dirname(os.path.abspath(path)) or '.'
    if not os.path.isdir(parent):
        return ['%s: directory %s does not exist' % (path, parent)]
    if p2m['mem_op'] != 'read' or not os.path.exists(path):
        return []
    st, pst = os.stat(path), os.stat(parent)
    sticky_shared = (pst.st_mode & stat.S_ISVTX) and (pst.st_mode & stat.S_IWOTH)
    if sticky_shared and st.st_uid != os.geteuid():
        return ['%s: owned by uid %d in sticky directory %s; root cannot open it for writing '
                '(fs.protected_regular). Move it to a non-shared directory such as your home, '
                'or chown it to root' % (path, st.st_uid, parent)]
    return []


def storage_cmds(p2m, platform_cfg, timing):
    rw = {'write': 'read', 'read': 'write'}[p2m['mem_op']]  # memory op -> storage op
    if p2m.get('pattern') == 'rand':
        rw = 'rand' + rw
    cpus = platform_cfg['p2m_cpus']
    cmds = []
    for i, target in enumerate(storage_targets(p2m, platform_cfg)):
        argv = numactl(cpus[i % len(cpus)], platform_cfg['mem_numa_node']) + [
            'fio', '--name=p2m%d' % i, '--filename=%s' % target, '--ioengine=libaio', '--direct=1',
            '--rw=%s' % rw, '--bs=%s' % p2m.get('bs', '8M'), '--iodepth=%d' % p2m.get('iodepth', 64),
            '--numjobs=1', '--time_based', '--ramp_time=%d' % timing['warmup_s'],
            '--runtime=%d' % timing['measure_s'], '--output-format=json',
            # as in the baseline: no CPU rewriting of write buffers, so P2M-Read is pure DMA
            '--scramble_buffers=0']
        if p2m.get('rate_MBps'):  # total P2M rate, split evenly over the devices (fio: bytes/s per job)
            argv.append('--rate=%d' % int(p2m['rate_MBps'] * 1e6 / len(storage_targets(p2m, platform_cfg))))
        if not target.startswith('/dev/'):
            argv.append('--size=%s' % p2m.get('file_size', '16G'))
        cmds.append({'name': 'fio%d' % i, 'argv': argv, 'delay': 0, 'remote': False,
                     'log': 'fio%d.log' % i})
    return cmds


def storage_parse(rundir, cmds, p2m):
    side = {'write': 'read', 'read': 'write'}[p2m['mem_op']]
    devs = []
    for c in cmds:
        if not c['name'].startswith('fio'):
            continue
        data = _first_json(read_file(os.path.join(rundir, c['log']), ''))
        if not data:
            raise RuntimeError('%s: no fio JSON' % c['log'])
        if data['jobs'][0].get('error'):
            raise RuntimeError('%s: fio job error %s' % (c['log'], data['jobs'][0]['error']))
        job = data['jobs'][0][side]
        devs.append({
            'GBps': job['bw_bytes'] / 1e9,
            'iops': job['iops'],
            'clat_mean_us': job.get('clat_ns', {}).get('mean', 0) / 1e3,
            'clat_p99_us': job.get('clat_ns', {}).get('percentile', {}).get('99.000000', 0) / 1e3,
        })
    return {'GBps': sum(d['GBps'] for d in devs), 'per_device': devs}


# ---- P2M: TCP (iperf3) ------------------------------------------------------------


def tcp_cmds(p2m, platform_cfg, timing):
    """DUT runs iperf3 servers; remote runs clients. mem_op=write -> DUT receives."""
    W, M = timing['warmup_s'], timing['measure_s']
    if W < 2:
        raise ValueError('tcp P2M needs warmup_s >= 2')
    dut_ip = platform_cfg['nic']['local_ip']
    cpus = platform_cfg['p2m_cpus']
    rcpus = platform_cfg.get('remote', {}).get('cpus', [])
    base = p2m.get('port', 5201)
    cmds = []
    for i in range(p2m.get('streams', len(cpus))):
        port = base + i
        cmds.append({'name': 'iperf3-server%d' % i, 'delay': 0, 'remote': False, 'log': 'iperf3-server%d.log' % i,
                     'argv': numactl(cpus[i % len(cpus)], platform_cfg['mem_numa_node']) +
                     ['iperf3', '-s', '-1', '-p', str(port), '-B', dut_ip]})
        client = ['iperf3', '-c', dut_ip, '-p', str(port), '-t', str(W - 1 + M), '-O', str(W - 1), '-J']
        if p2m['mem_op'] == 'read':
            client.append('-R')  # server (DUT) transmits
        if rcpus:
            client += ['-A', str(rcpus[i % len(rcpus)])]
        for k, flag in (('msg_size', '-l'), ('window', '-w'), ('parallel', '-P')):
            if k in p2m:
                client += [flag, str(p2m[k])]
        if p2m.get('zerocopy'):
            client.append('-Z')
        cmds.append({'name': 'iperf3-client%d' % i, 'delay': 1, 'remote': True, 'log': 'iperf3-client%d.log' % i,
                     'argv': remote_argv(platform_cfg, client, W + M + 15)})
    return cmds


def tcp_parse(rundir, cmds, p2m):
    streams = []
    for c in cmds:
        if not c['name'].startswith('iperf3-client'):
            continue
        data = _first_json(read_file(os.path.join(rundir, c['log']), ''))
        if not data or 'end' not in data:
            raise RuntimeError('%s: no iperf3 JSON' % c['log'])
        end = data['end']
        streams.append({
            'GBps': end['sum_received']['bits_per_second'] / 8e9,
            'retransmits': end.get('sum_sent', {}).get('retransmits'),
        })
    return {'GBps': sum(s['GBps'] for s in streams),
            'retransmits': sum(s['retransmits'] or 0 for s in streams),
            'per_stream': streams}


# ---- P2M: RDMA (perftest) ------------------------------------------------------------


def rdma_cmds(p2m, platform_cfg, timing):
    """DUT is the passive perftest server for both directions.
    mem_op=write -> remote ib_write_bw writes into DUT memory;
    mem_op=read  -> remote ib_read_bw reads DUT memory."""
    W, M = timing['warmup_s'], timing['measure_s']
    if W < 4:
        raise ValueError('rdma P2M needs warmup_s >= 4 (server must be listening first)')
    tool = {'write': 'ib_write_bw', 'read': 'ib_read_bw'}[p2m['mem_op']]
    nic = platform_cfg['nic']
    remote = platform_cfg.get('remote', {})
    cpus = platform_cfg['p2m_cpus']
    rcpus = remote.get('cpus', [])
    base = p2m.get('port', 18515)
    common = ['-s', str(p2m.get('msg_size', 65536)), '-q', str(p2m.get('qps', 1)), '-D', str(M),
              '-F', '--report_gbits']
    # GID index / IB port: per experiment, else per platform NIC (e.g. a dual-port ConnectX-3 whose
    # experiment link is port 2, as on CloudLab m400)
    gid = p2m.get('gid_index', nic.get('gid_index'))
    if gid is not None:
        common += ['-x', str(gid)]
    if p2m.get('mtu'):
        common += ['-m', str(p2m['mtu'])]
    lport, rport = nic.get('ib_port'), remote.get('ib_port', nic.get('ib_port'))
    # A separate buffer per QP (with large messages) makes the RDMA working set exceed the LLC, so
    # the traffic reaches DRAM instead of staying in DDIO's cache ways (check: counter memory GB/s
    # should match the NIC rate in the P2M-only run).
    if p2m.get('mr_per_qp'):
        common.append('--mr_per_qp')
    client_only = []
    if p2m.get('rate_gbps'):  # total rate over all streams; perftest rate-limits the requester (client)
        client_only = ['--rate_limit=%g' % (p2m['rate_gbps'] / p2m.get('streams', 1)), '--rate_units=g',
                       '--rate_limit_type=%s' % p2m.get('rate_limit_type', 'SW')]
    common += [str(a) for a in p2m.get('extra_args', [])]
    cmds = []
    for i in range(p2m.get('streams', 1)):
        port = str(base + i)
        cmds.append({'name': 'rdma-server%d' % i, 'delay': W - 3, 'remote': False, 'log': 'rdma-server%d.log' % i,
                     'argv': numactl(cpus[i % len(cpus)], platform_cfg['mem_numa_node']) +
                     [tool, '-d', nic['rdma_device'], '-p', port] + (['-i', str(lport)] if lport else []) + common})
        client = ([tool, '-d', remote.get('rdma_device', nic['rdma_device']), '-p', port] +
                  (['-i', str(rport)] if rport else []) + common + client_only + [nic['local_ip']])
        if rcpus:
            client = ['taskset', '-c', str(rcpus[i % len(rcpus)])] + client
        cmds.append({'name': 'rdma-client%d' % i, 'delay': W, 'remote': True, 'log': 'rdma-client%d.log' % i,
                     'argv': remote_argv(platform_cfg, client, M + 20)})
    return cmds


def rdma_parse(rundir, cmds, p2m):
    streams = []
    for c in cmds:
        if not c['name'].startswith('rdma-client'):
            continue
        text = read_file(os.path.join(rundir, c['log']), '')
        # Table header: " #bytes #iterations BW peak[Gb/sec] BW average[Gb/sec] MsgRate[Mpps]"
        m = re.search(r'BW average\[Gb/sec\].*\n\s*(\d+)\s+(\d+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)', text)
        if not m:
            raise RuntimeError('%s: no perftest result table' % c['log'])
        streams.append({'GBps': float(m.group(4)) / 8, 'Mpps': float(m.group(5))})
    return {'GBps': sum(s['GBps'] for s in streams), 'per_stream': streams}


# ---- latency probe (sockperf ping-pong) ------------------------------------------------


def probe_cmds(probe, platform_cfg, timing):
    W, M, C = timing['warmup_s'], timing['measure_s'], timing['cooldown_s']
    dut_ip = platform_cfg['nic']['local_ip']
    port = str(probe.get('port', 11111))
    cpu = probe.get('dut_cpu', platform_cfg.get('probe_cpu'))
    rcpu = probe.get('remote_cpu', platform_cfg.get('remote', {}).get('probe_cpu'))
    server = ['timeout', '--signal=INT', str(W + M + C + 5)] + numactl(cpu, platform_cfg['mem_numa_node']) + [
        'sockperf', 'server', '-i', dut_ip, '-p', port]  # cpu: a core used by no other load
    client = ['sockperf', 'ping-pong', '-i', dut_ip, '-p', port, '-t', str(M), '-m', str(probe.get('msg_size', 64))]
    if probe.get('mps'):
        client += ['--mps', str(probe['mps'])]
    if probe.get('tcp'):
        server.append('--tcp')
        client.append('--tcp')
    if rcpu is not None:
        client = ['taskset', '-c', str(rcpu)] + client
    return [
        # The server is stopped by its own `timeout`, so exit 124 is the normal ending.
        {'name': 'probe-server', 'delay': 0, 'remote': False, 'log': 'probe-server.log', 'argv': server,
         'ok_exit': [124]},
        {'name': 'probe-client', 'delay': W, 'remote': True, 'log': 'probe-client.log',
         'argv': remote_argv(platform_cfg, client, M + 15)},
    ]


def probe_parse(rundir, cmds):
    text = read_file(os.path.join(rundir, 'probe-client.log'), '')
    out = {}
    m = re.search(r'avg-latency=([\d.]+)', text) or re.search(r'Latency is ([\d.]+) usec', text)
    if m:
        out['avg_us'] = float(m.group(1))
    for pct, val in re.findall(r'percentile\s+([\d.]+)\s*=\s*([\d.]+)', text):
        out['p%s_us' % pct.rstrip('0').rstrip('.')] = float(val)
    if not out:
        raise RuntimeError('probe-client.log: no sockperf summary')
    return out


# ---- NIC counters ----------------------------------------------------------------------

NIC_INTERESTING = re.compile(r'drop|discard|miss|out_of_buffer|fifo|err|pause|no_buf|nobuf|over', re.I)


def nic_counters(iface):
    """Snapshot of all numeric NIC counters (ethtool -S plus generic sysfs stats)."""
    from .util import capture
    vals = {}
    stats_dir = '/sys/class/net/%s/statistics' % iface
    if os.path.isdir(stats_dir):
        for name in os.listdir(stats_dir):
            v = read_file(os.path.join(stats_dir, name))
            if v and v.isdigit():
                vals['sys.' + name] = int(v)
    out = capture(['ethtool', '-S', iface])
    for line in (out or '').splitlines():
        if ':' in line:
            k, v = [x.strip() for x in line.rsplit(':', 1)]
            if v.isdigit():
                vals['ethtool.' + k] = int(v)
    return vals


def nic_diff(before, after):
    diff = {k: after[k] - before[k] for k in after if k in before}
    return {
        'all': diff,
        'drops_and_errors': {k: v for k, v in diff.items() if v and NIC_INTERESTING.search(k)},
        'rx_packets': diff.get('sys.rx_packets'),
        'tx_packets': diff.get('sys.tx_packets'),
    }


# ---- dispatch ------------------------------------------------------------------------

P2M_KINDS = {
    'storage': (storage_cmds, storage_parse),
    'tcp': (tcp_cmds, tcp_parse),
    'rdma': (rdma_cmds, rdma_parse),
}


def _check_source(p2m):
    if p2m['kind'] not in P2M_KINDS:
        raise ValueError('unknown P2M kind %r' % p2m['kind'])
    if p2m['mem_op'] not in ('read', 'write'):
        raise ValueError('p2m.mem_op must be "read" or "write"')


def p2m_cmds(p2m, platform_cfg, timing):
    srcs = p2m_sources(p2m)
    kinds = [s['kind'] for s in srcs]
    if len(set(kinds)) != len(kinds):
        # command names (fio*, rdma-*, iperf3-*) identify a source's processes and logs
        raise ValueError('concurrent P2M sources must be of different kinds, got %s' % kinds)
    cmds = []
    for s in srcs:
        _check_source(s)
        cmds += P2M_KINDS[s['kind']][0](s, platform_cfg, timing)
    return cmds


def p2m_parse(rundir, cmds, p2m):
    srcs = p2m_sources(p2m)
    if len(srcs) == 1:
        return P2M_KINDS[srcs[0]['kind']][1](rundir, cmds, srcs[0])
    parts = [dict(P2M_KINDS[s['kind']][1](rundir, cmds, s), source=p2m_label(s)) for s in srcs]
    return {'GBps': sum(p['GBps'] for p in parts), 'sources': parts}


def p2m_tools(p2m):
    out = []
    for s in p2m_sources(p2m):
        out += {'storage': ['fio'], 'tcp': ['iperf3'],
                'rdma': ['ib_write_bw' if s['mem_op'] == 'write' else 'ib_read_bw']}[s['kind']]
    return out


def p2m_uses_nic(p2m):
    return any(s['kind'] in ('tcp', 'rdma') for s in p2m_sources(p2m))


def p2m_preflight(p2m, platform_cfg):
    errors = []
    srcs = p2m_sources(p2m)
    if len({s['kind'] for s in srcs}) != len(srcs):
        errors.append('concurrent P2M sources must be of different kinds')
    for s in srcs:
        if s['kind'] == 'storage':
            errors += storage_preflight(s, platform_cfg)
        if s['kind'] in ('tcp', 'rdma'):
            if not platform_cfg.get('nic', {}).get('local_ip'):
                errors.append('nic.local_ip must be set for network P2M')
            if not platform_cfg.get('remote', {}).get('ssh'):
                errors.append('remote.ssh must be set for network P2M')
        if s['kind'] == 'rdma' and not platform_cfg.get('nic', {}).get('rdma_device'):
            errors.append('nic.rdma_device must be set for RDMA P2M')
    return sorted(set(errors))
