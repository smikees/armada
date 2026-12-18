"""Release validation must fail before publishing on stale or unsuccessful evidence."""
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from tools import publish_release, release_gate
from tools import sandbox_test


def test_process_guard_preserves_the_subclass_contract():
    class Child(subprocess.Popen):
        pass
    assert issubclass(Child, subprocess.Popen)


def test_vm_report_sharing_violation_can_be_retried(tmp_path, monkeypatch):
    report = tmp_path/'report.txt'
    report.write_text('DONE',encoding='utf-8')
    with monkeypatch.context() as patch:
        def locked(*a,**kw): raise PermissionError('VM is writing')
        patch.setattr(Path,'read_text',locked)
        assert sandbox_test.read_report(report) == ''
    assert sandbox_test.read_report(report) == 'DONE'


@pytest.mark.parametrize('text,passed', [('SHA256: exact\nPASS ok\nDONE',True),
    ('SHA256: stale\nPASS ok\nDONE',False),('SHA256: exact\nFAIL dependency\nDONE',False),
    ('SHA256: exact\nPASS incomplete',False)])
def test_vm_evidence_requires_completion_success_and_exact_artifact(tmp_path,text,passed):
    assert sandbox_test.save_evidence(tmp_path,Path('setup.exe'),'exact',tmp_path/'report.txt',text) == passed
    assert json.loads((tmp_path/'evidence.json').read_text())['passed'] == passed


@pytest.mark.parametrize('method', ['connect', 'connect_ex'])
def test_default_tests_refuse_external_connections(method):
    with socket.socket() as client, pytest.raises(pytest.fail.Exception, match='non-loopback'):
        getattr(client, method)(('203.0.113.1', 443))


@pytest.mark.parametrize('command', [['claude.exe'], ['codex.cmd'], ['agy'],
    ['node.exe', 'C:/temp/node_modules/@openai/codex/bin/codex.js']])
def test_default_tests_refuse_provider_launches(command):
    with pytest.raises(pytest.fail.Exception, match='real provider'):
        subprocess.Popen(command)


def test_gate_uses_a_private_home_and_propagates_failure(monkeypatch):
    monkeypatch.setattr(release_gate, 'verify_dependencies', lambda: None)
    def fail(command, **kw):
        assert kw['env']['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] == '1'
        assert kw['env']['ARMADA_NO_EXTERNAL_NOTIFY'] == '1'
        assert 'ARMADA_TEST_REALM' not in kw['env']
        assert Path(kw['env']['HOME']).is_dir()
        assert kw['check'] and 'error::pytest.PytestUnhandledThreadExceptionWarning' in command
        raise subprocess.CalledProcessError(1, command)
    monkeypatch.setattr(subprocess, 'run', fail)
    with pytest.raises(subprocess.CalledProcessError): release_gate.run()


@pytest.mark.parametrize('ci', [[], [{'head_sha':'old','event':'push','status':'completed','conclusion':'success'}],
    [{'head_sha':'current','event':'push','status':'completed','conclusion':'failure'}],
    [{'head_sha':'current','event':'pull_request','status':'completed','conclusion':'success'}]])
def test_publish_refuses_absent_stale_failed_or_pr_only_ci(monkeypatch, ci):
    monkeypatch.setattr(release_gate, 'run', lambda: None)
    def fake_run(*args, **kw):
        if args[:2] == ('git', 'status'): return ''
        if args[:2] == ('git', 'fetch'): return ''
        if args[:2] == ('git', 'rev-parse'): return 'current'
        if 'api' in args: return json.dumps({'workflow_runs':ci})
        pytest.fail('Publishing must not be reached')
    monkeypatch.setattr(publish_release, '_run', fake_run)
    wait=publish_release.wait_for_ci
    monkeypatch.setattr(publish_release,'wait_for_ci',lambda sha:wait(sha,timeout=0))
    with pytest.raises(SystemExit, match='Windows CI'): publish_release.main()


def test_publish_waits_for_pending_exact_source_ci(monkeypatch):
    _selected_ci(monkeypatch, change={'event':'push'})
    selected = publish_release._run
    responses=iter(['in_progress','completed'])
    def read(*args):
        if 'head_sha=current' not in args:
            return selected(*args)
        status=next(responses)
        return json.dumps({'workflow_runs':[{'id':123,'head_sha':'current','event':'push',
            'status':status,'conclusion':'success' if status=='completed' else None}]})
    sleeps=[]
    monkeypatch.setattr(publish_release,'_run',read)
    monkeypatch.setattr(publish_release.time,'sleep',sleeps.append)
    publish_release.wait_for_ci('current')
    assert len(sleeps)==1


def _selected_ci(monkeypatch, *, change=None, job_change=None):
    from armada import runtime_spec
    run = {'id':123, 'head_sha':'current', 'head_branch':'main', 'repository':{'full_name':'smikees/armada'},
           'path':'.github/workflows/windows-ci.yml', 'event':'workflow_dispatch',
           'status':'completed', 'conclusion':'success', 'html_url':'https://github.com/ci/123'}
    run.update(change or {})
    jobs = [{'name':name, 'status':'completed', 'conclusion':'success'} for name in
            (f'tests ({runtime_spec.PYTHON_VERSION})', 'tests (3.14)', 'relay')]
    if job_change:
        jobs[0].update(job_change)
    monkeypatch.setattr(publish_release, '_run', lambda *args:
                        json.dumps({'jobs':jobs} if '/jobs?' in args[-1] else run))


def test_publish_accepts_verified_manual_exact_main_workflow(monkeypatch):
    _selected_ci(monkeypatch)
    evidence = publish_release.wait_for_ci('current', timeout=0, run_id=123)
    assert evidence == {'run_id':123, 'event':'workflow_dispatch', 'url':'https://github.com/ci/123'}


@pytest.mark.parametrize('change', [{'head_sha':'old'}, {'head_branch':'other'},
    {'path':'.github/workflows/other.yml'}, {'repository':{'full_name':'other/repo'}},
    {'event':'pull_request'}, {'conclusion':'failure'}, {'status':'queued'}])
def test_selected_ci_cannot_substitute_other_source_or_incomplete_evidence(monkeypatch, change):
    _selected_ci(monkeypatch, change=change)
    with pytest.raises(SystemExit, match='Windows CI'):
        publish_release.wait_for_ci('current', timeout=0, run_id=123)


@pytest.mark.parametrize('change', [{'conclusion':'skipped'}, {'conclusion':'failure'},
                                   {'name':'unrelated job'}, {'status':'in_progress'}])
def test_selected_ci_requires_every_expected_job_to_pass(monkeypatch, change):
    _selected_ci(monkeypatch, job_change=change)
    with pytest.raises(SystemExit, match='Windows CI'):
        publish_release.wait_for_ci('current', timeout=0, run_id=123)


def test_publish_rejects_a_commit_changed_during_the_local_gate(monkeypatch):
    changed=[]
    monkeypatch.setattr(release_gate,'run',lambda:changed.append(True))
    def read(*args,**kw):
        if args[:2]==('git','status'):return ''
        if args[:2]==('git','rev-parse'):return 'new' if changed else 'original'
        pytest.fail('Release must stop before fetching CI or building artifacts')
    monkeypatch.setattr(publish_release,'_run',read)
    with pytest.raises(SystemExit,match='Source changed during the local gate'):
        publish_release.main()

@pytest.mark.parametrize('change', [{'head_branch':'other'}, {'id':124}, {'event':'workflow_dispatch'},
                                     {'missing_job':True}])
def test_push_also_checks_run_and_jobs(monkeypatch, change):
    missing = change.get('missing_job')
    _selected_ci(monkeypatch, change={'event':'push', **change},
                 job_change={'conclusion':'skipped'} if missing else None)
    selected = publish_release._run

    def read(*args):
        if 'head_sha=current' in args:
            return json.dumps({'workflow_runs':[dict(id=123, head_sha='current', event='push',
                                                     status='completed', conclusion='success')]})
        return selected(*args)

    monkeypatch.setattr(publish_release, '_run', read)
    with pytest.raises(SystemExit, match='Windows CI'):
        publish_release.wait_for_ci('current', timeout=0)


def test_release_assets_bound_to_upgrade_and_inventory(tmp_path, monkeypatch):
    from armada import updater
    import hashlib
    folder = tmp_path / 'v1.0.0'
    folder.mkdir()
    installer = tmp_path / 'ARMADA-Setup-1.0.0.exe'
    package = folder / 'armada-1.0.0.zip'
    manifest = folder / 'armada-update.json'
    signature = folder / 'armada-update.json.sig'
    for asset in (installer, package, manifest, signature):
        asset.write_bytes(b'fixture')
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    monkeypatch.setattr(updater, 'verified_manifest', lambda raw, sig: dict(
        commit='current', version='1.0.0', zip=package.name, size=7, sha256=digest))
    args = (tmp_path, '1.0.0', 'current', {'candidate_sha256':digest})
    assert publish_release.release_assets(*args) == [installer, package, manifest, signature]
    with pytest.raises(SystemExit, match='verified upgrade'):
        publish_release.release_assets(*args[:3], {'candidate_sha256':'old'})
    package.write_bytes(b'changed')
    with pytest.raises(SystemExit, match='verified upgrade'):
        publish_release.release_assets(*args)
    (folder / 'local.log').write_bytes(b'private')
    with pytest.raises(SystemExit, match='inventory'):
        publish_release.release_assets(*args)
