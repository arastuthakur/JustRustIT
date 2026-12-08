$env:PYTHONPATH = "$PSScriptRoot\src;$env:PYTHONPATH"
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (Test-Path $venvPy) {
    & $venvPy -m just_rust_it @args
    exit $LASTEXITCODE
}
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if ($pyCmd) {
    & $pyCmd.Source -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
    if ($LASTEXITCODE -eq 0) {
        & $pyCmd.Source -m just_rust_it @args
        exit $LASTEXITCODE
    }
}
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if ($uvCmd) {
    $uvPy = & $uvCmd.Source python find ">=3.11" 2>$null
    if ($LASTEXITCODE -eq 0 -and $uvPy) {
        & $uvPy -m just_rust_it @args
        exit $LASTEXITCODE
    }
}
Write-Error "Python 3.11+ is required to run just-rust-it."
exit 1
