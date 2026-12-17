# Copy to the private publishers folder. Review and set only the private copy's
# machine bindings. GitHub and FTPS credentials stay in their existing stores.
param(
    [Parameter(Mandatory)][string]$Repository,
    [Parameter(Mandatory)][ValidatePattern('^\d+\.\d+\.\d+$')][string]$Version,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{40}$')][string]$Commit
)
$ErrorActionPreference = 'Stop'
$Python = ''
$WebsiteScript = ''
$RemoteRoot = ''
if (!$Python -or !$WebsiteScript -or !$RemoteRoot) { throw 'Configure private release bindings first.' }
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
    $remote = git remote get-url --push origin
    if ($LASTEXITCODE -or $remote -notmatch '^https://github\.com/smikees/armada(\.git)?$') { throw 'Unexpected destination.' }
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
Invoke-ReleaseCheck @('tools/release_gate.py')
Invoke-ReleaseCheck @('tools/stabilization_gate.py','--output',"build/stabilization-$Version.json")
Invoke-ReleaseCheck @('tools/owner_workflow_probe.py','--output',"build/owner-$Version.json")
Assert-ReleaseSource
git push origin "$($Commit):refs/heads/main"
if ($LASTEXITCODE) { throw 'Push failed.' }
Invoke-ReleaseCheck @('tools/publish_release.py','--maintenance-unsigned')
Assert-ReleaseSource
$release = "https://github.com/smikees/armada/releases/download/v$Version"
$installer = "ARMADA-Setup-$Version.exe"
$evidence = Get-Content -Raw -LiteralPath "build/release-evidence-$Version.json" | ConvertFrom-Json
if ($evidence.commit -ne $Commit -or !$evidence.upgrade.ok -or !$evidence.ci.run_id -or !$evidence.owner_workflow.checks) { throw 'Missing release evidence.' }
foreach ($item in @("dist/$installer") + @(Get-ChildItem "dist/v$Version" -File | Select-Object -ExpandProperty FullName)) {
    $name = Split-Path -Leaf $item
    $dest = "build/verified-$name"
    Invoke-WebRequest -UseBasicParsing -Uri "$release/$name" -OutFile $dest
    if ((Get-FileHash -LiteralPath $dest).Hash -ne (Get-FileHash -LiteralPath $item).Hash) { throw 'Public asset mismatch.' }
}
& $WebsiteScript -Publish -RemoteRoot $RemoteRoot
if ($LASTEXITCODE) { throw 'Website deployment failed.' }
$page = (Invoke-WebRequest -UseBasicParsing -Uri 'https://armada.stamih.com/').Content
if (!$page.Contains("$release/$installer") -or !$page.Contains("releases/tag/v$Version") -or !$page.Contains("Version $Version")) {
    throw 'Website verification failed.'
}
