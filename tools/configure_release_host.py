"""Install a reviewable publisher and independent worker snapshot on a trusted Windows host."""
import argparse
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def render(template, values):
    for key, value in values.items():
        text = str(value)
        if not text or any(ord(c) < 32 for c in text) or re.search('__([A-Z_]+)__', text):
            raise ValueError('Unsafe or missing host binding.')
        template = template.replace('__' + key + '__', text.replace("'", "''"))
    if re.search('__([A-Z_]+)__', template):
        raise ValueError('Incomplete host configuration.')
    return template


def copy_worker(target):
    # Copy only tracked code from the reviewed snapshot. No Git metadata, realms or local caches.
    tracked = subprocess.check_output(['git','ls-files','-z','armada'],cwd=ROOT)
    for name in tracked.decode('utf-8').split('\0'):
        if name:
            path = ROOT/name
            if path.is_symlink() or not path.resolve().is_relative_to(ROOT/'armada'):
                raise ValueError('Unexpected source path.')
            (target/name).parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(path,target/name)
    (target/'worker.py').write_text(
        'import sys\nfrom pathlib import Path\nsys.path.insert(0,str(Path(__file__).resolve().parent))\n'
        'from armada.release_jobs import main\nraise SystemExit(main())\n',encoding='utf-8')

def install_worker(target):
    """Prepare a separate polling service without provisioning a publisher or any grant."""
    if (target.is_relative_to(ROOT) or ROOT.is_relative_to(target)
            or any((p/'realm.json').exists() for p in (target, *target.parents))):
        raise ValueError('Choose a private worker location outside source and realms.')
    if subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT):
        raise ValueError('Review and commit outstanding changes first.')
    target.mkdir(parents=True, exist_ok=False)
    copy_worker(target)
    print(target/'worker.py')


def install(target, repo, python, credential, host, remote):
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]+',host)
            or not re.fullmatch(r'/[A-Za-z0-9/._-]*',remote) or '..' in remote):
        raise ValueError('Invalid host or remote directory.')
    for folder in (ROOT, repo):
        if folder.is_relative_to(target) or target.is_relative_to(folder):
            raise ValueError('Host must be outside the project.')
        if subprocess.check_output(['git','status','--porcelain'],cwd=folder):
            raise ValueError('Review and commit outstanding changes first.')
    if not (repo/'.git').is_dir() or ROOT == repo:
        raise ValueError('Provide a separate owner-private standalone clone.')
    if any((p/'realm.json').exists() for p in (target, *target.parents, repo, *repo.parents)):
        raise ValueError('Keep releases outside every realm.')
    if not credential.is_file() or not python.is_file():
        raise ValueError('Check the credential file and interpreter.')
    if any(p.is_relative_to(repo) for p in (credential, python)):
        raise ValueError('Private dependencies cannot be in the development checkout.')
    if not (repo.parent/'MATCAP-private/update-signing.key').is_file():
        raise ValueError('The private key must be provisioned outside the checkout.')
    helper = (ROOT/'tools/website_release.py').read_bytes()
    script = render((ROOT/'tools/maintenance_publisher.ps1').read_text(encoding='utf-8'), dict(
        PYTHON=python, REPOSITORY=repo, TLS_HOST=host, REMOTE_ROOT=remote,
        CREDENTIAL_FILE=credential, WEBSITE_HASH=hashlib.sha256(helper).hexdigest()))
    target.mkdir(parents=True, exist_ok=False)
    (target/'website_release.py').write_bytes(helper)
    copy_worker(target)
    (target/'publish.ps1').write_text(script, encoding='utf-8-sig')
    print('Private publisher prepared. Verify the host and grant through Settings.')
    print(target/'publish.ps1')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker-only', action='store_true',
                        help='Install only the trusted poller, without any publisher bindings.')
    parser.add_argument('--checkout',type=Path)
    parser.add_argument('--credential',type=Path)
    parser.add_argument('--host')
    parser.add_argument('--remote')
    args = parser.parse_args()
    version = subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    parent = Path.home()/'.armada'/'publishers'
    if parent.resolve() != parent:
        parser.error('Choose an owner-private machine data directory without links.')
    options = (args.checkout, args.credential, args.host, args.remote)
    if args.worker_only:
        if any(value is not None for value in options):
            parser.error('Do not supply publisher bindings with --worker-only.')
        install_worker(parent/('worker-'+version[:12]))
    else:
        if not all(options):
            parser.error('A publisher requires checkout, credential, host and remote.')
        install(parent/('armada-'+version[:12]), args.checkout.resolve(),
                Path(sys.executable).resolve(), args.credential.resolve(), args.host, args.remote)
