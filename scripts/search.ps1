param(
    [Parameter(Mandatory = $true)]
    [ValidateLength(1, 500)]
    [string]$Query,

    [ValidateRange(1, 50)]
    [int]$Limit = 10,

    [string]$Config,
    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'environment.ps1')

$Python = 'D:\TheseIA\runtimes\venvs\corpus-these\Scripts\python.exe'
if ([string]::IsNullOrWhiteSpace($Config)) {
    $Config = Join-Path $ProjectRoot 'config\config.toml'
}
$Config = [System.IO.Path]::GetFullPath($Config)
Assert-CorpusSafeDPath -Path $Config

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Python not found: $Python. Run scripts\bootstrap.ps1 first."
}
if (-not (Test-Path -LiteralPath $Config -PathType Leaf)) {
    throw "Configuration not found: $Config"
}

$Arguments = @(
    '-m', 'corpus_these', 'search', '--config', $Config,
    '--query', $Query, '--limit', [string]$Limit
)
if ($Json) { $Arguments += '--json' }

& $Python -X utf8 -I -B @Arguments
exit $LASTEXITCODE
