$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { throw 'Can cai Python 3.11.' }
if ($env:PARK_PYTHON) { $appPython = $env:PARK_PYTHON } else { $appPython = $python.Source }
& $appPython -c "import starlette, uvicorn, wsproto"
if ($LASTEXITCODE -ne 0) { throw 'Thieu thu vien. Chay: python -m pip install -r requirements.txt' }
& $appPython app.py
exit $LASTEXITCODE
