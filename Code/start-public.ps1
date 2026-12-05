
$ErrorActionPreference = "Stop"

# ==========================================
# SMART PARKING - PUBLIC DEMO
# Cloudflare Quick Tunnel
# ==========================================

$Root = $PSScriptRoot
Set-Location $Root

# 1. Check project files
$Required = @(
    "app.py",
    "parking.py",
    "requirements.txt",
    "web\login.html",
    "web\admin.html",
    "web\staff.html",
    "web\customer.html"
)

foreach ($file in $Required) {
    if (!(Test-Path (Join-Path $Root $file))) {
        throw "Missing file: $file"
    }
}

# 2. Check Python
if (!(Get-Command python -ErrorAction SilentlyContinue)) {
    throw "Python not found."
}

# 3. Find Cloudflare executable
$Cloud = Get-Command cloudflared -ErrorAction SilentlyContinue

if ($Cloud) {
    $CloudExe = $Cloud.Source
}
else {
    $CloudExe = "C:\Program Files (x86)\cloudflared\cloudflared.exe"
}

if (!(Test-Path $CloudExe)) {
    throw "cloudflared.exe not found."
}

# 4. Configure server
$Port = 8765
$LocalUrl = "http://127.0.0.1:$Port"

$env:PARK_BIND = "127.0.0.1"
$env:PARK_PORT = "$Port"
$env:PARK_DEMO = "1"
$env:PARK_SECURE_COOKIE = "1"

# Separate database from local version
$DataDir = Join-Path $Root "data"
New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

$DbPath = Join-Path $DataDir "parking-public.sqlite3"
$env:PARK_DB = $DbPath

Remove-Item Env:PARK_DATABASE_URL -ErrorAction SilentlyContinue
Remove-Item Env:PARK_ADMIN_PASSWORD -ErrorAction SilentlyContinue
Remove-Item Env:PARK_STAFF_PASSWORD -ErrorAction SilentlyContinue

# 5. Create public demo credentials
if (!(Test-Path $DbPath)) {

    Write-Host ""
    Write-Host "CREATE PUBLIC DEMO ACCOUNTS" -ForegroundColor Cyan

    function Read-PlainPassword($prompt) {
        $secure = Read-Host $prompt -AsSecureString
        $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)

        try {
            return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr)
        }
        finally {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr)
        }
    }

    $admin = Read-PlainPassword "New Admin password (minimum 10 characters)"
    $staff = Read-PlainPassword "New Staff password (minimum 10 characters)"

    if ($admin.Length -lt 10 -or $staff.Length -lt 10) {
        throw "Passwords must contain at least 10 characters."
    }

    $env:PARK_ADMIN_PASSWORD = $admin
    $env:PARK_STAFF_PASSWORD = $staff

    $admin = $null
    $staff = $null
}

# 6. Check port
$test = [System.Net.Sockets.TcpListener]::new(
    [System.Net.IPAddress]::Loopback, $Port
)

try {
    $test.Start()
}
catch {
    throw "Port 8765 is already in use. Stop the local server first."
}
finally {
    $test.Stop()
}

# 7. Start Quick Tunnel
$OutLog = Join-Path $env:TEMP "parking-tunnel-out.log"
$ErrLog = Join-Path $env:TEMP "parking-tunnel-error.log"

Remove-Item $OutLog, $ErrLog -Force -ErrorAction SilentlyContinue

$Tunnel = $null

try {

    Write-Host ""
    Write-Host "Starting Cloudflare Tunnel..." -ForegroundColor Cyan

    $Tunnel = Start-Process `
        -FilePath $CloudExe `
        -ArgumentList @("tunnel", "--url", $LocalUrl) `
        -PassThru `
        -WindowStyle Hidden `
        -RedirectStandardOutput $OutLog `
        -RedirectStandardError $ErrLog

    # 8. Obtain public URL
    $PublicUrl = $null

    for ($i = 0; $i -lt 60; $i++) {

        foreach ($logFile in @($OutLog, $ErrLog)) {

            if (Test-Path $logFile) {
                try {
                    $content = [IO.File]::ReadAllText($logFile)

                    $match = [regex]::Match(
                        $content,
                        'https://[a-z0-9-]+\.trycloudflare\.com'
                    )

                    if ($match.Success) {
                        $PublicUrl = $match.Value
                        break
                    }
                }
                catch {}
            }
        }

        if ($PublicUrl) { break }

        if ($Tunnel.HasExited) {
            throw "Cloudflare process exited unexpectedly."
        }

        Start-Sleep -Seconds 1
    }

    if (!$PublicUrl) {
        throw "Could not obtain public URL. Check Cloudflare logs."
    }

    # 9. Configure exact trusted hostname
    $PublicHost = ([Uri]$PublicUrl).Host

    $env:PARK_ALLOWED_HOSTS = "127.0.0.1,localhost,$PublicHost"
    $env:PARK_PUBLIC_BASE_URL = $PublicUrl

    # 10. Display information
    Write-Host ""
    Write-Host "========================================" -ForegroundColor Green
    Write-Host " SMART PARKING PUBLIC WEBSITE" -ForegroundColor Green
    Write-Host "========================================" -ForegroundColor Green

    Write-Host ""
    Write-Host "PUBLIC URL: $PublicUrl" -ForegroundColor Yellow
    Write-Host "LOCAL URL : $LocalUrl"
    Write-Host "DATABASE  : $DbPath"

    Write-Host ""
    Write-Host "Starting FastAPI..." -ForegroundColor Cyan
    Write-Host "Press CTRL+C to stop."
    Write-Host ""

    # 11. Start backend
    & python .\app.py

}
finally {

    # 12. Stop Cloudflare tunnel
    if ($Tunnel -and !$Tunnel.HasExited) {
        Stop-Process -Id $Tunnel.Id -Force -ErrorAction SilentlyContinue
    }

    Write-Host ""
    Write-Host "Smart Parking stopped." -ForegroundColor Yellow
}
