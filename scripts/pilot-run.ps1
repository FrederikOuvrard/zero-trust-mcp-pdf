param(
    [string]$Config,
    [switch]$New,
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
    Write-Host 'Running the bounded foundation diagnostic before the PDF pilot ...'
    & $Python -X utf8 -I -B -m corpus_these doctor --config $Config
    $DoctorExitCode = $LASTEXITCODE
    if ($DoctorExitCode -ne 0) {
        throw "Doctor failed with exit code $DoctorExitCode; PDF extraction was not started."
    }
}

$Arguments = @('-m', 'corpus_these', 'pilot-run', '--config', $Config)
if ($New) { $Arguments += '--new' }
if ($Json) { $Arguments += '--json' }

& $Python -X utf8 -I -B @Arguments
exit $LASTEXITCODE
