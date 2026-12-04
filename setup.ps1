$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

function Find-Python {
    if (Get-Command py -ErrorAction SilentlyContinue) { return @("py", "-3") }
    if (Get-Command python -ErrorAction SilentlyContinue) { return @("python") }
    if (Get-Command python3 -ErrorAction SilentlyContinue) { return @("python3") }
    throw "Python 3.10+ not found. Install it from https://www.python.org/downloads/"
}

$py = Find-Python
if ($py -is [array]) {
    $pyExe = $py[0]
    $pyArgs = @($py[1..($py.Count - 1)])
} else {
    $pyExe = $py
    $pyArgs = @()
}

$version = & $pyExe @pyArgs -c "import sys; print('%d.%d' % sys.version_info[:2])"
if ([version]$version -lt [version]"3.10") {
    throw "Python $version found, but 3.10+ is required."
}
Write-Host "Using Python $version"

if (-not (Test-Path -LiteralPath ".venv")) {
    Write-Host "Creating .venv ..."
    & $pyExe @pyArgs -m venv .venv
}

$vpy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $vpy)) { throw ".venv creation failed: $vpy" }

Write-Host "Installing dependencies (mcp SDK; core has no third-party deps) ..."
& $vpy -m pip install --upgrade pip | Out-Null
& $vpy -m pip install -r requirements.txt

if (-not (Test-Path -LiteralPath "data\mistakes.db")) {
    Write-Host "Seeding fictional demo data ..."
    & $vpy scripts\demo_seed.py
} else {
    Write-Host "data\mistakes.db already exists; keeping it."
    Write-Host "To reset the demo data: .venv\Scripts\python.exe scripts\demo_seed.py --force"
}

Write-Host ""
Write-Host "Quick check:"
& $vpy -m mistake_bank.cli stats

Write-Host ""
Write-Host "Next:"
Write-Host "  1. python scripts\demo_tour.py"
Write-Host "  2. python scripts\mcp_config.py   (paste into your AI client)"
Write-Host "  3. Open this folder in the AI client and say: 开始上课"
