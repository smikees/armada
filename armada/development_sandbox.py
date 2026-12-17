"""Disposable Windows Sandbox. Only the exchange directory is writable from the guest."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import threading
import uuid
from xml.etree import ElementTree as ET

from . import inspection, util


def configuration(mounts, network):
    root = ET.Element('Configuration')
    for key in ('ClipboardRedirection', 'AudioInput', 'VideoInput', 'PrinterRedirection', 'vGPU'):
        ET.SubElement(root, key).text = 'Disable'
    ET.SubElement(root, 'Networking').text = 'Enable' if network else 'Disable'
    folders = ET.SubElement(root, 'MappedFolders')
    for path, target, writable in mounts:
        folder = ET.SubElement(folders, 'MappedFolder')
        ET.SubElement(folder, 'HostFolder').text = str(path)
        ET.SubElement(folder, 'SandboxFolder').text = target
        ET.SubElement(folder, 'ReadOnly').text = 'false' if writable else 'true'
    return ET.tostring(root, encoding='unicode')


def git(repo, *args, data=None):
    """No shell interpolation, prompts or local hooks for the broker's fixed Git verbs."""
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith('GIT_')}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
    exe = Path(os.environ['ProgramFiles']) / 'Git/cmd/git.exe' if os.name == 'nt' else 'git'
    result = subprocess.run([str(exe), '-c', 'core.hooksPath=NUL', '-c', 'core.fsmonitor=false',
                             '-c', 'core.whitespace=cr-at-eol', '-c', 'protocol.allow=never', *args], cwd=repo, input=data, env=env,
                            capture_output=True, timeout=90, creationflags=0x08000000 if os.name == 'nt' else 0)
    if result.returncode:
        raise ValueError(f'Git {args[0]} failed. Check the owner checkout and local Git configuration.')
    return result.stdout


def head(repo):
    if git(repo, 'status', '--porcelain') or git(repo, 'branch', '--show-current').strip() != b'main':
        raise ValueError('Development requires a clean main branch. Existing work was left intact.')
    return git(repo, 'rev-parse', 'HEAD').decode('ascii').strip()


def output(folder, name, maximum):
    path = inspection.checked_path(folder / name, [folder], must_exist=True)
    if not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError('Invalid guest output.')
    with path.open('rb') as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError('Guest output too large. Narrow the request.')
    return data


class Sandbox:
    def __init__(self, repo, base, network):
        self.identity = str(uuid.uuid4())
        self.cli = Path.home() / 'AppData/Local/Microsoft/WindowsApps/wsb.exe'
        self.temp = tempfile.TemporaryDirectory(dir=util.data_dir(), prefix='development-', ignore_cleanup_errors=True)
        self.source = Path(self.temp.name) / 'source'
        self.exchange = Path(self.temp.name) / 'exchange'
        self.source.mkdir()
        self.exchange.mkdir()
        self.running = False
        self.lock = threading.Lock()
        try:
            # One clean snapshot. Never expose the checkout's .git, ignored files or owner home.
            git(repo, 'archive', '--format=zip', '--output=' + str(self.source / 'project.zip'), base)
            mounts = [(self.source, r'C:\Input', False), (self.exchange, r'C:\Output', True),
                      (Path(os.environ['ProgramFiles']) / 'Git', r'C:\Git', False)]
            python = Path.home() / 'AppData/Local/Programs/Python/Python314'
            if (python / 'python.exe').is_file():
                mounts.append((python, r'C:\Python314', False))
            node = Path(os.environ['ProgramFiles']) / 'nodejs'
            if (node / 'node.exe').is_file():
                mounts.append((node, r'C:\Node', False))
            self._wsb('start', '--config', configuration(mounts, network))
            self.running = True
            response = self.run(r"""
Expand-Archive C:\Input\project.zip C:\Project
Set-Location C:\Project
git init -b main
git config core.autocrlf input
git config user.name ARMADA
git config user.email sandbox@example.invalid
git add -f -- .
git commit -qm Snapshot --allow-empty
git tag armada-base
""", setup=True)
            if response['exit_code']:
                raise ValueError('Sandbox checkout failed.')
        except BaseException:
            self.close()
            raise

    def _wsb(self, verb, *args):
        result = subprocess.run([str(self.cli), verb, '--id', self.identity, *args],
            creationflags=0x08000000, capture_output=True, timeout=120)
        if result.returncode:
            raise OSError('Windows Sandbox could not ' + verb + '. Check wsb.exe and Windows Sandbox availability.')

    def run(self, command, *, setup=False):
        if not self.running:
            raise ValueError('Sandbox is closed.')
        token = uuid.uuid4().hex
        script = self.source / (token + '.ps1')
        prefix = r"""
$ErrorActionPreference = 'Stop'
$env:PATH = 'C:\Git\cmd;C:\Python314;C:\Python314\Scripts;C:\Node;' + $env:PATH
$env:GIT_TERMINAL_PROMPT = '0'
$env:TEMP = $env:TMP = 'C:\Temp'
[IO.Directory]::CreateDirectory('C:\Temp') | Out-Null
"""
        script.write_text(prefix + ('' if setup else 'Set-Location C:\\Project\n') + command,
                          encoding='utf-8-sig')
        wrapper = self.source / (token + '.cmd')
        wrapper.write_text('@echo off\npowershell.exe -NoProfile -NonInteractive -File C:\\Input\\'
                           + script.name + ' > C:\\Output\\' + token + '.txt 2>&1\n'
                           + 'echo %ERRORLEVEL% > C:\\Output\\' + token + '.code\nexit /b 0\n',
                           encoding='ascii')
        self._wsb('exec', '--run-as', 'System', '--command', 'cmd.exe /d /c C:\\Input\\' + wrapper.name)
        return {'exit_code':int(output(self.exchange, token+'.code', 32)),
                'output':output(self.exchange, token+'.txt', 128*1024).decode('utf-8', 'replace')}

    def patch(self):
        token = uuid.uuid4().hex + '.patch'
        result = self.run('git add -A -- .\nif ($LASTEXITCODE) {exit 1}\n'
                          'git diff --cached --no-ext-diff --no-textconv --binary --no-renames '
                          'armada-base --output=C:\\Output\\' + token + '\nexit $LASTEXITCODE')
        if result['exit_code']:
            raise ValueError('Could not export the sandbox changes.')
        return output(self.exchange, token, 8*1024*1024)

    def close(self):
        with self.lock:
            if self.running:
                self._wsb('stop')
                self.running = False
            self.temp.cleanup()
