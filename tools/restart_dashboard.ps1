# 重启看板 —— 委托 tools/dashboard_watchdog.py --restart
#
# 为什么不再自己"关停 + 启动"（2026-12-09 深挖，原实现三个缺陷）：
#  1. 进程过滤写死 Name='python.exe'，但 keepalive 拉起的看板是 pythonw.exe
#     → Get-DashProcs 永远为空 → Wait-NoProc 立刻返回"旧进程已退出"
#     → 不等旧实例退出就启新的 → 两个实例抢 8765，输的那个 bind 失败自己关停
#     （log 里表现为 "[stop] background_loop 未能在 25s 内退出，强制离开"）
#  2. 完全不碰 keepalive 的文件锁和"启动中"标记 → 关停到拉起之间的空窗里，
#     5 分钟一次的 keepalive 会判定"看板死了"并自己拉起 → 同样抢端口
#  3. 用 start_dashboard.bat 启动（python.exe + bat 里 set 的 env），
#     与 keepalive 的启动方式（pythonw + watchdog env）不一致
#
# watchdog --restart 复用自愈路径：优雅退出（归还 TQ 槽位）→ 写"启动中"标记
# → pythonw 拉起 → 等 tdx_health=ok。它**不占**重启限流预算，也不碰通达信客户端。
#
# 用法：powershell -ExecutionPolicy Bypass -File tools\restart_dashboard.ps1
param(
    [int]$MaxTry = 3
)

$ErrorActionPreference = "Continue"
$dir      = "C:\Mac\Home\Desktop\win_WorkSpace_ClaudeCode\Stock_Dashboard"
$watchdog = Join-Path $dir "tools\dashboard_watchdog.py"

# 用 python.exe 而不是 pythonw.exe：watchdog 的 log() 会往 stdout 打，
# pythonw 没有控制台，输出会丢。**看板子进程**仍由 watchdog 统一用 pythonw 拉起。
function Get-Python {
    $p = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($p) { return $p.Source }
    $w = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($w) { return $w.Source }
    return $null
}

$py = Get-Python
if (-not $py) {
    Write-Host "[FAIL] 找不到 python.exe / pythonw.exe"
    exit 2
}

for ($try = 1; $try -le $MaxTry; $try++) {
    Write-Host "=== 第 $try/$MaxTry 次（委托 watchdog --restart）==="

    & $py $watchdog --restart
    $code = $LASTEXITCODE

    if ($code -eq 0) {
        Write-Host "  [OK] 看板就绪（tdx_health=ok）"
        exit 0
    }

    if ($code -eq 3) {
        # 锁被 keepalive 占着（它正在跑一轮自愈，完整恢复实测 ~70s）
        Write-Host "  [SKIP] keepalive 正在跑，本次未执行 —— 30 秒后重试"
        Start-Sleep -Seconds 30
        continue
    }

    Write-Host "  [FAIL] watchdog --restart 退出码 $code"
    # 失败清理由 watchdog 自己负责（它走优雅退出，不强杀 → 不漏 TQ 槽位）
    Start-Sleep -Seconds 5
}

Write-Host "[FAIL] 重启 $MaxTry 次都没成功"
Write-Host "  查 logs\dashboard.stdout.log 与 logs\keepalive.log"
Write-Host "  TQ 槽位被烧时: python tools/reset_tq_slot.py"
exit 1
