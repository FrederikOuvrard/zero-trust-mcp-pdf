param(
    [switch]$SkipChecks
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'environment.ps1')

$Uv = 'D:\TheseIA\runtimes\python-bin\uv.exe'
$Python = 'D:\TheseIA\runtimes\venvs\corpus-these\Scripts\python.exe'
$Config = Join-Path $ProjectRoot 'config\config.toml'

if (-not (Test-Path -LiteralPath $Uv -PathType Leaf)) {
    throw "uv not found: $Uv"
}

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Python not found: $Python"
}

$BasePythonProbe = "import json, sys; from pathlib import Path; " +
    "print(json.dumps({'base': sys._base_executable, " +
    "'resolved': str(Path(sys._base_executable).resolve(strict=True))}))"
$BasePythonJson = (& $Python -X utf8 -I -S -B -c $BasePythonProbe 2>&1 | Out-String).Trim()
$BasePythonExitCode = $LASTEXITCODE
if ($BasePythonExitCode -ne 0) {
    throw "Python base executable check failed with exit code $BasePythonExitCode"
}
try {
    $BasePythonInfo = $BasePythonJson | ConvertFrom-Json -ErrorAction Stop
} catch {
    throw "Invalid Python base executable response: $BasePythonJson"
}

$BasePythonFullPath = [System.IO.Path]::GetFullPath([string]$BasePythonInfo.base)
$BasePythonResolvedFullPath = [System.IO.Path]::GetFullPath([string]$BasePythonInfo.resolved)
if (-not $BasePythonFullPath.StartsWith(
    'D:\TheseIA\runtimes\python\',
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Unexpected Python base executable: $BasePythonFullPath"
}
if (-not $BasePythonResolvedFullPath.StartsWith(
    'D:\TheseIA\runtimes\python\',
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Python base executable resolves outside the managed runtime: $BasePythonResolvedFullPath"
}
Assert-CorpusSafeDPath -Path $BasePythonFullPath -AllowUvPythonMinorJunction
Assert-CorpusSafeDPath -Path $BasePythonResolvedFullPath
Write-Host "Verified uv managed Python target: $BasePythonResolvedFullPath"

$UvVersion = (& $Uv --version 2>&1 | Out-String).Trim()
$UvVersionExitCode = $LASTEXITCODE
if ($UvVersionExitCode -ne 0) {
    throw "uv version check failed with exit code $UvVersionExitCode"
}
if ($UvVersion -notmatch '^uv 0\.12\.3(?:\s|$)') {
    throw "Unexpected uv version: $UvVersion (expected uv 0.12.3)"
}

Write-Host 'Synchronizing the dedicated environment on D:\ ...'
& $Uv --no-config sync --locked --all-groups --project $ProjectRoot --python $Python
if ($LASTEXITCODE -ne 0) { throw "uv sync failed with exit code $LASTEXITCODE" }

$VersionProbe = "import importlib.metadata as md, json, sys, tomllib; " +
    "from pathlib import Path; import corpus_these; " +
    "expected=tomllib.loads((Path(sys.argv[1])/'pyproject.toml')." +
    "read_text(encoding='utf-8'))['project']['version']; " +
    "print(json.dumps({'expected': expected, 'metadata': md.version('corpus-these'), " +
    "'module': corpus_these.__version__}))"
$VersionJson = (& $Python -X utf8 -I -B -c $VersionProbe $ProjectRoot 2>&1 | Out-String).Trim()
$VersionExitCode = $LASTEXITCODE
if ($VersionExitCode -ne 0) {
    throw "Package version check failed with exit code $VersionExitCode"
}
try {
    $VersionInfo = $VersionJson | ConvertFrom-Json -ErrorAction Stop
} catch {
    throw "Invalid package version response: $VersionJson"
}
if (
    $VersionInfo.expected -ne $VersionInfo.metadata -or
    $VersionInfo.expected -ne $VersionInfo.module
) {
    throw (
        "Installed package version mismatch: expected=$($VersionInfo.expected), " +
        "metadata=$($VersionInfo.metadata), module=$($VersionInfo.module)"
    )
}
Write-Host "Verified Corpus These package version: $($VersionInfo.expected)"

if (-not $SkipChecks) {
    Write-Host 'Running Ruff ...'
    & $Python -X utf8 -I -B -m ruff check $ProjectRoot
    if ($LASTEXITCODE -ne 0) { throw "Ruff failed with exit code $LASTEXITCODE" }

    Write-Host 'Running tests ...'
    & $Python -X utf8 -I -B -m pytest (Join-Path $ProjectRoot 'tests')
    if ($LASTEXITCODE -ne 0) { throw "pytest failed with exit code $LASTEXITCODE" }

    Write-Host 'Running foundation diagnostic ...'
    & $Python -X utf8 -I -B -m corpus_these doctor --config $Config
    if ($LASTEXITCODE -ne 0) { throw "doctor failed with exit code $LASTEXITCODE" }
}

Write-Host 'Phase 4 bootstrap completed successfully. PDF extraction remains opt-in.'
Write-Host (
    'If derived data was not already sanitized under v0.3.4 or later, run ' +
    'scripts\sanitize-redaction.ps1 -Confirm before inventory, pilot, or search.'
)
