"""Unattended campaigns: run a queue of experiment specs on one node.

A queue file (configs/queues/*.json) lists steps for one node:

  {
    "name": "sm110p-node0",
    "platform": "configs/platforms/sm110p-node0.json",
    "deadline": "2026-11-16T03:30:00-05:00",    # optional; ISO time WITH a UTC offset
    "proj_dir": "/proj/<project>/hcs-results", # optional; persistent copy of results/
    "steps": [
      {"spec": "configs/experiments/quadrants-storage.json"},
      {"wait_for_remote_queue": "sm110p-node1", "timeout_h": 6},
      {"spec": "configs/experiments/tcp-receive.json"}
    ]
  }

{"wait_for_local_queue": "<name>"} waits for another queue on this same node instead
(e.g. to append experiments behind a queue that is already running).

Spec steps run through experiment.run_experiment, so they get the same preflight
checks; a step that is blocked or fails is recorded and the queue moves on.
A wait step polls the peer node's queue status over ssh (as the invoking user)
and, by default, stops this queue if the peer is not done in time, so network
experiments never overlap with the peer's own measurements.

Progress is written to results/queue-<name>.status.json, which the laptop-side
scripts/pull_results.sh watches to know when everything is finished.
"""

import datetime
import json
import os
import socket
import subprocess
import time

from . import analyze, experiment
from .util import as_invoking_user, log, read_json, write_json

FINAL_STATES = ('done', 'done_with_errors', 'stopped_deadline', 'stopped_wait', 'failed', 'interrupted')


def parse_deadline(text):
    """ISO 8601 with an explicit UTC offset -> epoch seconds. Naive times are refused:
    CloudLab nodes and your laptop may not share a time zone."""
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise SystemExit('deadline %r needs a UTC offset, e.g. 2026-11-16T03:30:00-05:00' % text)
    return dt.timestamp()


def status_path(name):
    return os.path.join(experiment.harness_dir(), 'results', 'queue-%s.status.json' % name)


class Campaign:
    def __init__(self, queue_path, deadline=None, ignore_expect=False):
        self.q = read_json(queue_path)
        self.queue_path = queue_path
        self.name = self.q['name']
        self.platform_path = os.path.join(experiment.harness_dir(), self.q['platform'])
        self.plat = read_json(self.platform_path)
        self.deadline = deadline
        if self.deadline is None and self.q.get('deadline'):
            self.deadline = parse_deadline(self.q['deadline'])
        self.ignore_expect = ignore_expect
        self.proj_dir = self.q.get('proj_dir')
        self.status = {'name': self.name, 'host': socket.gethostname(), 'queue_file': queue_path,
                       'state': 'pending', 'deadline': self.deadline, 'proj_sync': None,
                       'steps': [dict(s, state='pending') for s in self.q['steps']]}

    # ---- status and persistence ------------------------------------------------

    def save(self):
        self.status['updated'] = time.time()
        path = status_path(self.name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(path, self.status)
        experiment.give_back(path)

    def sync(self, _out=None):
        """Copy results/ to persistent project storage, as the invoking user (root is
        squashed on the NFS mount). Failures are recorded, never fatal."""
        if not self.proj_dir:
            return
        dest = os.path.join(self.proj_dir, socket.gethostname().split('.')[0])
        src = os.path.join(experiment.harness_dir(), 'results') + '/'
        try:
            subprocess.run(as_invoking_user(['mkdir', '-p', dest]), check=True, timeout=60)
            subprocess.run(as_invoking_user(['rsync', '-a', src, dest + '/']), check=True, timeout=600,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            self.status['proj_sync'] = {'ok': True, 'at': time.time(), 'dest': dest}
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
            self.status['proj_sync'] = {'ok': False, 'at': time.time(), 'error': str(e)}
            log('WARNING: copy to %s failed: %s' % (dest, e))

    # ---- steps --------------------------------------------------------------------

    def remote_status(self, other):
        ssh = self.plat.get('remote', {}).get('ssh')
        if not ssh:
            raise RuntimeError('wait step needs platform.remote.ssh')
        path = status_path(other)
        out = subprocess.run(as_invoking_user(list(ssh) + ['cat', path]), stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True, timeout=60)
        if out.returncode != 0:
            return None
        try:
            return json.loads(out.stdout)
        except ValueError:
            return None

    def run_wait(self, step):
        local = 'wait_for_local_queue' in step
        other = step['wait_for_local_queue'] if local else step['wait_for_remote_queue']
        limit = time.time() + float(step.get('timeout_h', 6)) * 3600
        if self.deadline:
            limit = min(limit, self.deadline)
        log('waiting for queue %s on %s to finish' % (other, 'this node' if local else 'the remote node'))
        while time.time() < limit:
            if local:
                st = read_json(status_path(other)) if os.path.exists(status_path(other)) else None
            else:
                st = self.remote_status(other)
            if st and st.get('state') in FINAL_STATES:
                step['remote_state'] = st['state']
                return 'done'
            step['remote_state'] = st.get('state') if st else 'unreachable'
            self.save()
            time.sleep(60)
        return 'timeout'

    def run_spec(self, step):
        res = experiment.run_experiment(
            os.path.join(experiment.harness_dir(), step['spec']), self.platform_path,
            really=True, ignore_expect=self.ignore_expect, only=step.get('only'),
            deadline=self.deadline, after_run=self.sync)
        step.update({'results_dir': res['out'], 'runs_done': res['done'], 'runs_failed': res['failed']})
        try:
            analyze.summarize(res['out'])
            experiment.give_back(res['out'])
        except Exception as e:  # a summary failure must not stop the queue
            step['analyze_error'] = str(e)
        if res['stopped_at_deadline']:
            return 'stopped_deadline'
        return 'done' if not res['failed'] else 'done_with_errors'

    # ---- driver ------------------------------------------------------------------------

    def plan(self):
        """Dry run: show each spec's plan and blockers; check the peer and storage paths."""
        print('Queue %s on %s, platform %s' % (self.name, socket.gethostname(), self.q['platform']))
        if self.deadline:
            print('Deadline: %s (local time on this node)' % time.strftime('%Y-%m-%d %H:%M:%S %Z',
                                                                          time.localtime(self.deadline)))
        if self.proj_dir:
            # The target folder is created on first copy, so check the deepest existing ancestor.
            probe = self.proj_dir
            while not os.path.exists(probe) and os.path.dirname(probe) != probe:
                probe = os.path.dirname(probe)
            ok = subprocess.run(as_invoking_user(['test', '-w', probe])).returncode == 0
            print('Persistent copy: %s (%s)' % (self.proj_dir, ('writable' if ok else 'NOT writable')
                                                + ('' if probe == self.proj_dir else ', created on first copy')))
        for i, step in enumerate(self.q['steps']):
            print('\n=== step %d: %s' % (i + 1, step.get('spec') or 'wait for %s' % (
                step.get('wait_for_remote_queue') or step.get('wait_for_local_queue'))))
            if 'spec' in step:
                experiment.run_experiment(os.path.join(experiment.harness_dir(), step['spec']),
                                          self.platform_path, really=False,
                                          ignore_expect=self.ignore_expect, only=step.get('only'))
            elif 'wait_for_local_queue' in step:
                other = step['wait_for_local_queue']
                st = read_json(status_path(other)) if os.path.exists(status_path(other)) else None
                print('local queue %s: %s' % (other, st.get('state') if st else 'no status file yet'))
            else:
                ssh = self.plat.get('remote', {}).get('ssh') or []
                ok = ssh and subprocess.run(as_invoking_user(list(ssh) + ['true']), timeout=60,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
                print('peer reachable over ssh as %s: %s' % (os.environ.get('SUDO_USER') or 'you',
                                                             'yes' if ok else 'NO'))
        print('\nDry run only. Re-run with --yes to execute.')

    def run(self):
        self.status.update(state='running', started=time.time())
        self.save()
        stop = None
        for step in self.status['steps']:
            if stop:
                step['state'] = 'skipped'
                continue
            if self.deadline and time.time() >= self.deadline:
                step['state'] = 'skipped'
                stop = 'stopped_deadline'
                continue
            step.update(state='running', started=time.time())
            self.save()
            try:
                if 'spec' in step:
                    step['state'] = self.run_spec(step)
                    if step['state'] == 'stopped_deadline':
                        stop = 'stopped_deadline'
                else:
                    step['state'] = self.run_wait(step)
                    if step['state'] == 'timeout' and step.get('on_timeout', 'stop') == 'stop':
                        stop = 'stopped_wait'
            except SystemExit as e:
                if e.code == 130:  # Ctrl-C inside an experiment: stop the whole queue
                    step['state'] = 'interrupted'
                    self.status.update(state='interrupted', finished=time.time())
                    self.save()
                    raise
                step['state'] = 'blocked'  # preflight blockers
                step['error'] = 'preflight blockers (exit %s); see the queue log' % e.code
            except Exception as e:
                step['state'] = 'failed'
                step['error'] = repr(e)
                log('step failed: %r' % e)
            step['finished'] = time.time()
            self.sync()
            self.save()

        states = [s['state'] for s in self.status['steps']]
        if stop:
            final = stop
        elif all(s == 'done' for s in states):
            final = 'done'
        elif any(s in ('done', 'done_with_errors') for s in states):
            final = 'done_with_errors'
        else:
            final = 'failed'
        self.status.update(state=final, finished=time.time())
        self.save()
        self.sync()
        self.save()
        log('queue %s finished: %s' % (self.name, final))
        for s in self.status['steps']:
            log('  %-55s %s' % (s.get('spec') or 'wait ' + s.get('wait_for_remote_queue', ''), s['state']))
