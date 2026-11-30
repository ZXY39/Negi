param(
    [string]$Root,
    [int]$WaitPid = 0,
    [int]$Port = 18790,
    [string]$Ref = ''
)

$ErrorActionPreference = 'Stop'
$log = Join-Path $Root '.g3ku\logs\update-apply.log'
$resultPath = Join-Path $Root '.g3ku\update-apply-result.json'

function Write-RollbackLog([string]$Message) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $log) | Out-Null
    $stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    Add-Content -LiteralPath $log -Value "[$stamp] $Message" -Encoding UTF8
}

function Write-RollbackResult([string]$Outcome, [string]$Detail, [bool]$RolledBack) {
    $payload = [ordered]@{
        at = (Get-Date).ToString('o')
        ref = $Ref
        outcome = $Outcome
        stage = $Outcome
        detail = $Detail
        rolled_back = $RolledBack
    }
    $tmp = "$resultPath.tmp"
    $payload | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $tmp -Encoding UTF8
    Move-Item -LiteralPath $tmp -Destination $resultPath -Force
}

try {
    if ($WaitPid -gt 0) {
        Wait-Process -Id $WaitPid -Timeout 240 -ErrorAction SilentlyContinue
        if (Get-Process -Id $WaitPid -ErrorAction SilentlyContinue) {
            throw "update runner $WaitPid did not exit; rollback not started"
        }
    }
    Write-RollbackLog 'detached rollback started'
    $activePath = Join-Path $Root '.g3ku\update-transaction.json'
    $active = Get-Content -LiteralPath $activePath -Raw | ConvertFrom-Json
    $rollbackScript = [string]$active.rollback_script
    if (-not (Test-Path -LiteralPath $rollbackScript)) { throw "rollback script is missing: $rollbackScript" }
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $rollbackScript `
        -Dir $Root -RollbackTransaction latest -NoStart
    if ($LASTEXITCODE -ne 0) { throw "transaction rollback exited $LASTEXITCODE" }
    Write-RollbackLog 'transaction restored; relaunching previous version'

    Start-Process -FilePath (Join-Path $Root 'negi.cmd') `
        -ArgumentList "web --supervise --port $Port" `
        -WorkingDirectory $Root -WindowStyle Hidden | Out-Null
    $deadline = (Get-Date).AddSeconds(90)
    $healthy = $false
    while ((Get-Date) -lt $deadline) {
        try {
            $status = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/bootstrap/status" -TimeoutSec 3
            if ($status.ok -and $null -ne $status.item) { $healthy = $true; break }
        }
        catch { }
        Start-Sleep -Milliseconds 500
    }
    if (-not $healthy) { throw "previous version did not answer on port $Port within 90s" }
    Write-RollbackResult 'upgrade_failed' 'rolled back; 新版本启动探活失败，旧版已回滚并在原端口恢复' $true
    Write-RollbackLog 'rollback verified; previous version is serving'
    exit 0
}
catch {
    Write-RollbackLog "rollback failed: $($_.Exception.Message)"
    try {
        $activePath = Join-Path $Root '.g3ku\update-transaction.json'
        $active = Get-Content -LiteralPath $activePath -Raw | ConvertFrom-Json
        if ($active.status -eq 'rollback_pending') {
            $active.rollback_helper_started = $false
            $tmp = "$activePath.tmp"
            $active | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $tmp -Encoding UTF8
            Move-Item -LiteralPath $tmp -Destination $activePath -Force
            $manifest = Join-Path $active.backup_dir 'manifest.json'
            $active | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $manifest -Encoding UTF8
        }
    }
    catch { }
    Write-RollbackResult 'relaunch_failed' "回滚或旧版恢复失败：$($_.Exception.Message)" $false
    exit 1
}
