# 重启看板的稳妥流程
#   1. POST /api/shutdown（优雅，让 TQ 槽位归还）
#   2. **等旧进程从进程表消失**（不只等端口释放 —— 旧实例的 HTTP server
#      还在监听时新实例 bind 失败，会自己走 finally 关停）
#   3. 启动
#   4. 等 /api/health 的 tdx_health=ok（不是只等端口监听）
#   5. 失败重试（keepalive 每 5 分钟判一次"未响应"并请求优雅退出，
#      撞上就再试一次）
param(
    [int]$MaxTry = 3,
    [int]$HealthWaitSec = 150
)

$ErrorActionPreference = "Continue"
$dir = "C:\Mac\Home\Desktop\win_WorkSpace_ClaudeCode\Stock_Dashboard"
$base = "http://127.0.0.1:8765"

function Get-DashProcs {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -like '*stock_dashboard*' }
}

function Get-Health {
    try {
        $r = Invoke-RestMethod -Uri "$base/api/health" -TimeoutSec 8
        return $r.tdx_health
    } catch { return $null }
}

function Wait-NoProc([int]$sec) {
    for ($i = 0; $i -lt $sec; $i++) {
        if (-not (Get-DashProcs)) { return $true }
        Start-Sleep -Seconds 1
    }
    return (-not (Get-DashProcs))
}

for ($try = 1; $try -le $MaxTry; $try++) {
    Write-Host "=== 第 $try/$MaxTry 次 ==="

    # ① 优雅关停
    try {
        Invoke-RestMethod -Uri "$base/api/shutdown" -Method Post -TimeoutSec 15 | Out-Null
        Write-Host "  已请求优雅退出"
    } catch { Write-Host "  关停请求失败（可能没在跑）: $($_.Exception.Message)" }

    # ② 等旧进程**彻底消失**
    if (-not (Wait-NoProc 60)) {
        Write-Host "  [WARN] 旧进程 60s 内没退出，强制结束"
        Get-DashProcs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
        Wait-NoProc 15 | Out-Null
    }
    Write-Host "  旧进程已退出"

    # ③ 启动
    Start-Process -FilePath "$dir\start_dashboard.bat" -WorkingDirectory $dir -WindowStyle Hidden | Out-Null

    # ④ 等健康（tdx_health=ok，不是只等端口）
    $ok = $false
    for ($i = 0; $i -lt [int]($HealthWaitSec / 3); $i++) {
        Start-Sleep -Seconds 3
        if ((Get-Health) -eq "ok") { $ok = $true; break }
    }
    if ($ok) {
        Write-Host "  [OK] 看板就绪（tdx_health=ok）"
        exit 0
    }
    Write-Host "  [FAIL] 没就绪"
    # 失败清理，避免残留实例占端口
    Get-DashProcs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Wait-NoProc 15 | Out-Null
    Start-Sleep -Seconds 5
}

Write-Host "[FAIL] 重启 $MaxTry 次都没成功"
exit 1
