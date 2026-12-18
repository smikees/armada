"""Deploy an exact Armada website tree through a site-scoped explicit FTPS account."""
import argparse
import datetime
import ftplib
import io
import json
from pathlib import Path
import re
import ssl
import subprocess
import sys
import urllib.request

PUBLIC = 'https://armada.stamih.com/'
RELEASE = 'https://github.com/smikees/armada/releases/'
FILES = ('style.css', 'assets/armada-logo.svg', 'assets/armada-symbol.svg', 'assets/armada-icon.svg',
         'assets/fonts/barlow-400.woff2', 'assets/fonts/barlow-500.woff2',
         'assets/fonts/barlow-condensed-600.woff2', 'assets/fonts/OFL-barlow.txt',
         'assets/fonts/OFL-barlow-condensed.txt', 'index.html')


def snapshot(repository, commit, version):
    if not re.fullmatch('[a-f0-9]{40}', commit) or not re.fullmatch(r'[0-9]+(\.[0-9]+){2}', version):
        raise ValueError('Invalid release identity.')
    def read(*args):
        return subprocess.check_output(['git', *args], cwd=repository, timeout=30)
    if read('rev-parse','HEAD').decode().strip() != commit or read('status','--porcelain'):
        raise ValueError('Release checkout changed.')
    files = {name:read('show', commit + ':website/' + name) for name in FILES}
    html = files['index.html'].decode('utf-8')
    for item in (f'Version {version}', RELEASE + f'tag/v{version}',
                 RELEASE + f'download/v{version}/ARMADA-Setup-{version}.exe'):
        if item not in html:
            raise ValueError('Website version mismatch.')
    return files


def public(name):
    with urllib.request.urlopen(PUBLIC + name, timeout=30) as reply:
        if reply.geturl() != PUBLIC + name or reply.status != 200:
            raise ValueError('Unexpected public destination.')
        return reply.read(4*1024*1024)


def download(ftp, name):
    buf = io.BytesIO()
    def write(block):
        if buf.tell() + len(block) > 4*1024*1024:
            raise ValueError('Unexpected remote size.')
        buf.write(block)
    ftp.retrbinary('RETR ' + name, write)
    return buf.getvalue()


def replace(ftp, name, data):
    temporary = name + '.armada-upload'
    ftp.storbinary('STOR ' + temporary, io.BytesIO(data))
    if download(ftp, temporary) != data:
        raise ValueError('FTPS staging mismatch.')
    ftp.rename(temporary, name)
    if download(ftp, name) != data:
        raise ValueError('FTPS replacement mismatch.')


def deploy(ftp, files, backup, publish=False):
    """Update an existing installation only. Preserve every prior file before the first write."""
    old = {name:download(ftp, name) for name in FILES}
    if (RELEASE.encode() not in old['index.html'] or
            old['style.css'] != public('style.css') or
            old['assets/armada-logo.svg'] != public('assets/armada-logo.svg')):
        raise ValueError('FTPS root does not match the live Armada website.')
    if not publish:
        return
    backup.mkdir(parents=True, exist_ok=False)
    for name, data in old.items():
        dest = backup / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        if dest.read_bytes() != data:
            raise ValueError('Backup verification failed.')
    changed = []
    try:
        for name in FILES:
            if old[name] == files[name]:
                continue
            if download(ftp, name) != old[name]:
                raise ValueError('Remote site changed during deployment.')
            changed.append(name)
            replace(ftp, name, files[name])
        for name in FILES:
            live = public(name)
            if name == 'index.html':
                # The host injects analytics, so compare release URLs and version text.
                markers = re.findall(rb'https://github\.com/smikees/armada/releases/[^"\s<>]+|Version [0-9.]+',
                                     files[name])
                if not markers or not all(item in live for item in markers):
                    raise ValueError('Public release links mismatch.')
            elif live != files[name]:
                raise ValueError('Public asset mismatch.')
    except Exception:
        failed = []
        for name in reversed(changed):
            try:
                current = download(ftp, name)
                if current == files[name]:
                    replace(ftp, name, old[name])
                elif current != old[name]:
                    failed.append(name)
            except Exception:
                failed.append(name)
        if failed:
            raise RuntimeError('Manual recovery required for ' + ', '.join(failed)) from None
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('repository','commit','version','host','root','backups'):
        parser.add_argument('--'+key, required=True)
    parser.add_argument('--publish',action='store_true')
    args = parser.parse_args()
    files = snapshot(args.repository, args.commit, args.version)
    creds = json.load(sys.stdin)
    backup = Path(args.backups)/datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    with ftplib.FTP_TLS(context=ssl.create_default_context(), timeout=45) as ftp:
        ftp.connect(args.host,21)
        ftp.login(creds['username'],creds['password'])
        ftp.prot_p()
        ftp.cwd(args.root)
        deploy(ftp, files, backup, args.publish)


if __name__ == '__main__':
    main()
