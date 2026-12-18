from pathlib import Path
import subprocess

import pytest

from tools import website_release as site
from tools.configure_release_host import render


class Remote:
    def __init__(self):
        self.data = {n:b'old' for n in site.FILES}
        self.data['index.html'] = site.RELEASE.encode() + b'tag/v1.0.0"'
        self.writes = []

    def retrbinary(self, command, write):
        write(self.data[command.split()[1]])

    def storbinary(self, command, stream):
        self.data[command.split()[1]] = stream.read()

    def rename(self, old, new):
        self.writes.append(new)
        self.data[new] = self.data.pop(old)


def test_commit_site():
    root = Path(__file__).resolve().parents[1]
    if not (root/'.git').exists() or subprocess.check_output(['git','status','--porcelain'],cwd=root):
        pytest.skip('clean Git checkout only')
    from armada import __version__
    commit = subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip()
    assert set(site.snapshot(root,commit,__version__)) == set(site.FILES)
    with pytest.raises(ValueError):
        site.snapshot(root,commit,'0.0.0')


@pytest.mark.parametrize('mode',['preflight','mismatch','publish','rollback'])
def test_site_backup_and_recovery(tmp_path,monkeypatch,mode):
    ftp = Remote()
    original = ftp.data.copy()
    files = {n:b'new' for n in site.FILES}
    files['index.html'] = site.RELEASE.encode() + b'tag/v2.0.0" Version 2.0.0'
    backup = tmp_path/'website'
    def read(name):
        if mode == 'mismatch' or (mode == 'rollback' and name == 'index.html'):
            return b'wrong'
        return ftp.data[name]
    monkeypatch.setattr(site,'public',read)
    if mode in ('rollback','mismatch'):
        with pytest.raises(ValueError):
            site.deploy(ftp,files,backup,True)
        assert ftp.data == original
    else:
        site.deploy(ftp,files,backup,mode=='publish')
    if mode in ('mismatch','preflight'):
        assert not backup.exists() and not ftp.writes
    else:
        assert all((backup/n).read_bytes() == original[n] for n in original)
        if mode == 'publish':
            assert ftp.writes[-1] == 'index.html'
            assert ftp.data == files


def test_bind():
    template = (Path(__file__).resolve().parents[1]/'tools/maintenance_publisher.ps1').read_text()
    with pytest.raises(ValueError):
        render(template,{})
    assert render("'__ROOT__'",{'ROOT':"it's"}) == "'it''s'"
    with pytest.raises(ValueError):
        render(template,{'ROOT':'x\ny'})


def test_private_host_install(tmp_path, monkeypatch):
    from tools import configure_release_host as setup
    src, dest = tmp_path/'trusted', tmp_path/'publisher'
    repo = tmp_path/'dev'/'app'
    (repo/'.git').mkdir(parents=True)
    key = repo.parent/'MATCAP-private'/'update-signing.key'
    key.parent.mkdir()
    key.write_text('fixture')
    cred = tmp_path/'credential.xml'
    cred.write_text('secret-value-not-for-copy')
    (src/'armada').mkdir(parents=True)
    (src/'tools').mkdir()
    (src/'armada'/'release_jobs.py').write_text('# test')
    for name in ('maintenance_publisher.ps1','website_release.py'):
        (src/'tools'/name).write_bytes((setup.ROOT/'tools'/name).read_bytes())
    monkeypatch.setattr(setup,'ROOT',src)
    monkeypatch.setattr(setup.subprocess,'check_output',
        lambda cmd,**kw:b'armada/release_jobs.py\0' if 'ls-files' in cmd else b'')
    def install():
        setup.install(dest,repo,Path(__file__),cred,'example.invalid','/public')
    install()
    publisher = (dest/'publish.ps1').read_text(encoding='utf-8-sig')
    assert str(repo) in publisher and 'secret-value-not-for-copy' not in publisher
    assert '__WEBSITE_HASH__' not in publisher and (dest/'worker.py').exists()
    with pytest.raises(FileExistsError):
        install()

def test_worker_only_has_no_publisher_or_host_bindings(tmp_path, monkeypatch):
    from tools import configure_release_host as setup
    src = tmp_path / 'trusted'
    (src / 'armada').mkdir(parents=True)
    (src / 'armada/release_jobs.py').write_text('def main(): return 0')
    (src / 'armada/private.txt').write_text('untracked')
    monkeypatch.setattr(setup, 'ROOT', src)
    target = tmp_path / 'private'
    monkeypatch.setattr(setup.subprocess, 'check_output', lambda *args, **kw: b'dirty')
    with pytest.raises(ValueError, match='commit'):
        setup.install_worker(target)
    assert not target.exists()
    monkeypatch.setattr(setup.subprocess, 'check_output',
                        lambda cmd, **kw: b'armada/release_jobs.py' if 'ls-files' in cmd else b'')
    with pytest.raises(ValueError, match='outside'):
        setup.install_worker(src / 'bad')
    setup.install_worker(target)
    assert {p.relative_to(target).as_posix() for p in target.rglob('*') if p.is_file()} == {
        'worker.py', 'armada/release_jobs.py'}
    with pytest.raises(FileExistsError):
        setup.install_worker(target)
