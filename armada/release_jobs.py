"""Owner-approved release tickets stored outside realms, consumed by a separate host process."""
from __future__ import annotations

import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time

from . import development as policy, util
from .development_sandbox import head
from .request_context import RunContext


def _path():
    return policy._path().with_name('release-jobs.json')


def _read():
    return util.read_json_state(_path(), default=dict)


def _public(job):
    return {k:job[k] for k in ('id', 'project', 'version', 'commit', 'state', 'updated')}


def _set(job, state):
    job.update(state=state, updated=int(time.time()))


def _check(grant, version, commit):
    if (not grant['publisher'] or not re.fullmatch(r'[0-9]{1,5}(\.[0-9]{1,5}){2}', version)
            or not re.fullmatch('[a-f0-9]{40}', commit)):
        raise ValueError('A publisher, numeric version and full commit are required.')


def check_available(grant, version=None, *, data=None):
    """Prevent a synchronous request or another import from overtaking a queued release."""
    for old in (data if data is not None else _read()).get('jobs', {}).values():
        if (Path(old['grant']['path']) == Path(grant['path']) and
                (old['state'] in ('queued','running','stopping') or
                 (old['version'] == version and old['state'] in ('succeeded','interrupted')))):
            raise ValueError('Review the existing release before scheduling another.')


def submit(context, grant, version, commit, authorize):
    """Only call after a separate desktop approval for this exact queued release."""
    _check(grant, version, commit)
    ticket = secrets.token_hex(16)
    job = dict(id=ticket, root=context.realm.root, agent=context.agent, thread=context.thread,
               run=context.run_id, project=grant['project'], grant=grant, version=version,
               commit=commit, created=int(time.time()))
    _set(job, 'queued')

    def add(data):
        jobs = data.setdefault('jobs', {})
        check_available(grant, version, data=data)
        authorize()
        jobs[ticket] = job
    with util.file_lock(util.data_dir()/'development-import'):
        if head(policy.validate(context, grant)) != commit:
            raise ValueError('Release source changed.')
        util.mutate_json(_path(), add, default=dict)
    return _public(job)


def inspect_job(grant, ticket, *, cancel=False):
    """Expose only this grant generation's receipt. Never return private paths or process output."""
    def find(data):
        job = data.get('jobs', {}).get(ticket)
        if not job or job['grant'] != grant:
            raise ValueError('Unknown release ticket.')
        return job

    def stop(data):
        job = find(data)
        if job['state'] == 'queued':
            _set(job, 'cancelled')
        elif job['state'] == 'running':
            _set(job, 'stopping')
    data = util.mutate_json(_path(), stop) if cancel else _read()
    return _public(find(data))


def _execute(job):
    from .engine.process import supervise_command
    grant = job['grant']
    context = RunContext.capture(job['root'], job['agent'], job['thread'], job['run'])
    _check(grant, job['version'], job['commit'])
    if job['created'] > time.time() or time.time() - job['created'] > 3600:
        return 'expired'
    repo = policy.validate(context, grant)
    if head(repo) != job['commit']:
        return 'stale'
    exe = Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    args = [str(exe), '-NoProfile', '-NonInteractive', '-File', grant['publisher'],
            '-Repository', str(repo), '-Version', job['version'], '-Commit', job['commit']]
    done, stopped = threading.Event(), threading.Event()

    def allowed():
        try:
            return (inspect_job(grant, job['id'])['state'] == 'running'
                    and policy._read().get('grants', {}).get(grant['id']) == grant
                    and policy._digest(grant['publisher']) == grant['digest'])
        except (OSError, ValueError):
            return False

    def bind(proc):
        def watch():
            while not done.is_set():
                if not allowed():
                    stopped.set()
                    proc.kill()
                    break
                done.wait(.5)
        threading.Thread(target=watch, daemon=True).start()

    if not allowed():
        return 'cancelled'
    policy.record(grant, 'Release running', context.run_id, job['id'])
    try:
        result = supervise_command(args, cwd=str(util.data_dir()), timeout=7200,
                                    on_proc=bind, launch=subprocess.Popen)
    finally:
        done.set()
    if stopped.is_set() or not allowed() or result.cancelled or result.timed_out:
        return 'interrupted'
    if result.error or result.returncode != 0:
        return 'failed'
    if head(policy.validate(context, grant)) != job['commit']:
        return 'interrupted'
    return 'succeeded'


def consume():
    """Claim at most one job. A lost process may have published already. Never replay it."""
    jobs = _read().get('jobs', {})
    if not any(j['state'] in ('queued','running','stopping') for j in jobs.values()):
        return None
    with util.file_lock(util.data_dir()/'development-import', timeout=1):
        chosen = []
        def claim(data):
            for job in data['jobs'].values():
                if job['state'] in ('running','stopping'):
                    _set(job, 'interrupted')
                elif job['state'] == 'queued' and not chosen:
                    _set(job, 'running')
                    chosen.append(job)
        util.mutate_json(_path(), claim)
        if not chosen:
            return None
        job, = chosen
        try:
            outcome = _execute(job)
        except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError):
            outcome = 'interrupted'
        def finish(data):
            current = data['jobs'][job['id']]
            _set(current, 'interrupted' if current['state'] == 'stopping' else outcome)
        result = util.mutate_json(_path(), finish)['jobs'][job['id']]
        policy.record(job['grant'], 'Release ' + result['state'], job['run'], job['id'])
        return _public(result)


def main():
    """The host starts this from a trusted installation, never the project checkout."""
    import argparse
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['once','serve','status'])
    action = parser.parse_args().action
    if action == 'status':
        print(json.dumps([_public(j) for j in _read().get('jobs', {}).values()], indent=2))
        return 0
    while True:
        try:
            receipt = consume()
        except util.FileLockTimeout:
            if action == 'once':
                raise
            receipt = None
        if receipt:
            print(json.dumps(receipt), flush=True)
        if action == 'once':
            return int(bool(receipt and receipt['state'] != 'succeeded'))
        time.sleep(2)


if __name__ == '__main__':
    raise SystemExit(main())
