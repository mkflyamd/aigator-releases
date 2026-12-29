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

function Enter-DevInstance {
    param([int]$Port, [string]$ProjectDir)
    $mutex = Lock-DevPort $Port
    if ($mutex) {
        @{ pid = $PID; started = (Get-Date -Format "HH:mm"); project = $ProjectDir } | ConvertTo-Json |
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
    $which = if ($r) { " (window 'AI Gator dev :$Port', PID $($r.pid), started $($r.started), from $($r.project))" } else { "" }
    "Port $Port already has a dev.ps1 running$which."
    "Close that window, or press Ctrl+C in it, then run this again."
    "To run a second copy beside it, pick another port: .\dev.ps1 -Port $($Port + 1)"
}

# For a restart: ends the dev.ps1 window that holds the port, and nothing when none does.
function Stop-DevInstance {
    param([int]$Port)
    $mutex = Lock-DevPort $Port
    if ($mutex) { Exit-DevInstance $mutex; return }
    $r = Get-DevInstanceRecord $Port
    if (-not $r) { return }
    $p = Get-Process -Id $r.pid -ErrorAction SilentlyContinue
    if ($p -and $p.ProcessName -match '^(powershell|pwsh)$') {
        Write-Host "  stopping the dev.ps1 window already on :$Port (PID $($p.Id))" -ForegroundColor DarkGray
        Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
        [void]$p.WaitForExit(5000)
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
