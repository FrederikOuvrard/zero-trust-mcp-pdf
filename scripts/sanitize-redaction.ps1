param(
    [string]$Config,
    [switch]$Confirm,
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

if (-not $Confirm) {
    throw (
        'Confirmation required. This command permanently removes only the reconstructible ' +
        'Corpus These inventory, search index, and OCR pilot artefacts. ' +
        'Rerun with -Confirm after closing every other Corpus These command.'
    )
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Python not found: $Python. Run scripts\bootstrap.ps1 first."
}
if (-not (Test-Path -LiteralPath $Config -PathType Leaf)) {
    throw "Configuration not found: $Config"
}

$Arguments = @(
    '-m', 'corpus_these', 'sanitize-redaction', '--config', $Config, '--confirm'
)
if ($Json) { $Arguments += '--json' }

& $Python -X utf8 -I -B @Arguments
exit $LASTEXITCODE
