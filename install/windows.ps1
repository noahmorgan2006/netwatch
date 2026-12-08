# netwatch - Windows installer
# BatchForge Coding Solutions
#
# Reads netwatch.conf from the main netwatch folder. Run windows.bat (asks for admin), or from an admin PowerShell:
#     powershell -ExecutionPolicy Bypass -File windows.ps1
#     powershell -ExecutionPolicy Bypass -File windows.ps1 -Uninstall
#
# Installs Python if needed, copies netwatch to C:\ProgramData\netwatch and registers a scheduled task
# that runs as SYSTEM: starts at boot (no login needed) and restarts itself if it stops.

param([switch]$Uninstall)
$ErrorActionPreference = "Stop"
$TaskName = "netwatch"
$RuleName = "netwatch status page"
$Dest = Join-Path $env:ProgramData "netwatch"
$Src = Split-Path -Parent $PSScriptRoot
$Conf = Join-Path $Dest "netwatch.conf"     # installed copy, locked down
$SrcConf = Join-Path $Src "netwatch.conf"   # the one you edit
$Db = Join-Path $Dest "netwatch.db"

function Say($m) { Write-Host "-- $m" }
function Warn($m) { Write-Host "!! $m" -ForegroundColor Yellow }

$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "Please run this as administrator (use windows.bat)." -ForegroundColor Red; exit 1
}

New-Item -ItemType Directory -Force -Path $Dest | Out-Null
try { Start-Transcript -Path (Join-Path $Dest "install.log") -Force | Out-Null } catch { }

function Stop-Netwatch {
    Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | ForEach-Object {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    }
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
        Where-Object { $_.CommandLine -like "*netwatch.py*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

if ($Uninstall) {
    Stop-Netwatch
    Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | ForEach-Object {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    Remove-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
    Say "netwatch removed. Your data is still in $Dest (delete that folder to remove it)."
    exit 0
}

# --- settings (KEY=VALUE lines) ---
$cfg = @{}
if (Test-Path $SrcConf) {
    foreach ($line in Get-Content $SrcConf) {
        $t = $line.Trim()
        if (-not $t -or $t.StartsWith("#") -or -not $t.Contains("=")) { continue }
        $k, $v = $t.Split("=", 2)
        $cfg[$k.Trim()] = $v.Trim().Trim('"')
    }
    Write-Host "== netwatch setup (settings from $SrcConf)"
} else {
    Write-Host "== netwatch setup (no netwatch.conf - defaults: standalone, page on port 8080)"
}
$HubUrl = "$($cfg["HUB_URL"])"
$HubToken = "$($cfg["HUB_TOKEN"])"
$Label = if ($cfg["NODE_NAME"]) { $cfg["NODE_NAME"] } else { $env:COMPUTERNAME }
$Port = if ("$($cfg["WEB_PORT"])" -match '^\d+$') { [int]$cfg["WEB_PORT"] } else { 8080 }
$WebPass = "$($cfg["WEB_PASSWORD"])"
Say "Node name: $Label"

# --- 1. Python (machine-wide so the SYSTEM task can use it) ---
function Test-Py($exe) {
    # real Python 3.8+ with sqlite3, not the Microsoft Store stub
    if (-not $exe -or -not (Test-Path $exe) -or $exe -like "*WindowsApps*") { return $false }
    $py = Join-Path (Split-Path $exe) "python.exe"
    if (-not (Test-Path $py)) { return $false }
    & $py -c "import sys, sqlite3; sys.exit(0 if sys.version_info >= (3, 8) else 1)" 2>$null
    return ($LASTEXITCODE -eq 0)
}
function Find-Pythonw {
    $cands = @()
    $cands += Get-ChildItem "$env:ProgramFiles\Python3*\pythonw.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending
    $cands += Get-ChildItem "${env:ProgramFiles(x86)}\Python3*\pythonw.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending
    foreach ($root in "HKLM:\SOFTWARE\Python\PythonCore", "HKCU:\SOFTWARE\Python\PythonCore") {
        Get-ChildItem $root -ErrorAction SilentlyContinue | Sort-Object PSChildName -Descending | ForEach-Object {
            $ip = Get-ItemProperty (Join-Path $_.PSPath "InstallPath") -ErrorAction SilentlyContinue
            if ($ip.WindowedExecutablePath) { $cands += $ip.WindowedExecutablePath }
            elseif ($ip.'(default)') { $cands += (Join-Path $ip.'(default)' "pythonw.exe") }
        }
    }
    # per-user installs (winget likes to put it here)
    $cands += Get-ChildItem "$env:SystemDrive\Users\*\AppData\Local\Programs\Python\Python3*\pythonw.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending
    foreach ($launcher in "$env:SystemRoot\py.exe", "$env:LOCALAPPDATA\Programs\Python\Launcher\py.exe") {
        if (Test-Path $launcher) {
            $exe = & $launcher -3 -c "import sys; print(sys.executable)" 2>$null
            if ($exe) { $cands += (Join-Path (Split-Path $exe) "pythonw.exe") }
        }
    }
    foreach ($c in $cands) {
        $path = if ($c -is [System.IO.FileInfo]) { $c.FullName } else { "$c" }
        if (Test-Py $path) { return $path }
    }
    return $null
}
$pyw = Find-Pythonw
if (-not $pyw) {
    Say "Installing Python 3.12 for all users (winget)..."
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Write-Host "winget isn't available. Install Python from python.org with 'Install for all users' checked, then run this again." -ForegroundColor Red
        exit 1
    }
    # the Python installer ignores winget's --scope unless you pass its own all-users switch
    winget install -e --id Python.Python.3.12 --scope machine --silent --accept-package-agreements `
        --accept-source-agreements --override "/quiet InstallAllUsers=1 PrependPath=1 Include_launcher=1" | Out-Host
    $pyw = Find-Pythonw
    if (-not $pyw) {
        Write-Host "Python installed but can't be found. Install it from python.org ('Install for all users'), then run this again." -ForegroundColor Red
        exit 1
    }
}
if ($pyw -like "*\Users\*") { Warn "Using a per-user Python ($pyw). Works, but if you uninstall it netwatch stops." }
Say "Python: $pyw"

# --- 2. files ---
Stop-Netwatch
foreach ($f in "netwatch.py", "server.py", "analyze.py", "compare.py") {
    $p = Join-Path $Src $f
    if (-not (Test-Path $p)) { Write-Host "Missing $f - keep the install folder inside the netwatch folder." -ForegroundColor Red; exit 1 }
    Copy-Item $p $Dest -Force
}
# config may hold a password / hub token, so only SYSTEM + Administrators can read it
if (Test-Path $SrcConf) { Copy-Item $SrcConf $Conf -Force } elseif (-not (Test-Path $Conf)) { New-Item -ItemType File $Conf | Out-Null }
icacls $Conf /inheritance:r /grant:r "*S-1-5-18:F" "*S-1-5-32-544:F" | Out-Null
# leftovers from the older installer
$oldHub = Join-Path $Dest "hub.conf"; if (Test-Path $oldHub) { Remove-Item $oldHub -Force }
$oldDb = Join-Path $Dest "desktop.db"
if ((Test-Path $oldDb) -and -not (Test-Path $Db)) {
    foreach ($x in "", "-wal", "-shm") { if (Test-Path "$oldDb$x") { Move-Item "$oldDb$x" "$Db$x" } }
    Say "Kept your old data (desktop.db -> netwatch.db)"
}
Say "Files copied to $Dest"

# --- 3. hub (optional) ---
if ($HubUrl) {
    if (-not $HubToken) {
        Warn "HUB_URL is set but HUB_TOKEN is empty - netwatch won't start until you add the token (or clear HUB_URL)."
    } else {
        try {
            Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -Uri ($HubUrl.TrimEnd('/') + "/healthz") | Out-Null
            Say "Hub is reachable: $HubUrl"
        } catch { Warn "Can't reach the hub right now. netwatch keeps logging and uploads once it can." }
    }
} else { Say "No hub set: running standalone" }

# --- 4. what's this PC connected to ---
$route = Get-NetRoute -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue | Sort-Object RouteMetric | Select-Object -First 1
if ($route) {
    $ad = Get-NetAdapter -InterfaceIndex $route.ifIndex -ErrorAction SilentlyContinue
    $kind = if ($ad.PhysicalMediaType -match "802.11|Wireless" -or $ad.InterfaceDescription -match "Wi-?Fi|Wireless") { "Wi-Fi" } else { "wired" }
    Say "Connected ($kind) through: $($ad.Name) ($($ad.InterfaceDescription))"
    if ($kind -eq "Wi-Fi") {
        Say "Windows 11: Wi-Fi details need Settings > Privacy & security > Location > 'Let desktop apps access your location'."
    }
} else { Warn "No network connection right now - netwatch will still install and log that." }
$src = (w32tm /query /source 2>$null) -join ""
Say "Clock source: $src"
if ($src -match "Local CMOS|Free-running") { Warn "Windows isn't syncing its clock. Run: w32tm /resync /force" }

# --- 5. scheduled task (acts like a service) ---
$taskArgs = "`"$Dest\netwatch.py`" -q -d `"$Db`" --config `"$Conf`""
$action = New-ScheduledTaskAction -Execute $pyw -Argument $taskArgs -WorkingDirectory $Dest
$atBoot = New-ScheduledTaskTrigger -AtStartup
$watchdog = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew
Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | ForEach-Object {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($atBoot, $watchdog) -Principal $principal `
    -Settings $settings -Description "netwatch connectivity logger ($Label)" | Out-Null
Start-ScheduledTask -TaskName $TaskName
Say "Task '$TaskName' registered: starts at boot, checked every 5 minutes, runs as SYSTEM"

# --- 6. status page: only reachable from other devices when it has a password ---
Remove-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
if ($Port -gt 0 -and $WebPass) {
    New-NetFirewallRule -DisplayName $RuleName -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow | Out-Null
    Say "Firewall opened for the status page on port $Port (password protected)"
}

# --- 7. check it ---
Start-Sleep -Seconds 12
$state = (Get-ScheduledTask -TaskName $TaskName).State
if ($state -eq "Running" -and (Test-Path $Db)) {
    Write-Host "`n== Done. netwatch is running and logging to $Db" -ForegroundColor Green
    if ($Port -gt 0) {
        $url = "http://localhost:$Port"
        if ($WebPass) { Write-Host "   Status page:  $url  (user: admin + your WEB_PASSWORD; other devices use this PC's IP)" }
        else { Write-Host "   Status page:  $url  (this PC only)" }
        try { Start-Process $url } catch { }
    }
} else {
    Warn "Task state is '$state'. Check Task Scheduler > netwatch > History, or run it by hand to see errors:"
    Write-Host "   & `"$($pyw -replace 'pythonw','python')`" `"$Dest\netwatch.py`" -d `"$Db`" --config `"$Conf`""
}
Write-Host "   Change settings: edit netwatch.conf, then run windows.bat again"
Write-Host "   Uninstall:       windows.bat -Uninstall"
try { Stop-Transcript | Out-Null } catch { }
