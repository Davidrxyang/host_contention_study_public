"""Small helpers shared across the harness (stdlib only)."""

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time


def log(msg):
    print('[hcs %s] %s' % (time.strftime('%H:%M:%S'), msg), file=sys.stderr, flush=True)


def read_file(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def read_json(path):
    with open(path) as f:
        return json.load(f)


def write_json(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write('\n')
    os.replace(tmp, path)


def capture(argv, timeout=10):
    """Run a read-only command and return stdout, or None if it fails/is missing."""
    if shutil.which(argv[0]) is None:
        return None
    try:
        r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=timeout, universal_newlines=True)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def parse_cpulist(s):
    """'0-3,8,10-11' -> [0, 1, 2, 3, 8, 10, 11]."""
    out = []
    s = (s or '').strip()
    if not s:
        return out
    for part in s.split(','):
        if '-' in part:
            a, b = part.split('-')
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def cpulist_str(cpus):
    return ','.join(str(c) for c in cpus)


def shell_join(argv):
    return ' '.join(shlex.quote(str(a)) for a in argv)


def as_invoking_user(argv):
    """Under sudo, run argv as the user who invoked sudo.

    Needed for ssh: root has no keys on CloudLab nodes and cannot log in to the
    peer node, while the invoking user has ~/.ssh set up by setup_node_ssh.sh.
    """
    user = os.environ.get('SUDO_USER')
    if os.geteuid() == 0 and user and user != 'root':
        return ['sudo', '-u', user, '-H', '--'] + list(argv)
    return list(argv)


def eval_expr(expr, names):
    """Evaluate an arithmetic expression from a counter preset over `names`.

    Presets are files in this repo, so plain eval with no builtins is enough.
    Returns None if a name is missing or the math fails (e.g. divide by zero).
    """
    try:
        return float(eval(expr, {'__builtins__': {}, 'max': max, 'min': min}, dict(names)))
    except (NameError, ZeroDivisionError, TypeError, ValueError):
        return None


class Proc:
    """A launched command with its log file."""

    def __init__(self, name, popen, logf):
        self.name = name
        self.popen = popen
        self.logf = logf

    def poll(self):
        return self.popen.poll()


class ProcGroup:
    """Launches commands in their own process groups and only ever kills those.

    Unlike the baseline repo (which pkill -9's anything named 'stream', 'pcm',
    ...), cleanup here is limited to processes this harness started.
    """

    def __init__(self):
        self.procs = []

    def spawn(self, name, argv, log_path, env=None):
        logf = open(log_path, 'w')
        logf.write('# %s\n' % shell_join(argv))
        logf.flush()
        full_env = None
        if env:
            full_env = os.environ.copy()
            full_env.update({k: str(v) for k, v in env.items()})
        p = subprocess.Popen(argv, stdout=logf, stderr=subprocess.STDOUT, env=full_env,
                             start_new_session=True)
        proc = Proc(name, p, logf)
        self.procs.append(proc)
        return proc

    def running(self):
        return [p for p in self.procs if p.poll() is None]

    def wait(self, deadline):
        """Wait until all procs exit or `deadline` (time.monotonic) passes."""
        while self.running() and time.monotonic() < deadline:
            time.sleep(0.2)
        return not self.running()

    def kill(self, sig=signal.SIGTERM, grace=5.0):
        for p in self.running():
            try:
                os.killpg(p.popen.pid, sig)
            except ProcessLookupError:
                pass
        end = time.monotonic() + grace
        while self.running() and time.monotonic() < end:
            time.sleep(0.1)
        for p in self.running():
            try:
                os.killpg(p.popen.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def close(self):
        for p in self.procs:
            p.popen.wait()
            p.logf.close()
