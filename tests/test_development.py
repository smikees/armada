"""No live worker, credentials, publication or Windows Sandbox in the isolated suite."""
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from armada import development as dev, development_tools as tools, runner, util, worker
from armada.development_sandbox import configuration, git, head
from armada.execution import TurnRequest
from armada.request_context import RunContext
from armada.engine import MockEngine
from armada.engine.base import RunResult


@pytest.fixture
def project(tmp_path, monkeypatch):
    root, repo = tmp_path / 'realm', tmp_path / 'checkout'
    folder = root / 'agents' / 'a'
    folder.mkdir(parents=True)
    (folder / 'agent.json').write_text('{"id":"a"}')
    (root / 'realm.json').write_text('{"name":"Sample"}')
    repo.mkdir()
    git(repo, 'init', '-b', 'main')
    git(repo, 'config', 'user.name', 'Fixture')
    git(repo, 'config', 'user.email', 'fixture@example.invalid')
    (repo/'value.py').write_text('value = 1\n')
    git(repo, 'add', 'value.py')
    git(repo, 'commit', '-m', 'Initial')
    monkeypatch.setattr(worker, 'require', lambda:dict(sid='test',home=tmp_path/'worker',allowed_roots=[],protected_roots=[]))
    monkeypatch.setattr(dev, '_private_checkout', lambda repo:None)
    # Stub only the development machine check. Real worker launches stay off in tests.
    from types import SimpleNamespace
    monkeypatch.setattr(dev, 'worker', SimpleNamespace(require=lambda:worker.require(),enabled=lambda:True))
    monkeypatch.setattr(dev, 'confirm', lambda *args:True)
    ctx = RunContext.capture(root, 'a', 'main')
    return ctx, repo, dict(action='grant', agent='a', project='demo', path=str(repo))


def request(project, **kw):
    ctx, repo, body = project
    dev.change(ctx.realm.root, {**body, **kw})
    msg = '/develop demo change value'
    return TurnRequest(ctx, msg, allow_tools=True, development=dev.select(ctx, msg))


def test_disabled_and_rejected(project, monkeypatch):
    ctx, repo, body = project
    assert dev.select(ctx, 'quoted /develop demo example') is None
    with pytest.raises(ValueError):
        dev.select(ctx, '/develop demo try')
    monkeypatch.setattr(dev, 'confirm', lambda *args:False)
    with pytest.raises(ValueError):
        request(project)
    assert not dev.status(ctx.realm.root)['grants']
    assert dev.status(ctx.realm.root)['events'][0]['action'] == 'Grant declined'


@pytest.mark.parametrize('bad', ['task','job','inbox_message','spoken_reply','admitted_turn'])
def test_only_direct_turn(project, bad):
    req = request(project)
    with pytest.raises(ValueError):
        tools.DevelopmentTools(replace(req, **{bad:True}), lambda:False)


def test_other_agent_revocation_and_regrant(project):
    req = request(project)
    ctx, repo, body = project
    with pytest.raises(ValueError):
        dev.select(replace(ctx, agent='b'), req.message)
    assert not dev.select(ctx, 'ordinary turn')
    broker = tools.DevelopmentTools(req, lambda:False)
    assert 'request_release' not in {t['name'] for t in broker.tools()}
    dev.change(ctx.realm.root, dict(action='revoke',id=req.development['id']))
    request(project)
    with pytest.raises(ValueError):
        broker.call('sandbox_command', dict(command='Get-Date'))
    with pytest.raises(ValueError):
        tools.DevelopmentTools(req, lambda:False)


def test_realm_and_worker_share_rejected(project, monkeypatch):
    ctx, repo, body = project
    with pytest.raises(ValueError):
        dev.change(ctx.realm.root, {**body,'path':ctx.realm.root})
    monkeypatch.setattr(worker, 'require', lambda:dict(sid='test', home=repo.parent/'worker', allowed_roots=[str(repo.parent)], protected_roots=[]))
    with pytest.raises(ValueError):
        request(project)


def test_sandbox_mapping():
    doc = ET.fromstring(configuration([('A&B',r'C:\Input',False), ('output',r'C:\Output',True)], False))
    assert doc.findtext('Networking') == doc.findtext('ClipboardRedirection') == 'Disable'
    assert [f.text for f in doc.findall('.//ReadOnly')] == ['true', 'false']
    assert ET.fromstring(configuration([],True)).findtext('Networking') == 'Enable'


def test_guest_commands_use_new_read_only_inputs(tmp_path, monkeypatch):
    from armada.development_sandbox import Sandbox
    from types import SimpleNamespace
    box = Sandbox.__new__(Sandbox)
    box.temp = SimpleNamespace(name=tmp_path)
    box.exchange = tmp_path / 'exchange'
    box.exchange.mkdir()
    box.running = True
    mounts = []

    def wsb(verb, *args):
        if verb == 'share':
            flag, folder, target, mount = args
            assert (flag, target) == ('--host-path', '--sandbox-path')
            folder = Path(folder)
            assert mount == 'C:\\Command' + folder.name
            assert folder not in mounts
            assert (folder / 'command.ps1').read_text(encoding='utf-8-sig').endswith(f'exit {len(mounts)}')
            assert '-ExecutionPolicy RemoteSigned' in (folder / 'run.cmd').read_text()
            mounts.append(folder)
        else:
            assert verb == 'exec' and args[-1].endswith(mounts[-1].name + '\\run.cmd')
            token = mounts[-1].name
            (box.exchange / (token + '.code')).write_text(str(len(mounts)-1))
            (box.exchange / (token + '.txt')).write_bytes(b'guest')

    monkeypatch.setattr(box, '_wsb', wsb)
    for code in (0, 1):
        assert box.run(f'exit {code}') == {'exit_code':code, 'output':'guest'}
    assert len(mounts) == 2


@pytest.mark.parametrize('reply', [b'{"ExitCode":1}', b'{}', b'null', b'{"ExitCode":false}', b''])
def test_guest_wrapper_failure_is_not_cli_success(monkeypatch, reply):
    from armada.development_sandbox import Sandbox
    box = Sandbox.__new__(Sandbox)
    box.cli, box.identity = 'wsb', 'test'

    def launch(args, **kw):
        assert '--raw' in args and kw['timeout'] == 120
        return subprocess.CompletedProcess(args, 0, stdout=reply)

    monkeypatch.setattr(subprocess, 'run', launch)
    with pytest.raises((ValueError, OSError)):
        box._wsb('exec')


def test_chat_import_and_simulated_publication(project, tmp_path, monkeypatch):
    ctx, repo, body = project
    publisher = util.data_dir()/'publishers'/'test.ps1'
    publisher.parent.mkdir(parents=True, exist_ok=True)
    publisher.write_text('exit 0')
    req = request(project, publisher=str(publisher), network=True)
    before = head(repo)
    approvals, releases = [], []
    monkeypatch.setattr(dev, 'confirm', lambda title,text: approvals.append(title) or True)

    class FixtureGuest:
        def __init__(self, path, sha, network):
            assert network and sha == before
            self.guest = tmp_path / 'guest'
            import zipfile
            archive = tmp_path / 'project.zip'
            git(path, 'archive', '--format=zip', '--output='+str(archive), sha)
            with zipfile.ZipFile(archive) as source:
                source.extractall(self.guest)
            git(self.guest, 'init', '-b', 'main')
            git(self.guest, 'add', '-A')
            git(self.guest, '-c', 'user.name=Agent', '-c', 'user.email=test@example.invalid',
                'commit', '-m', 'Snapshot')
        def run(self, command):
            assert command == 'test'
            (self.guest/'value.py').write_text('value = 2\n')
            (self.guest/'check.py').write_text('from value import value\nassert value == 2\n')
            subprocess.run([sys.executable,'-B','check.py'],cwd=self.guest,check=True)
            return {'exit_code':0}
        def patch(self):
            git(self.guest,'add','-A')
            return git(self.guest,'diff','--cached','--binary')
        def close(self):
            pass

    monkeypatch.setattr(tools, 'Sandbox', FixtureGuest)
    from armada.engine import process
    def simulate(args, **kw):
        releases.append(args)
        return process.ProcessResult(returncode=0)
    monkeypatch.setattr(process, 'supervise_command', simulate)

    class Agent(MockEngine):
        def run(self, system, prompt, **kw):
            assert 'Development mode' in system
            broker = self.managed_tools
            assert not self.network_access and not self.writable_roots
            broker.call('sandbox_command', {'command':'test'})
            sha = broker.call('commit_changes', {'summary':'Test commit'})['commit']
            with pytest.raises(ValueError):
                broker.call('request_release', dict(version='1.0.0',commit=before))
            assert broker.call('request_release', dict(version='1.0.0',commit=sha))['ok']
            with pytest.raises(ValueError):
                broker.call('request_release', dict(version='1.0.0',commit=sha))
            return RunResult(ok=True, output='Done')

    result = runner.chat_stream(ctx.realm.root, 'a','main',req.message,lambda e:None, engine=Agent(),
                                allow_tools=True, context=ctx, development=req.development)
    assert result['ok'], result
    assert (repo/'value.py').read_text() == 'value = 2\n' and (repo/'check.py').exists()
    assert approvals == ['Start development?','Apply patch and commit locally?','Publish release?']
    assert len(releases)==1 and releases[0][-1] == head(repo) != before


def test_reject_modified_publisher(project):
    publisher = util.data_dir() / 'publishers' / 'test.ps1'
    publisher.parent.mkdir(parents=True, exist_ok=True)
    publisher.write_text('exit 0')
    req = request(project, publisher=str(publisher))
    publisher.write_text('exit 1')
    with pytest.raises(ValueError):
        dev.validate(req.context, req.development)


@pytest.fixture
def release_request(project):
    publisher = util.data_dir()/'publishers'/'test.ps1'
    publisher.parent.mkdir(parents=True, exist_ok=True)
    publisher.write_text('exit 0')
    return request(project, publisher=str(publisher))


def enqueue(req):
    with tools.DevelopmentTools(req, lambda:False) as broker:
        return broker.call('queue_release', dict(version='1.0.0', commit=broker.base))


@pytest.mark.parametrize('operation,expected', [
    ('publish','succeeded'),('fail','failed'),('cancel','cancelled'),('revoke','interrupted'),
    ('script','interrupted'),('dirty','interrupted'),('crash','interrupted'),('expire','expired'),
    ('timeout','interrupted'),('stop','interrupted')])
def test_durable_release(release_request, monkeypatch, operation, expected):
    from armada import release_jobs as jobs
    from armada.engine import process
    req, attempted = release_request, []
    grant = req.development
    def fake(args, **kw):
        attempted.append(args)
        if operation == 'stop':
            jobs.inspect_job(grant, ticket, cancel=True)
        return process.ProcessResult(returncode=int(operation == 'fail'), stdout='secret-output',
                                     timed_out=operation == 'timeout')
    monkeypatch.setattr(process, 'supervise_command', fake)
    receipt = enqueue(req)
    ticket = receipt['id']
    assert receipt['state'] == 'queued' and 'root' not in receipt
    with pytest.raises(ValueError,match='existing'):
        jobs.check_available(grant, '1.0.0')
    with pytest.raises(ValueError,match='existing'):
        jobs.check_available(grant)
    with pytest.raises(ValueError,match='Unknown'):
        jobs.inspect_job({**grant, 'id':'other'}, ticket, cancel=True)
    with pytest.raises(ValueError,match='existing'):
        enqueue(req)
    if operation == 'revoke':
        dev.change(req.context.realm.root,dict(action='revoke',id=grant['id']))
    elif operation == 'cancel':
        jobs.inspect_job(grant, ticket, cancel=True)
    elif operation == 'script':
        Path(grant['publisher']).write_text('exit 1')
    elif operation == 'dirty':
        (Path(grant['path'])/'value.py').write_text('x=2')
    elif operation in ('crash','expire'):
        util.mutate_json(jobs._path(),lambda data:data['jobs'][ticket].update(
            {'state':'running'} if operation == 'crash' else {'created':1}))
    jobs.consume()
    assert jobs.consume() is None
    assert jobs.inspect_job(grant,ticket)['state'] == expected
    jobs.check_available(grant)
    if expected in ('succeeded','interrupted'):
        with pytest.raises(ValueError,match='existing'):
            jobs.check_available(grant,'1.0.0')
    assert 'secret-output' not in jobs._path().read_text()
    assert len(attempted) == int(operation in ('publish','fail','timeout','stop'))
    if attempted:
        assert attempted[0][-1] == receipt['commit']


def test_denied_queue_has_no_job(release_request,monkeypatch):
    from armada import release_jobs as jobs
    with tools.DevelopmentTools(release_request, lambda:False) as broker:
        monkeypatch.setattr(dev,'confirm',lambda *a:False)
        with pytest.raises(ValueError,match='declined'):
            broker.call('queue_release',dict(version='1.0.0',commit=broker.base))
        assert not jobs._path().exists()


def test_cancel_and_owner_denial(project,monkeypatch):
    broker = tools.DevelopmentTools(request(project),lambda:True)
    with pytest.raises(ValueError):
        broker.call('sandbox_command', {'command':'unused'})
    monkeypatch.setattr(dev, 'confirm', lambda *args:False)
    with pytest.raises(ValueError):
        tools.DevelopmentTools(broker_request(project),lambda:False)


def broker_request(project):
    ctx = project[0]
    message = '/develop demo denied'
    return TurnRequest(ctx, message, allow_tools=True, development=dev.select(ctx,message))


def test_http_owner_chat_managed_transport_and_unrelated_turn(project, monkeypatch):
    """Use the production authenticated route, SSE, coordinator and real stdio MCP transport."""
    import http.client
    import json
    import os
    from tests.golden_support import ServedRealm
    from armada.engine import CodexEngine
    ctx, repo, body = project
    seen = []

    class Adapter(CodexEngine):
        def _execution_probe(self, request, on_proc):
            return {'ok':True}

        def _launcher(self):
            return ['fixture']

        def run_stream(self, system, prompt, **kwargs):
            broker = getattr(self, 'managed_tools', None)
            seen.append(bool(broker))
            if broker:
                self._mcp_args = lambda *a, **k: []
                args = self._args(None,True,None,(),cwd=kwargs['cwd'])
                assert 'read-only' in args and 'features.shell_tool=false' in args
                assert '--add-dir' not in args and broker.token not in str(args)
                spec = broker.server_config
                msg = json.dumps(dict(id=1,method='tools/list',jsonrpc='2.0'))
                child = subprocess.run([spec['command'], *spec['args']], input=msg+'\n',
                    env={**os.environ,**spec['env']},capture_output=True,timeout=10,text=True,check=True)
                items = json.loads(child.stdout)['result']['tools']
                assert {t['name'] for t in items} == {'sandbox_command','commit_changes'}
                assert 'Network in guest: False' in system
            return RunResult(ok=True,output='Fixture complete')

    monkeypatch.setattr(runner,'_select_engine',lambda *a, **k: Adapter())
    monkeypatch.setattr('armada.routes.agents.AgentRoutes._autoname_thread', lambda *args:None)
    with ServedRealm(ctx.realm.root) as server:
        response = server.post('/api/development',body)
        assert response['ok'], response
        for i,message in enumerate(['/develop demo test','plain followup']):
            conn = http.client.HTTPConnection('127.0.0.1', server.port, timeout=30)
            try:
                conn.request('POST','/api/chat-stream',json.dumps(dict(agent='a',thread='main',message=message,tid='dev-'+str(i))),
                             {**server.auth_headers(),'Content-Type':'application/json','X-Armada-Realm':ctx.realm.realm_id})
                result = conn.getresponse()
                assert result.status == 200
                events = [json.loads(line[6:]) for line in result if line.startswith(b'data: ')]
                assert any(evt['kind']=='done' and evt['ok'] for evt in events), events
            finally:
                conn.close()
        assert seen == [True,False]
        assert not server.post('/api/development',dict(action='revoke',id=response['grants'][0]['id']))['grants']


def test_staged_workflow_requires_fresh_evidence(tmp_path, monkeypatch):
    from tools import publish_release as release
    monkeypatch.setattr(release, 'ROOT',tmp_path)
    report = tmp_path / 'build/owner-staged-1.0.0.json'
    report.parent.mkdir()
    report.write_text('{"ok":true}')
    def fake(args, **kw):
        assert not report.exists()
        assert Path(args[0]) == tmp_path/'build/installer/ARMADA/python/python.exe'
        assert kw['check'] and kw['cwd'] == tmp_path/'build/installer/ARMADA'
        report.write_text('{"ok":false}')
    monkeypatch.setattr(release.subprocess, 'run', fake)
    with pytest.raises(SystemExit, match='Missing packaged'):
        release.verify_staged_owner_workflow('1.0.0')


def test_worker_environment_does_not_inherit_owner_mcp_secrets(monkeypatch, tmp_path):
    import os
    value = {'username':'fixture','home':str(tmp_path),'path':[]}
    monkeypatch.setenv('ARMADA_TOOL_TOKEN','not-for-child')
    assert 'ARMADA_TOOL_TOKEN' not in worker.environment(value,dict(os.environ))
    child = worker.environment(value,{'ARMADA_TOOL_TOKEN':'once','ARMADA_TOOL_ENDPOINT':'http://127.0.0.1:1234/tools'})
    assert child['ARMADA_TOOL_TOKEN'] == 'once'


def test_reject_change_during_approval(project, monkeypatch):
    req = request(project)
    def revoke(title, text):
        dev.change(req.context.realm.root,dict(action='revoke',id=req.development['id']))
        return True
    monkeypatch.setattr(dev,'confirm',revoke)
    with pytest.raises(ValueError,match='revoked'):
        tools.DevelopmentTools(req,lambda:False)


def test_git_diff_rejects_protected_paths(project):
    ctx, repo, body = project
    patch = b'diff --git a/.env b/.env\nnew file mode 100644\n--- /dev/null\n+++ b/.env\n@@ -0,0 +1 @@\n+synthetic\n'
    with pytest.raises(ValueError,match='Protected'):
        tools.review(repo,patch)
    assert not (repo/'.env').exists()


def test_no_host_fallback_if_sandbox_fails(project,monkeypatch):
    req = request(project)
    broker = tools.DevelopmentTools(req,lambda:False)
    def unavailable(*args):
        raise OSError('Sandbox unavailable')
    monkeypatch.setattr(tools,'Sandbox',unavailable)
    with pytest.raises(OSError,match='Sandbox unavailable'):
        broker.call('sandbox_command',dict(command='Write-Output fixture'))
    assert broker.box is None
    assert dev.status(req.context.realm.root)['events'][0]['action']=='sandbox_command failed'


@pytest.mark.skipif(sys.platform != 'win32', reason='Requires the native PowerShell publisher process')
@pytest.mark.parametrize('operation', ['finish', 'cancel', 'revoke'])
def test_private_publisher_process_after_chat(project, operation):
    """Use synthetic policy and a real, local-only PowerShell child in the isolated test home."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from armada import release_jobs as jobs
    publisher = util.data_dir() / 'publishers' / 'rehearsal.ps1'
    publisher.parent.mkdir(parents=True, exist_ok=True)
    publisher.write_text(
        "param($Repository,$Version,$Commit)\n"
        "if ($Version -ne '1.0.0' -or !(Test-Path -LiteralPath $Repository)) { exit 3 }\n"
        "Set-Content -LiteralPath (Join-Path $PSScriptRoot 'start') -Value $Commit -Encoding Ascii\n"
        + ('' if operation == 'finish' else 'Start-Sleep -Seconds 30\n')
        + "Set-Content -LiteralPath (Join-Path $PSScriptRoot 'end') -Value $Version\n")
    req = request(project, publisher=str(publisher))
    grant = req.development
    receipt = enqueue(req)  # Leaves the development turn before the service starts.
    assert receipt['state'] == 'queued'
    marker = publisher.with_name('start')
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(jobs.consume)
        deadline = time.monotonic() + 15
        while not marker.exists() and not future.done() and time.monotonic() < deadline:
            time.sleep(.05)
        if operation == 'cancel':
            jobs.inspect_job(grant, receipt['id'], cancel=True)
        elif operation == 'revoke':
            dev.change(req.context.realm.root, dict(action='revoke', id=grant['id']))
        result = future.result(timeout=15)
    assert result['state'] == ('succeeded' if operation == 'finish' else 'interrupted')
    assert marker.read_text().strip() == receipt['commit']
    assert publisher.with_name('end').exists() == (operation == 'finish')
    assert jobs.consume() is None
