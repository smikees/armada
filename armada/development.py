"""Machine-only development grants. Only the authenticated desktop can start one turn."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import secrets

from . import access_policy, clock, inspection, realm_registry, util, worker
from .request_context import RealmContext


def _path():
    folder = util.data_dir().resolve()
    if any((p / 'realm.json').is_file() for p in (folder, *folder.parents)):
        raise ValueError('Development records must be outside every realm.')
    return folder / 'development.json'


def _read():
    return util.read_json_state(_path(), default=dict)


def _identity(root):
    return RealmContext.capture(root).realm_id


def status(root):
    state = _read()
    realm = _identity(root)
    return dict(grants=[g for g in state.get('grants', {}).values() if g['realm'] == realm],
                events=[e for e in state.get('events', []) if e['realm'] == realm][-50:][::-1])


def record(grant, action, run='', detail='', *, edit=None):
    entry = dict(realm=grant['realm'], agent=grant['agent'], project=grant['project'],
                 time=clock.now().isoformat(timespec='seconds'), action=action, run=run,
                 grant=grant['id'], detail=detail)
    def change(state):
        if edit:
            edit(state.setdefault('grants', {}))
        state['events'] = (state.get('events', []) + [entry])[-2000:]
    util.mutate_json(_path(), change, default=dict)


def confirm(title, text):
    """The worker has a different account and window station. Never take a chat answer."""
    import ctypes
    if os.name != 'nt':
        raise ValueError('Development requires the Windows desktop.')
    # Yes/No, default No, warning, foreground. No approval on dialog failure.
    return ctypes.windll.user32.MessageBoxW(None, text, 'ARMADA | ' + title, 0x10134) == 6


def _local(value):
    path = Path(value)
    if not path.is_absolute() or str(path).startswith('\\\\') or path == Path(path.anchor):
        raise ValueError('Choose an absolute local path.')
    return inspection.checked_path(path, [path.anchor], must_exist=True)


def _private_checkout(repo):
    """Refuse worker-writable roots and replaceable parents even outside configured shares."""
    import ctypes as c
    from ctypes import wintypes as w
    kernel = c.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [w.LPCWSTR,w.DWORD,w.DWORD,w.LPVOID,w.DWORD,w.DWORD,w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    with worker.filesystem_identity():
        for path in (repo / '.git', repo, *repo.parents):
            if path.parent == path:
                continue
            rights = [0x10000, 0x40, 0x40000, 0x80000]  # delete, delete-child, write DAC/owner
            if path in (repo, repo / '.git'):
                rights.extend([2,4])  # add file or directory
            for access in rights:
                handle = kernel.CreateFileW(str(path),access,7,None,3,0x02000000,None)
                if handle != c.c_void_p(-1).value:
                    kernel.CloseHandle(handle)
                    raise ValueError('The worker can modify the checkout or replace its parents. Use an owner-private clone.')
                if c.get_last_error() != 5:
                    raise OSError('Could not verify the checkout permissions.')


def _check_machine(root, repo, publisher=''):
    info = worker.require()
    if not worker.enabled():
        raise ValueError('The isolated Windows worker must be enabled.')
    protected = [Path(__file__).resolve().parents[1], Path(os.sys.executable).resolve().parent,
                 _path().parent, Path(root).resolve(), Path.home(), Path(info['home']).resolve(),
                 Path.home()/'.ssh', Path.home()/'.aws', Path.home()/'.gnupg',
                 *(Path(r['path']).resolve() for r in realm_registry.load()),
                 *(Path(r).resolve() for r in info['allowed_roots'] + info['protected_roots'])]
    # A project may sit under the profile, but never include the entire profile.
    if any(p.is_relative_to(repo) or (p != Path.home() and repo.is_relative_to(p)) for p in protected):
        raise ValueError('Choose a separate checkout outside ARMADA, worker shares and realms.')
    if any((p / 'realm.json').exists() for p in (repo, *repo.parents)):
        raise ValueError('A realm cannot be a development checkout.')
    if not inspection.checked_path(repo / '.git', [repo], must_exist=True).is_dir():
        raise ValueError('Choose a standalone Git clone with its own .git directory.')
    if publisher:
        script = _local(publisher)
        if script.suffix.lower() != '.ps1' or script.is_relative_to(repo) or not script.is_relative_to(_path().parent / 'publishers'):
            raise ValueError('Use a reviewed PowerShell script in the private publishers folder.')
    _private_checkout(repo)
    return info['sid']


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if path else ''


def change(root, body):
    realm = _identity(root)
    if body.get('action') == 'status':
        return status(root)
    if body.get('action') == 'revoke':
        grant = _read().get('grants', {}).get(body.get('id'))
        if not grant or grant['realm'] != realm:
            raise ValueError('Unknown development grant.')
        record(grant, 'Revoked', edit=lambda grants: grants.pop(grant['id'], None))
        return status(root)
    if body.get('action') != 'grant':
        raise ValueError('Unknown development action.')
    agent = util.safe_seg(body['agent'], 'agent')
    project = body['project']
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', project):
        raise ValueError('Use a short project name with letters, digits, hyphens or underscores.')
    if not (Path(root) / 'agents' / agent / 'agent.json').is_file():
        raise ValueError('Unknown agent.')
    if access_policy.load(root, agent).scoped:
        raise ValueError('The current file policy prohibits shell access.')
    repo = _local(body['path'])
    script = str(_local(body['publisher'])) if body.get('publisher') else ''
    sid = _check_machine(root, repo, script)
    grant = dict(id=secrets.token_hex(16), realm=realm, agent=agent, project=project,
                 path=str(repo), worker=sid, publisher=script, digest=_digest(script),
                 file_id=str(repo.stat().st_ino), network=body.get('network') is True)
    def insert(grants):
        if any(all(g[k] == grant[k] for k in ('realm', 'agent', 'project')) for g in grants.values()):
            raise ValueError('Revoke the existing grant before replacing it.')
        grants[grant['id']] = grant
    if not confirm('Grant development access?', scope(grant) + '\n\nRealm: ' + str(root)
                   + '\nEach turn, import and publication needs separate confirmation.'):
        record(grant, 'Grant declined')
        raise ValueError('Development access declined.')
    record(grant, 'Granted', detail=str(repo), edit=insert)
    return status(root)


def scope(grant):
    return (f"{grant['agent']} / {grant['project']}\n{grant['path']}\n"
            f"Sandbox network: {'enabled' if grant['network'] else 'disabled'}\n"
            f"Publisher: {grant['publisher'] or 'disabled'}\n{grant['digest']}")


def select(context, message):
    """Called only at direct chat ingress. Capture the grant generation before queuing."""
    if not isinstance(message, str) or not re.match(r'^/develop(?:\s|$)', message):
        return None
    parts = message.split(maxsplit=2)
    if len(parts) != 3:
        raise ValueError('Use /develop project followed by your request.')
    for grant in status(context.realm.root)['grants']:
        if grant['agent'] == context.agent and grant['project'] == parts[1]:
            return grant
    raise ValueError('No grant for this project and agent. Open Settings > Realm > Development.')


def validate(context, grant):
    if (context.realm.realm_id != grant['realm'] or context.agent != grant['agent']
            or _read().get('grants', {}).get(grant['id']) != grant):
        raise ValueError('Development access expired or was revoked.')
    root = context.realm.root
    repo = _local(grant['path'])
    if (str(repo.stat().st_ino) != grant['file_id'] or access_policy.load(root, context.agent).scoped
            or _check_machine(root, repo, grant['publisher']) != grant['worker']
            or _digest(grant['publisher']) != grant['digest']):
        raise ValueError('Development scope changed. Revoke and grant again.')
    return repo


def approve(context, grant, operation, details):
    validate(context, grant)
    allowed = confirm(operation + '?', scope(grant) + '\nThread: ' + context.thread + '\n\n' + details)
    record(grant, operation + (' approved' if allowed else ' declined'), context.run_id, details)
    if not allowed:
        raise ValueError('Owner declined this operation.')
    return validate(context, grant)
