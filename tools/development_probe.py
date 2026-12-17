"""Exercise the actual Sandbox CLI against synthetic Git files. Never contacts an authenticated service."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def run(output, online=False):
    from armada import util
    from armada.development_sandbox import Sandbox, git, head
    from armada.development_tools import review
    report = {'ok': False, 'checks': []}
    with tempfile.TemporaryDirectory(prefix='armada-guest-test-', ignore_cleanup_errors=True) as scratch:
        folder = Path(scratch)
        data = folder / 'machine'
        data.mkdir()
        os.environ['ARMADA_DATA_DIR'] = str(data)
        repo = folder / 'test'
        repo.mkdir()
        git(repo,'init','-b','main')
        git(repo,'config','user.name','Verification')
        git(repo,'config','user.email','fixture@example.invalid')
        (repo/'value.py').write_bytes(b'value = 1\n')
        git(repo,'add','value.py')
        git(repo,'commit','-m','Initial')
        base = head(repo)
        try:
            for network in ([False,True] if online else [False]):
                guest = Sandbox(repo, base, network)
                try:
                    result = guest.run(r"""
if ((git status --porcelain) -or $LASTEXITCODE) {throw 'Expected clean Git checkout'}
if (!(Test-Path C:\Python314\python.exe)) {throw 'Install a standard Python 3.14 development runtime'}
Set-Content -LiteralPath value.py -Encoding Ascii -Value 'value = 2'
python -B -c "from value import value; assert value == 2"
if ($LASTEXITCODE) {throw 'Guest test failed'}
git add -- value.py
if ($LASTEXITCODE) {throw 'Guest staging failed'}
git commit -qm Tested
if ($LASTEXITCODE) {throw 'Guest commit failed'}
Write-Output 'verified'
""")
                    if result['exit_code'] or 'verified' not in result['output']:
                        raise RuntimeError('Guest Python/Git failed.')
                    report['checks'].append('Guest test and Git commit')
                    if online:
                        request = guest.run(r"""
try {
    $reply = Invoke-WebRequest -UseBasicParsing -TimeoutSec 15 -Uri https://api.github.com/zen
    if ($reply.StatusCode -eq 200) { Write-Output 'reachable' } else { throw 'Unexpected status' }
} catch { Write-Output 'offline' }
""")
                        expected = 'reachable' if network else 'offline'
                        if request['exit_code'] or expected not in request['output']:
                            raise RuntimeError('Unexpected guest network result.')
                        report['checks'].append('GitHub ' + expected)
                    patch = guest.patch()
                    if head(repo) != base or review(repo, patch) != ['value.py']:
                        raise RuntimeError('Unexpected host change or patch.')
                    report['checks'].append('Unchanged host and validated guest patch')
                finally:
                    guest.close()
            report['ok'] = True
        except (ValueError, RuntimeError, OSError) as exc:
            report['error'] = str(exc)
        finally:
            util.write_text_atomic(output, json.dumps(report,indent=2))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--online', action='store_true', help='Check GitHub denial then public access.')
    args = parser.parse_args()
    raise SystemExit(run(args.output.resolve(), args.online))
