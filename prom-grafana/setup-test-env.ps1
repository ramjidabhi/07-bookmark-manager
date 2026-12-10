# Platform-aware Python test setup for Universal Monitoring Platform v4.0.2.
# Supports MSYS2 UCRT64 and standard Windows CPython. Never modifies a managed
# base Python with pip. Existing incomplete .venv folders are preserved.
$ErrorActionPreference = "Stop"

$basePython = $null
$msysCandidates = @(
    "C:\msys64\ucrt64\bin\python.exe",
    "C:\msys64\mingw64\bin\python.exe"
)
foreach ($candidate in $msysCandidates) {
    if (Test-Path -LiteralPath $candidate) { $basePython = $candidate; break }
}
if (!$basePython) {
    $command = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command -and $command.Source -and $command.Source -notmatch "\\WindowsApps\\") {
        $basePython = $command.Source
    }
}
if (!$basePython) { throw "Python executable not found. Install Python or edit basePython in this script." }

$venvRoot = Join-Path $PSScriptRoot ".venv"
function Find-VenvPython([string]$root) {
    $candidates = @(
        (Join-Path $root "Scripts\python.exe"),
        (Join-Path $root "bin\python.exe"),
        (Join-Path $root "bin\python")
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    return $null
}

$venvPython = Find-VenvPython $venvRoot
$needsRecreate = $false
if ($venvPython) {
    & $venvPython -c "import yaml" 2>$null
    if ($LASTEXITCODE -ne 0) { $needsRecreate = $true }
}
if (!$venvPython -or $needsRecreate) {
    if (Test-Path $venvRoot) {
        $oldName = ".venv-previous-" + (Get-Date -Format "yyyyMMdd-HHmmss")
        Rename-Item -LiteralPath $venvRoot -NewName $oldName
        Write-Host "Preserved previous environment as $oldName" -ForegroundColor Yellow
    }
    & $basePython -m venv --system-site-packages $venvRoot
    if ($LASTEXITCODE -ne 0) { throw "Virtual environment creation failed." }
    $venvPython = Find-VenvPython $venvRoot
}
if (!$venvPython) { throw "Could not locate the virtual environment Python executable." }

& $venvPython -c "import yaml; print('PyYAML:', yaml.__version__)" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "PyYAML not visible in the virtual environment; installing requirements inside .venv." -ForegroundColor Yellow
    & $venvPython -m pip install -r (Join-Path $PSScriptRoot "requirements.txt")
    if ($LASTEXITCODE -ne 0) {
        throw "Dependency setup failed. For MSYS2 UCRT64, install mingw-w64-ucrt-x86_64-python-yaml with pacman."
    }
}

Write-Host "Python environment: $venvPython" -ForegroundColor Green
& $venvPython (Join-Path $PSScriptRoot "run_tests.py")
if ($LASTEXITCODE -ne 0) { throw "Automated tests failed. Do not apply monitoring." }
Write-Host "Tests passed. Use this interpreter for CLI commands: $venvPython" -ForegroundColor Green
