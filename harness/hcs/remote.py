"""Laptop side: drive both CloudLab nodes of a session over ssh.

  python3 -m hcs remote sessions/sunday.json bootstrap [--yes]
  python3 -m hcs remote sessions/sunday.json prep      [--yes]   (after config review)
  python3 -m hcs remote sessions/sunday.json pilot     [--yes]
  python3 -m hcs remote sessions/sunday.json launch    [--yes]   (after counter check)
  python3 -m hcs remote sessions/sunday.json watch
  python3 -m hcs remote sessions/sunday.json status

Each step prints what it will do and needs --yes to act. Remote output is
streamed live, prefixed with the node label. Queues run inside tmux on the
nodes, so closing the laptop never stops an experiment; `watch` only views them.

Session file (sessions/*.json):
  {
    "plat": "sm110p",                          # platform/queue prefix: configs/queues/<plat>-node0.json
    "nodes": {"node0": "<user>@<node0-host>", "node1": "<user>@<node1-host>"},
    "until": "2026-11-16 03:50",               # laptop local time; when the pull script gives up
    "knobs": ["governor=performance", "boost=off", "prefetch=off"],
    "run_args": ["--ignore-expect"],           # extra args for hcs run/queue (e.g. AMD knobs that can't be set)
    "queue_args": [],                          # extra args for hcs queue only (e.g. --stop-after-hours 1)
    "pilot_spec": "configs/experiments/pilot-quadrants.json"   # optional; network-only nodes use pilot-network
  }
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import threading

from .experiment import harness_dir
from .util import read_json

# The repo is rsynced to ~/<repo directory name>/ on each node (see push()).
REMOTE_HARNESS = '~/%s/harness' % os.path.basename(os.path.dirname(harness_dir()))
SSH_OPTS = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=20', '-o', 'ServerAliveInterval=30',
            '-o', 'StrictHostKeyChecking=accept-new']
_print_lock = threading.Lock()


# ---- plumbing -------------------------------------------------------------------------


def say(msg=''):
    with _print_lock:
        print(msg, flush=True)


def checkpoint(msg):
    say('\n' + '=' * 78)
    say('CHECKPOINT: ' + msg)
    say('=' * 78)


def ssh_argv(host, command, agent=False):
    return ['ssh'] + SSH_OPTS + (['-A'] if agent else []) + [host, command]


def stream(label, argv):
    """Run argv, printing each output line prefixed with [label]. Returns the exit code."""
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True, bufsize=1)
    for line in p.stdout:
        say('[%s] %s' % (label, line.rstrip('\n')))
    return p.wait()


def parallel(jobs):
    """jobs: {label: argv}. Runs all at once, streams output, returns {label: exit code}."""
    codes = {}

    def worker(label, argv):
        codes[label] = stream(label, argv)

    threads = [threading.Thread(target=worker, args=(lbl, argv)) for lbl, argv in jobs.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return codes


def remote_sh(*lines):
    """Join shell lines into one command that runs in the remote harness directory."""
    return 'cd %s && %s' % (REMOTE_HARNESS, ' && '.join(lines))


class Session:
    def __init__(self, path):
        self.path = path
        self.s = read_json(path)
        self.plat = self.s['plat']
        self.nodes = self.s['nodes']  # {'node0': 'user@host', 'node1': ...}
        self.name = os.path.splitext(os.path.basename(path))[0]

    def pname(self, node):
        return '%s-%s' % (self.plat, node)

    def platform(self, node):
        return 'configs/platforms/%s.json' % self.pname(node)

    def queue(self, node):
        return 'configs/queues/%s.json' % self.pname(node)

    def pilot_spec(self):
        return self.s.get('pilot_spec', 'configs/experiments/pilot-quadrants.json')

    def run_args(self):
        return ' '.join(shlex.quote(a) for a in self.s.get('run_args', []))

    def queue_args(self):
        return ' '.join(shlex.quote(a) for a in self.s.get('run_args', []) + self.s.get('queue_args', []))

    def review_dir(self, node):
        return os.path.join(harness_dir(), 'results', self.name, 'review', node)

    def push(self):
        """rsync the repo (minus results) to every node, in parallel."""
        repo = os.path.dirname(harness_dir())
        jobs = {n: ['rsync', '-a', '--exclude', 'results', '--exclude', 'apps', '-e', 'ssh ' + ' '.join(SSH_OPTS), repo, h + ':~/']
                for n, h in self.nodes.items()}
        codes = parallel(jobs)
        bad = [n for n, c in codes.items() if c]
        if bad:
            sys.exit('rsync to %s failed' % ', '.join(bad))
        say('pushed repo to %s' % ', '.join(self.nodes))


# ---- steps -----------------------------------------------------------------------------


def step_bootstrap(sess, really):
    plan = ['rsync the repo to %s' % ', '.join('%s (%s)' % kv for kv in sess.nodes.items()),
            'on each node: scripts/setup_node.sh --yes, lsblk, hcs probe --perf-list, memory speed, /proj listing',
            'copy probe outputs and generated configs to %s' % os.path.dirname(sess.review_dir('x'))]
    if not really:
        say('bootstrap would:\n  - ' + '\n  - '.join(plan) + '\n\nDry run only. Re-run with --yes.')
        return
    sess.push()
    jobs = {}
    for n, h in sess.nodes.items():
        cmd = remote_sh(
            'scripts/setup_node.sh --yes',
            'lsblk -o NAME,SIZE,TYPE,MODEL,MOUNTPOINT > ~/lsblk.txt',
            # probe refuses to overwrite an existing (possibly reviewed) config; that is intended
            '(sudo python3 -m hcs probe --perf-list --name %s --out %s > ~/probe.txt 2>&1; true)'
            % (sess.pname(n), sess.platform(n)),
            '(sudo dmidecode -t memory | grep -i "configured memory speed" | sort | uniq -c >> ~/probe.txt; true)',
            '(ls -d /proj/* >> ~/probe.txt 2>&1; true)',
            # read-only facts for the knobs: cpufreq driver, and the AMD prefetch-control MSR
            '(echo "cpufreq driver: $(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver 2>&1)" >> ~/probe.txt; true)',
            '(grep -q AuthenticAMD /proc/cpuinfo && { echo "rdmsr 0xc0000108 (value count):"; '
            'sudo rdmsr -a -x 0xc0000108 2>&1 | sort | uniq -c; } >> ~/probe.txt; true)',
            # RoCE GID table (older ConnectX-3 may need an explicit gid_index for perftest)
            '({ echo "RoCE GIDs:"; for g in /sys/class/infiniband/*/ports/*/gids/*; do v=$(cat $g 2>/dev/null); '
            '[ "$v" != "0000:0000:0000:0000:0000:0000:0000:0000" ] && echo "$g $v $(cat ${g%/gids/*}/gid_attrs/types/${g##*/} 2>/dev/null)"; '
            'done; } >> ~/probe.txt 2>&1; true)',
            '(echo "arch: $(uname -m), kernel: $(uname -r)"; ls /sys/bus/event_source/devices/) >> ~/probe.txt 2>&1; true',
            'head -12 ~/probe.txt')
        jobs[n] = ssh_argv(h, cmd)
    codes = parallel(jobs)
    for n, h in sess.nodes.items():
        d = sess.review_dir(n)
        os.makedirs(d, exist_ok=True)
        for f in ('~/probe.txt', '~/lsblk.txt', '%s/%s' % (REMOTE_HARNESS, sess.platform(n))):
            subprocess.run(['rsync', '-a', '-e', 'ssh ' + ' '.join(SSH_OPTS), '%s:%s' % (h, f), d + '/'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        local_cfg = os.path.join(harness_dir(), sess.platform(n))
        fetched = os.path.join(d, os.path.basename(local_cfg))
        if not os.path.exists(local_cfg) and os.path.exists(fetched):
            shutil.copy(fetched, local_cfg)
    say('\nexit codes: %s' % codes)
    checkpoint('review before prep.\n'
               'Probe outputs and generated configs are in %s.\n'
               'Have Claude review and edit configs/platforms/%s-node*.json (NVMe devices,\n'
               'raw_write_ok_devices, NIC, counter_constants, counter preset), then run:\n'
               '  python3 -m hcs remote %s prep --yes'
               % (os.path.dirname(sess.review_dir('x')), sess.plat, sess.path))


def step_prep(sess, really):
    knobs = sess.s.get('knobs', [])
    plan = ['rsync the repo (with your reviewed configs) to both nodes',
            'apply knobs on both nodes: %s' % (' '.join(knobs) or 'none'),
            'node0: scripts/setup_node_ssh.sh node1 --yes (uses your forwarded agent)',
            'dry-run both queues and stop on any BLOCKER']
    if not really:
        say('prep would:\n  - ' + '\n  - '.join(plan) + '\n\nDry run only. Re-run with --yes.')
        return
    for n in sess.nodes:
        if not os.path.exists(os.path.join(harness_dir(), sess.platform(n))):
            sys.exit('missing %s; run bootstrap and review first' % sess.platform(n))
    sess.push()
    sets = ' '.join('--set %s' % shlex.quote(k) for k in knobs)
    jobs = {}
    for n, h in sess.nodes.items():
        lines = []
        if sets:
            lines.append('sudo python3 -m hcs knobs apply --platform %s %s --yes' % (sess.platform(n), sets))
        lines.append('sudo python3 -m hcs knobs show --platform %s' % sess.platform(n))
        jobs[n] = ssh_argv(h, remote_sh(*lines))
    parallel(jobs)
    code = stream('node0', ssh_argv(sess.nodes['node0'], remote_sh('scripts/setup_node_ssh.sh node1 --yes'),
                                    agent=True))
    if code:
        sys.exit('node0 -> node1 ssh setup failed; is your key loaded (ssh-add)?')
    jobs = {n: ssh_argv(h, remote_sh(
        'sudo python3 -m hcs queue %s %s > ~/qplan.txt 2>&1; grep -E "BLOCKER|NOT writable|reachable" ~/qplan.txt; true'
        % (sess.queue(n), sess.queue_args())))
        for n, h in sess.nodes.items()}
    out = {}
    for n, argv in jobs.items():
        r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        out[n] = r.stdout
        for line in r.stdout.splitlines():
            say('[%s] %s' % (n, line))
    blockers = any('BLOCKER' in t or 'NOT writable' in t or ': NO' in t for t in out.values())
    if blockers:
        sys.exit('\nprep found problems above; fix them and re-run prep.')
    checkpoint('prep done, no blockers. Next:\n  python3 -m hcs remote %s pilot --yes' % sess.path)


def step_pilot(sess, really):
    n0 = sess.nodes['node0']
    if not really:
        say('pilot would: run %s on node0 (10-25 min depending on the spec, output streamed),\n'
            'then compare counter memory bandwidth with application throughput.\n\nDry run only. Re-run with --yes.'
            % sess.pilot_spec())
        return
    code = stream('node0', ssh_argv(n0, remote_sh(
        'set -o pipefail; sudo python3 -m hcs run %s --platform %s %s --yes 2>&1 | tee ~/pilot.txt'
        % (sess.pilot_spec(), sess.platform('node0'), sess.run_args()))))
    if code:
        say('\nWARNING: the pilot exited with code %s (blockers or a crash); read the output above.' % code)
    say('\n--- counter check ---')
    stream('node0', ssh_argv(n0, remote_sh(
        'python3 -m hcs check-counters "$(ls -dt results/%s-%s-* | head -1)"'
        % (os.path.splitext(os.path.basename(sess.pilot_spec()))[0], sess.pname('node0')))))
    checkpoint('look at the counter check above with Claude (ratio ~1 = preset OK).\n'
               'If it passes, start the unattended queues:\n  python3 -m hcs remote %s launch --yes' % sess.path)


def step_launch(sess, really):
    order = ['node1', 'node0']  # node0 waits for node1 before its network experiments
    cmds = {n: 'sudo python3 -m hcs queue %s %s --yes 2>&1 | tee ~/queue.txt' % (sess.queue(n), sess.queue_args())
            for n in order}
    if not really:
        say('launch would start, inside a detached tmux session "hcsq" on each node:')
        for n in order:
            say('  [%s] %s' % (n, cmds[n]))
        say('\nDry run only. Re-run with --yes.')
        return
    for n in order:
        h = sess.nodes[n]
        tmux = 'tmux has-session -t hcsq 2>/dev/null && echo "hcsq already running" && exit 1; ' \
               'tmux new-session -d -s hcsq %s && echo started' % shlex.quote(remote_sh(cmds[n]) + '; exec bash')
        if stream(n, ssh_argv(h, tmux)):
            sys.exit('%s: a queue session is already running (tmux attach -t hcsq on the node)' % n)
    checkpoint('queues launched. Watch them (and start the laptop pull) with:\n'
               '  python3 -m hcs remote %s watch' % sess.path)


def step_status(sess, really=False):
    for n, h in sess.nodes.items():
        r = subprocess.run(ssh_argv(h, 'cat %s/results/queue-%s.status.json' % (REMOTE_HARNESS, sess.pname(n))),
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=60)
        if r.returncode:
            say('%s: no queue status yet' % n)
            continue
        st = json.loads(r.stdout)
        steps = ', '.join('%s=%s%s' % (os.path.basename(s.get('spec') or 'wait'), s['state'],
                                       '(%s/%s bad)' % (s.get('runs_failed'), s.get('runs_done'))
                                       if 'runs_done' in s else '') for s in st['steps'])
        say('%s: %-16s %s' % (n, st['state'], steps))


def step_watch(sess, really=False):
    """Laptop tmux dashboard: live queue logs from both nodes, the pull script, and a status line."""
    if not shutil.which('tmux'):
        sys.exit('install tmux on the laptop (sudo apt install tmux)')
    tname = 'hcs-%s' % sess.name
    if subprocess.run(['tmux', 'has-session', '-t', tname], stderr=subprocess.DEVNULL).returncode == 0:
        os.execvp('tmux', ['tmux', 'attach', '-t', tname])
    hd = harness_dir()

    def tail(host):
        # reconnect forever: survives laptop sleep / Wi-Fi drops
        return 'while true; do ssh %s %s "tail -n 200 -F ~/queue.txt"; echo "[reconnecting in 30s]"; sleep 30; done' % (
            ' '.join(SSH_OPTS + ['-o', 'ServerAliveCountMax=4']), host)

    pull = 'cd %s && scripts/pull_results.sh --dest results/%s --interval 300 --until %s %s; exec bash' % (
        shlex.quote(hd), sess.name, shlex.quote(sess.s['until']), ' '.join(sess.nodes.values()))
    status = 'cd %s && while true; do clear; date; python3 -m hcs remote %s status; sleep 60; done' % (
        shlex.quote(hd), shlex.quote(os.path.abspath(sess.path)))
    # Panes: node0 log, node1 log, laptop pull, status. tmux renumbers panes on every
    # split, so split the current pane each time and re-tile.
    subprocess.check_call(['tmux', 'new-session', '-d', '-s', tname, '-x', '220', '-y', '60',
                           tail(sess.nodes['node0'])])
    for cmd in (tail(sess.nodes['node1']), pull, status):
        subprocess.check_call(['tmux', 'split-window', '-t', tname, cmd])
        subprocess.check_call(['tmux', 'select-layout', '-t', tname, 'tiled'])
    os.execvp('tmux', ['tmux', 'attach', '-t', tname])


STEPS = {'bootstrap': step_bootstrap, 'prep': step_prep, 'pilot': step_pilot,
         'launch': step_launch, 'watch': step_watch, 'status': step_status}


def main(args):
    sess = Session(args.session)
    STEPS[args.step](sess, args.yes)
