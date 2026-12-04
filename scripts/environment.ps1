Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $Utf8NoBom
$OutputEncoding = $Utf8NoBom

$CurrentIdentity = [Security.Principal.WindowsIdentity]::GetCurrent()
$CurrentPrincipal = New-Object Security.Principal.WindowsPrincipal($CurrentIdentity)
if ($CurrentPrincipal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Corpus These must run from a normal, non-administrator PowerShell session.'
}

function Assert-CorpusSafeDPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,

        [switch]$AllowUvPythonMinorJunction
    )

    $FullPath = [System.IO.Path]::GetFullPath($Path)
    $IsOnD = $FullPath.Equals('D:\', [System.StringComparison]::OrdinalIgnoreCase) -or
        $FullPath.StartsWith('D:\', [System.StringComparison]::OrdinalIgnoreCase)
    if (-not $IsOnD) {
        throw "Unsafe path outside D:\: $FullPath"
    }

    $Cursor = $FullPath
    while (-not [string]::IsNullOrWhiteSpace($Cursor)) {
        if (Test-Path -LiteralPath $Cursor) {
            $Item = Get-Item -LiteralPath $Cursor -Force -ErrorAction Stop
            if (($Item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                $ItemPath = [System.IO.Path]::GetFullPath($Item.FullName)
                $UvMinorAlias = 'D:\TheseIA\runtimes\python\cpython-3.12-windows-x86_64-none'
                $IsUvMinorAlias = $AllowUvPythonMinorJunction -and
                    $ItemPath.Equals(
                        $UvMinorAlias,
                        [System.StringComparison]::OrdinalIgnoreCase
                    ) -and
                    $Item.LinkType -eq 'Junction'
                if (-not $IsUvMinorAlias) {
                    throw "Reparse point forbidden in managed path: $($Item.FullName)"
                }

                $Targets = @($Item.Target)
                if ($Targets.Count -ne 1) {
                    throw "Unexpected uv Python junction target count: $($Targets.Count)"
                }
                $TargetFullPath = [System.IO.Path]::GetFullPath([string]$Targets[0])
                $UvTargetPattern = '^D:\\TheseIA\\runtimes\\python\\' +
                    'cpython-3\.12\.\d+-windows-x86_64-none$'
                if ($TargetFullPath -notmatch $UvTargetPattern) {
                    throw "Unexpected uv Python junction target: $TargetFullPath"
                }
                if (-not (Test-Path -LiteralPath $TargetFullPath -PathType Container)) {
                    throw "uv Python junction target not found: $TargetFullPath"
                }

                Assert-CorpusSafeDPath -Path $TargetFullPath
            }
            $ItemPath = [System.IO.Path]::GetFullPath($Item.FullName)
            $ItemIsOnD = $ItemPath.Equals('D:\', [System.StringComparison]::OrdinalIgnoreCase) -or
                $ItemPath.StartsWith('D:\', [System.StringComparison]::OrdinalIgnoreCase)
            if (-not $ItemIsOnD) {
                throw "Managed path resolves outside D:\: $ItemPath"
            }
        }

        $Parent = [System.IO.Directory]::GetParent($Cursor)
        if ($null -eq $Parent -or $Parent.FullName -eq $Cursor) { break }
        $Cursor = $Parent.FullName
    }
}

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$ExpectedProjectRoot = 'D:\TheseIA\app\corpus-these'
if (-not $ProjectRoot.Equals(
    $ExpectedProjectRoot,
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "Project must be installed exactly at ${ExpectedProjectRoot}: $ProjectRoot"
}

$env:UV_CACHE_DIR = 'D:\TheseIA\cache\uv'
$env:UV_PYTHON_CACHE_DIR = 'D:\TheseIA\cache\uv-python'
$env:UV_PYTHON_INSTALL_DIR = 'D:\TheseIA\runtimes\python'
$env:UV_PYTHON_BIN_DIR = 'D:\TheseIA\runtimes\python-bin'
$env:UV_PROJECT_ENVIRONMENT = 'D:\TheseIA\runtimes\venvs\corpus-these'
$env:UV_MANAGED_PYTHON = '1'
$env:UV_PYTHON_DOWNLOADS = 'never'
$env:PIP_CACHE_DIR = 'D:\TheseIA\cache\pip'
$env:PYTHONPYCACHEPREFIX = 'D:\TheseIA\cache\pycache'
$env:XDG_CACHE_HOME = 'D:\TheseIA\cache\xdg'
$env:TEMP = 'D:\TheseIA\temp'
$env:TMP = 'D:\TheseIA\temp'
$env:TMPDIR = 'D:\TheseIA\temp'
$env:OMP_THREAD_LIMIT = '1'

$RequiredDirectories = @(
    'D:\TheseIA\cache\uv',
    'D:\TheseIA\cache\uv-python',
    'D:\TheseIA\cache\pip',
    'D:\TheseIA\cache\pycache',
    'D:\TheseIA\cache\xdg',
    'D:\TheseIA\data\index',
    'D:\TheseIA\data\ocr-store',
    'D:\TheseIA\logs',
    'D:\TheseIA\state',
    'D:\TheseIA\temp'
)

$SafetyPaths = @(
    $ProjectRoot,
    'D:\TheseIA',
    'D:\TheseIA\runtimes\python-bin\uv.exe',
    'D:\TheseIA\runtimes\venvs\corpus-these\Scripts\python.exe',
    'D:\TheseIA\runtimes\python',
    'D:\TheseIA\runtimes\tesseract\tesseract.exe',
    'D:\TheseIA\models\tessdata-fast',
    'D:\TheseIA\models\tessdata-best',
    'D:\TheseIA\tools\Git\cmd\git.exe',
    'D:\TheseIA\tools\Git\bin\bash.exe',
    'D:\TheseIA\state\tessdata-sha256.csv'
) + $RequiredDirectories

foreach ($SafetyPath in $SafetyPaths) {
    Assert-CorpusSafeDPath -Path $SafetyPath
}

foreach ($Directory in $RequiredDirectories) {
    New-Item -ItemType Directory -Path $Directory -Force | Out-Null
}
