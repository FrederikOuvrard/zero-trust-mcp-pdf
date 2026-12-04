param(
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

if ($Json) {
    $DoctorOutput = (& $Python -X utf8 -I -B -m corpus_these doctor --config $Config --json |
        Out-String).Trim()
    $DoctorExitCode = $LASTEXITCODE
    if ($DoctorExitCode -ne 0) {
        Write-Output $DoctorOutput
        exit $DoctorExitCode
    }
} else {
    Write-Host 'Validating the local foundation before planning the PDF pilot ...'
    & $Python -X utf8 -I -B -m corpus_these doctor --config $Config
    $DoctorExitCode = $LASTEXITCODE
    if ($DoctorExitCode -ne 0) {
        throw "Doctor failed with exit code $DoctorExitCode; no pilot was planned."
    }
}

$Arguments = @('-m', 'corpus_these', 'pilot-plan', '--config', $Config)
if ($Json) { $Arguments += '--json' }

& $Python -X utf8 -I -B @Arguments
exit $LASTEXITCODE
