<#
.SYNOPSIS
    Portable Windows setup for FlowKit (Flow x Muse release).
.DESCRIPTION
    Checks Python, Node.js, npm, and Google Chrome; creates virtual environments
    and installs backend/dashboard/gateway dependencies; writes initial local .env
    files without overwriting existing user configuration, keys, cookies, or DBs.
    Does not require Administrator privileges.
#>
[CmdletBinding()]
param(
    [string]$FlowKitDir = "",
    [string]$GatewayDir = "",
    [switch]$CheckOnly,
    [switch]$SkipInstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

function Write-Info([string]$Msg) { Write-Host "[INFO] $Msg" }
function Write-Ok([string]$Msg)   { Write-Host "[OK]   $Msg" }
function Write-Warn([string]$Msg) { Write-Host "[WARN] $Msg" }
function Write-Err([string]$Msg)  { Write-Host "[ERR]  $Msg" }

function Write-Utf8NoBom([string]$Path, [string]$Content) {
    $enc = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText($Path, $Content, $enc)
}

function New-GatewayApiKey {
    $bytes = New-Object byte[] 16
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }
    $hex = -join ($bytes | ForEach-Object { $_.ToString("x2") })
    return "m2a_$hex"
}

function Find-Python {
    foreach ($candidate in @("python", "py")) {
        $cmd = @(Get-Command $candidate -ErrorAction SilentlyContinue) | Select-Object -First 1
        if (-not $cmd) { continue }
        $argsList = if ($candidate -eq "py") { @("-3", "-c") } else { @("-c") }
        try {
            $out = @(& $cmd.Source @argsList "import sys, venv; print(f'{sys.version_info.major}.{sys.version_info.minor}|{sys.executable}')" 2>$null)
            if ($LASTEXITCODE -eq 0 -and $out.Count -gt 0) {
                $parts = [string]$out[0]
                $split = $parts.Trim().Split("|", 2)
                $ver = [version]$split[0]
                if ($ver -ge [version]"3.11") {
                    return @{ Version = $split[0]; Executable = $split[1] }
                }
            }
        } catch {
            continue
        }
    }
    return $null
}

function Find-Node {
    $nodeCmd = @(Get-Command "node" -ErrorAction SilentlyContinue) | Select-Object -First 1
    $npmCmd = @(Get-Command "npm.cmd" -ErrorAction SilentlyContinue) | Select-Object -First 1
    if (-not $npmCmd) { $npmCmd = @(Get-Command "npm" -ErrorAction SilentlyContinue) | Select-Object -First 1 }
    if (-not $nodeCmd -or -not $npmCmd) { return $null }
    try {
        $out = @(& $nodeCmd.Source "--version" 2>$null)
        if ($LASTEXITCODE -ne 0 -or $out.Count -eq 0) { return $null }
        $verText = ([string]$out[0]).Trim().TrimStart("v")
        $parts = $verText.Split(".")
        if ($parts.Count -lt 2) { return $null }
        $major = [int]$parts[0]
        $minor = [int]$parts[1]
        # Matches dashboard/package-lock.json: vite@8 (^20.19.0 || >=22.12.0) and
        # eslint-visitor-keys@5 (^20.19.0 || ^22.13.0 || >=24).
        $supported = ($major -eq 20 -and $minor -ge 19) -or ($major -eq 22 -and $minor -ge 13) -or ($major -ge 24)
        if (-not $supported) { return $null }
        return @{ Version = $verText; Node = $nodeCmd.Source; Npm = $npmCmd.Source }
    } catch {
        return $null
    }
}

function Find-Chrome {
    $roots = @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
    foreach ($base in $roots) {
        $candidate = Join-Path $base "Google\Chrome\Application\chrome.exe"
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    $onPath = @(Get-Command "chrome" -ErrorAction SilentlyContinue) | Select-Object -First 1
    if ($onPath) { return $onPath.Source }
    return $null
}

function Test-DirWritable([string]$Dir) {
    $probe = Join-Path $Dir (".setup_write_probe_" + [guid]::NewGuid().ToString("N"))
    try {
        [System.IO.File]::WriteAllText($probe, "ok")
        Remove-Item -LiteralPath $probe -Force -ErrorAction SilentlyContinue
        return $true
    } catch {
        return $false
    }
}

if ([string]::IsNullOrWhiteSpace($FlowKitDir)) {
    $FlowKitDir = if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) { $PSScriptRoot } else { (Get-Location).Path }
}
$FlowKitRoot = (Resolve-Path -LiteralPath $FlowKitDir).Path
if ([string]::IsNullOrWhiteSpace($GatewayDir)) {
    $GatewayPath = Join-Path (Split-Path -Path $FlowKitRoot -Parent) "muse2api-czg"
} else {
    $GatewayPath = [System.IO.Path]::GetFullPath($GatewayDir)
}

Write-Host "============================================================"
Write-Host "  FLOWKIT PORTABLE SETUP (Windows - No Admin Required)"
Write-Host "============================================================"
Write-Info "FlowKit : $FlowKitRoot"
Write-Info "Gateway : $GatewayPath"

$missing = New-Object System.Collections.Generic.List[string]

$py = Find-Python
if ($py) {
    Write-Ok "Python $($py.Version) ($($py.Executable))"
} else {
    Write-Err "Thieu Python >= 3.11 (kem module venv) trong PATH."
    $missing.Add("Python >= 3.11")
}

$node = Find-Node
if ($node) {
    Write-Ok "Node.js $($node.Version) + npm"
} else {
    Write-Err "Thieu Node.js (^20.19.0, ^22.13.0 hoac >=24) hoac npm trong PATH."
    $missing.Add("Node.js (^20.19.0, ^22.13.0 or >=24) + npm")
}

$chrome = Find-Chrome
if ($chrome) {
    Write-Ok "Google Chrome: $chrome"
} else {
    Write-Warn "Khong tim thay Google Chrome. Can cai Google Chrome de chay extension Flow va Muse."
}

$reqFile = Join-Path $FlowKitRoot "requirements.txt"
$dashPkg = Join-Path $FlowKitRoot "dashboard\package.json"
if (-not (Test-Path -LiteralPath $reqFile)) {
    Write-Err "Thieu $reqFile"
    $missing.Add("requirements.txt")
}
if (-not (Test-Path -LiteralPath $dashPkg)) {
    Write-Err "Thieu $dashPkg"
    $missing.Add("dashboard/package.json")
}
if (-not (Test-DirWritable $FlowKitRoot)) {
    Write-Err "Khong co quyen ghi tai $FlowKitRoot. Chuyen sang thu muc nguoi dung (khong can Admin)."
    $missing.Add("Write permission")
}

$gatewayExists = Test-Path -LiteralPath $GatewayPath -PathType Container
if ($gatewayExists) {
    Write-Ok "Tim thay thu muc Muse gateway."
} else {
    Write-Warn "Chua tim thay thu muc Muse gateway tai $GatewayPath. Dat thu muc muse2api-czg canh FlowKit hoac truyen -GatewayDir."
}

if ($missing.Count -gt 0) {
    Write-Err "Thieu dieu kien cai dat: $($missing -join ', ')"
    exit 1
}

if ($CheckOnly) {
    Write-Ok "Kiem tra moi truong hoan tat (-CheckOnly)."
    exit 0
}

if (-not $SkipInstall) {
    # 1. Backend venv + dependencies
    $venvDir = Join-Path $FlowKitRoot ".venv"
    $venvPy = Join-Path $venvDir "Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $venvPy)) {
        Write-Info "Tao moi truong ao Backend tai $venvDir ..."
        & $py.Executable -m venv $venvDir
        if ($LASTEXITCODE -ne 0) { throw "Tao .venv Backend that bai." }
    } else {
        Write-Ok "Giu nguyen .venv Backend hien co."
    }
    Write-Info "Cai dat dependency Backend ..."
    & $venvPy -m pip install --disable-pip-version-check -r $reqFile
    if ($LASTEXITCODE -ne 0) { throw "Cai dat dependency Backend that bai." }

    # 2. Dashboard dependencies
    $dashDir = Join-Path $FlowKitRoot "dashboard"
    Write-Info "Cai dat dependency Dashboard ..."
    Push-Location -LiteralPath $dashDir
    try {
        if (Test-Path -LiteralPath (Join-Path $dashDir "package-lock.json")) {
            & $node.Npm ci
        } else {
            & $node.Npm install
        }
        if ($LASTEXITCODE -ne 0) { throw "Cai dat dependency Dashboard that bai." }
    } finally {
        Pop-Location
    }

    # 3. Muse gateway venv + dependencies (if present)
    $gwReq = Join-Path $GatewayPath "requirements.txt"
    if ($gatewayExists -and (Test-Path -LiteralPath $gwReq)) {
        $gwVenv = Join-Path $GatewayPath ".venv"
        $gwPy = Join-Path $gwVenv "Scripts\python.exe"
        if (-not (Test-Path -LiteralPath $gwPy)) {
            Write-Info "Tao moi truong ao Muse gateway tai $gwVenv ..."
            & $py.Executable -m venv $gwVenv
            if ($LASTEXITCODE -ne 0) { throw "Tao .venv Gateway that bai." }
        } else {
            Write-Ok "Giu nguyen .venv Gateway hien co."
        }
        Write-Info "Cai dat dependency Muse gateway ..."
        & $gwPy -m pip install --disable-pip-version-check -r $gwReq
        if ($LASTEXITCODE -ne 0) { throw "Cai dat dependency Muse gateway that bai." }
    }
} else {
    Write-Info "Bo qua buoc cai dat goi (-SkipInstall)."
}

# 4. Local configuration files (NEVER overwrite existing user files or data)
$flowkitEnv = Join-Path $FlowKitRoot ".env"
if (Test-Path -LiteralPath $flowkitEnv) {
    Write-Ok "Giu nguyen file cau hinh FlowKit hien co (khong ghi de): $flowkitEnv"
} else {
    $envContent = @(
        "# FlowKit local runtime settings (generated by setup.ps1)."
        "# Read as plain data by start_flowkit.bat (scripts/launch_flowkit.py)."
        "# Never commit this file or copy MUSE2API_KEY into Git/launchers."
        "API_HOST=127.0.0.1"
        "API_PORT=8100"
        "WS_HOST=127.0.0.1"
        "WS_PORT=9222"
        "FLOW_DASHBOARD_PORT=5173"
        "# Allow https://flow.google.com/project/<uuid> tabs without /u/N/ on default ports 8100/9222."
        "# Set OFF if you want to require /u/N/ account-verified Flow URLs only."
        "FLOW_PROD_EXPLICIT_TAB=ACCOUNT_UNVERIFIED_ACCEPTED"
        "FLOWKIT_MODES=MUSE"
        "# Paid Muse tokens may incur charges. Set 0 to skip accounts with no weekly quota."
        "MUSE_ALLOW_EXTRA_TOKENS=1"
        "FLOWKIT_MUSE_IMAGES=0"
        "MUSE2API_URL=http://127.0.0.1:18610"
        "MUSE2API_DIR=$GatewayPath"
        "FLOWKIT_MUSE_EXPECTED_DIR=$GatewayPath"
        "# Leave blank here; launcher reads MUSE2API_KEY safely from <MUSE2API_DIR>\.env."
        "MUSE2API_KEY="
        ""
    ) -join "`n"
    Write-Utf8NoBom $flowkitEnv $envContent
    Write-Ok "Da tao file cau hinh mac dinh: $flowkitEnv"
}

if ($gatewayExists) {
    $gwEnv = Join-Path $GatewayPath ".env"
    if (Test-Path -LiteralPath $gwEnv) {
        Write-Ok "Giu nguyen file cau hinh Gateway hien co (khong ghi de): $gwEnv"
    } else {
        $generatedKey = New-GatewayApiKey
        $chromeLine = if ($chrome) { "MUSE2API_CHROMIUM=$chrome" } else { "MUSE2API_CHROMIUM=" }
        $gwContent = @(
            "# Local Muse gateway settings (generated by setup.ps1)."
            "# Keep this file private; never share or commit."
            "MUSE2API_KEY=$generatedKey"
            "MUSE2API_HOST=127.0.0.1"
            "MUSE2API_PORT=18610"
            $chromeLine
            "MUSE2API_CDP_PORT=19210"
            "MUSE2API_CONCURRENCY=2"
            ""
        ) -join "`n"
        Write-Utf8NoBom $gwEnv $gwContent
        Write-Ok "Da tao file cau hinh Gateway voi khoa API ngau nhien (khong in ra man hinh): $gwEnv"
    }
}

Write-Host ""
Write-Host "============================================================"
Write-Host "  SETUP HOAN TAT"
Write-Host "============================================================"
Write-Host "  Khoi dong FlowKit: start_flowkit.bat"
Write-Host "  Cai extension Flow trong Chrome tu thu muc: $FlowKitRoot\extension"
Write-Host "  Du lieu nguoi dung (flow_agent.db, .env, cookie) khong bi ghi de khi chay lai."
Write-Host "============================================================"
exit 0
