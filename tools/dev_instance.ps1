# One dev.ps1 per port, told apart by a named mutex. Windows frees it when its owner dies, so a closed or crashed
# window never locks the next one out. The record in TEMP only says which window to close.
# Dot-sourced by dev.ps1 and launch-dev.ps1.

function Get-DevRecordPath {
    param([int]$Port)
    Join-Path $env:TEMP "aigator-dev-$Port.json"
}

# The held mutex, or $null when another dev.ps1 has this port.
function Lock-DevPort {
    param([int]$Port)
    $mutex = $null
    try {
        $mutex = New-Object System.Threading.Mutex($false, "Local\AIGatorDev-$Port")
        if ($mutex.WaitOne(0)) { return $mutex }
        $mutex.Dispose()
    } catch [System.Threading.AbandonedMutexException] {
        return $mutex
    } catch [System.UnauthorizedAccessException] {
        # held by an elevated window
    }
    return $null
}

# $WindowPort is the port in the window's title, which a window that fell back to another port does not change.
function Enter-DevInstance {
    param([int]$Port, [string]$ProjectDir, [int]$WindowPort = $Port)
    $mutex = Lock-DevPort $Port
    if ($mutex) {
        @{ pid = $PID; started = (Get-Date -Format "HH:mm"); project = $ProjectDir; window = $WindowPort } | ConvertTo-Json |
            Set-Content -Path (Get-DevRecordPath $Port) -Encoding UTF8
    }
    return $mutex
}

function Exit-DevInstance {
    param($Mutex)
    if ($Mutex) {
        try { $Mutex.ReleaseMutex() } catch {}
        $Mutex.Dispose()
    }
}

function Get-DevInstanceRecord {
    param([int]$Port)
    try { Get-Content (Get-DevRecordPath $Port) -Raw -ErrorAction Stop | ConvertFrom-Json } catch { $null }
}

function Get-DevInstanceMessage {
    param([int]$Port)
    $r = Get-DevInstanceRecord $Port
    $which = if ($r) { " (window 'AI Gator dev :$($r.window)', PID $($r.pid), started $($r.started), from $($r.project))" } else { "" }
    "Port $Port already has a dev.ps1 running$which."
    "Close that window, or press Ctrl+C in it, then run this again."
    "To run a second copy beside it, pick another port: .\dev.ps1 -Port $($Port + 1)"
}

# A window's own server processes: the cmd wrapper, uvicorn and its reload worker. Nothing else it started is
# visited, so terminal hosts and agent sessions outlive a restart.
function Get-DevServerProcessIds {
    param([int]$ParentId, $Processes = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue))
    foreach ($p in @($Processes | Where-Object { $_.ParentProcessId -eq $ParentId })) {
        if (($p.Name -eq 'cmd.exe' -and $p.CommandLine -match 'aigator-uvicorn-\d+\.cmd') -or
            ($p.Name -match '^python' -and $p.CommandLine -match 'uvicorn\s+web\.app:app|spawn_main\(parent_pid=')) {
            $p.ProcessId
            Get-DevServerProcessIds -ParentId $p.ProcessId -Processes $Processes
        }
    }
}

# For a restart: ends the dev.ps1 window that holds the port and its server, and nothing when none does.
function Stop-DevInstance {
    param([int]$Port)
    $mutex = Lock-DevPort $Port
    if ($mutex) { Exit-DevInstance $mutex; return }
    $r = Get-DevInstanceRecord $Port
    if (-not $r) { return }
    $p = Get-Process -Id $r.pid -ErrorAction SilentlyContinue
    if ($p -and $p.ProcessName -match '^(powershell|pwsh)$') {
        Write-Host "  stopping the dev.ps1 window already on :$Port (PID $($p.Id))" -ForegroundColor DarkGray
        $server = @(Get-DevServerProcessIds -ParentId $p.Id)
        # The window goes first, or it restarts the server it loses.
        Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
        [void]$p.WaitForExit(5000)
        if ($server.Count) {
            Stop-Process -Id $server -Force -ErrorAction SilentlyContinue
            Wait-Process -Id $server -Timeout 5 -ErrorAction SilentlyContinue
        }
    }
}

# What to stop when a port stays held. A uvicorn whose parent died leaves a worker that names that parent's PID.
# The cmd.exe wrappers never hold a port, so they are not listed.
function Get-PortHolderHint {
    param(
        [int]$Port,
        [int[]]$OwnerPids,
        $Processes = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
    )
    $held = @($Processes | Where-Object {
        $p = $_
        ($OwnerPids -contains $p.ProcessId) -or
        ($p.Name -match '^python' -and (
            $p.CommandLine -match "uvicorn.*--port\s+$Port\b" -or
            @($OwnerPids | Where-Object { $p.CommandLine -match "spawn_main\(parent_pid=$_\b" }).Count -gt 0))
    })
    if ($held.Count -eq 0) {
        "Port $Port is held, but no running process could be matched to it."
        "Restart Windows to free it, or use another port: .\dev.ps1 -Port $($Port + 1)"
        return
    }
    "Port $Port is still held by: $(($held | ForEach-Object { "$($_.Name) (PID $($_.ProcessId))" }) -join ', ')."
    "To stop it: Stop-Process -Id $(($held | ForEach-Object { $_.ProcessId }) -join ',') -Force"
}
