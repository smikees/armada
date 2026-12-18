# Generate a private, machine-bound copy with tools/configure_release_host.py.
# This template cannot publish. The private copy pins the checkout and website helper.
param(
    [Parameter(Mandatory)][string]$Repository,
    [Parameter(Mandatory)][ValidatePattern('^\d+\.\d+\.\d+$')][string]$Version,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{40}$')][string]$Commit,
    [switch]$Preflight
)
$ErrorActionPreference = 'Stop'
$Python = '__PYTHON__'
$BoundRepo = '__REPOSITORY__'
$RemoteRoot = '__REMOTE_ROOT__'
$TlsHost = '__TLS_HOST__'
$WebsiteHash = '__WEBSITE_HASH__'
$CredentialFile = '__CREDENTIAL_FILE__'
$WebsiteScript = Join-Path $PSScriptRoot 'website_release.py'
if ($WebsiteHash -notmatch '^[a-f0-9]{64}$' -or $Repository -ne $BoundRepo -or !$RemoteRoot) {
    throw 'Install the private release bindings for this checkout first.'
}
function Invoke-VerifiedWebsite([switch]$Publish) {
    if ((Get-FileHash -LiteralPath $WebsiteScript -Algorithm SHA256).Hash -ne $WebsiteHash) {
        throw 'Website helper changed.'
    }
    $cred = Import-Clixml -LiteralPath $CredentialFile
    $options = @('-I', $WebsiteScript, '--repository', $Repository, '--commit', $Commit,
                 '--version', $Version, '--host', $TlsHost, '--root', $RemoteRoot,
                 '--backups', (Join-Path $PSScriptRoot 'website-backups'))
    if ($Publish) { $options += '--publish' }
    $OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    @{username=$cred.UserName; password=$cred.GetNetworkCredential().Password} |
        ConvertTo-Json -Compress | & $Python @options
    if ($LASTEXITCODE) { throw 'Verified website operation failed.' }
}
if (!(Test-Path -LiteralPath $Python -PathType Leaf) -or !(Test-Path -LiteralPath $WebsiteScript -PathType Leaf)) {
    throw 'Missing release environment.'
}
Set-Location -LiteralPath $Repository
function Assert-ReleaseSource {
    $sha = git rev-parse HEAD
    if ($LASTEXITCODE -or $sha -ne $Commit) { throw 'Source changed.' }
    $status = git status --porcelain
    if ($LASTEXITCODE -or $status) { throw 'Dirty checkout.' }
    $branch = git branch --show-current
    if ($LASTEXITCODE -or $branch -ne 'main') { throw 'Expected main.' }
    foreach ($direction in @('fetch','push')) {
        $urlArgs = @('remote','get-url','--all')
        if ($direction -eq 'push') { $urlArgs += '--push' }
        $remote = @(git @urlArgs origin)
        if ($LASTEXITCODE -or $remote.Count -ne 1 -or $remote[0] -notmatch '^https://github\.com/smikees/armada(\.git)?$') { throw 'Unexpected destination.' }
    }
    $expected = '__version__ = "' + $Version + '"'
    if (!(Get-Content -LiteralPath armada/__init__.py).Contains($expected)) { throw 'Version mismatch.' }
}
function Invoke-ReleaseCheck([string[]]$Arguments) {
    & $Python @Arguments
    if ($LASTEXITCODE) { throw "Release check failed in $($Arguments[0])." }
}
Assert-ReleaseSource
$env:ARMADA_NATIVE_CAPTURE = '1'
$env:GIT_TERMINAL_PROMPT = '0'
$env:GH_PROMPT_DISABLED = '1'
$env:GIT_CONFIG_COUNT = '1'
$env:GIT_CONFIG_KEY_0 = 'credential.https://github.com.helper'
$env:GIT_CONFIG_VALUE_0 = '!"C:/Program Files/GitHub CLI/gh.exe" auth git-credential'
if (!(Test-Path -LiteralPath (Join-Path (Split-Path -Parent $Repository) 'MATCAP-private\update-signing.key') -PathType Leaf)) {
    throw 'Missing private update signing key.'
}
$canPush = & 'C:\Program Files\GitHub CLI\gh.exe' api repos/smikees/armada --jq '.permissions.push'
if ($LASTEXITCODE -or ($canPush -join '').Trim() -ne 'true') { throw 'GitHub authorization unavailable.' }
function Assert-ReleaseOrder {
    if ($Version -ne '0.99.168') { return }
    $previous = & 'C:\Program Files\GitHub CLI\gh.exe' api repos/smikees/armada/releases/latest --jq '.tag_name'
    if ($LASTEXITCODE -or $previous -ne 'v0.99.167') { throw 'Verify the previous GitHub release first.' }
    $page = (Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 30 -Uri 'https://armada.stamih.com/').Content
    if (!$page.Contains('Version 0.99.167') -or !$page.Contains('https://github.com/smikees/armada/releases/tag/v0.99.167') -or
        !$page.Contains('https://github.com/smikees/armada/releases/download/v0.99.167/ARMADA-Setup-0.99.167.exe')) {
        throw 'Verify the previous website release first.'
    }
}
Invoke-VerifiedWebsite
Assert-ReleaseOrder
if ($Preflight) { return }
Invoke-ReleaseCheck @('tools/development_probe.py','--online','--output',"build/guest-$Version.json")
Invoke-ReleaseCheck @('tools/release_gate.py')
Invoke-ReleaseCheck @('tools/stabilization_gate.py','--output',"build/stabilization-$Version.json")
Invoke-ReleaseCheck @('tools/owner_workflow_probe.py','--output',"build/owner-$Version.json")
Assert-ReleaseSource
Assert-ReleaseOrder
git push origin "$($Commit):refs/heads/main"
if ($LASTEXITCODE) { throw 'Push failed.' }
Invoke-ReleaseCheck @('tools/publish_release.py','--maintenance-unsigned')
Assert-ReleaseSource
$release = "https://github.com/smikees/armada/releases/download/v$Version"
$installer = "ARMADA-Setup-$Version.exe"
$evidence = Get-Content -Raw -LiteralPath "build/release-evidence-$Version.json" | ConvertFrom-Json
if ($evidence.commit -ne $Commit -or !$evidence.upgrade.ok -or !$evidence.ci.run_id -or !$evidence.owner_workflow.checks) { throw 'Missing release evidence.' }
foreach ($item in @("dist/$installer","dist/v$Version/armada-$Version.zip","dist/v$Version/armada-update.json","dist/v$Version/armada-update.json.sig")) {
    $name = Split-Path -Leaf $item
    $dest = "build/verified-$name"
    Invoke-WebRequest -UseBasicParsing -Uri "$release/$name" -OutFile $dest
    if ((Get-FileHash -LiteralPath $dest).Hash -ne (Get-FileHash -LiteralPath $item).Hash) { throw 'Public asset mismatch.' }
}
Assert-ReleaseSource
Invoke-VerifiedWebsite -Publish
$page = (Invoke-WebRequest -UseBasicParsing -Uri 'https://armada.stamih.com/').Content
if (!$page.Contains("$release/$installer") -or !$page.Contains("releases/tag/v$Version") -or !$page.Contains("Version $Version")) {
    throw 'Website verification failed.'
}
