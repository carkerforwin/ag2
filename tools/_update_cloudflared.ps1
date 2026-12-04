$ErrorActionPreference = 'Continue'
$log = 'D:\ag2severs\_cf_update.log'
function Log($m) { $m | Out-File -FilePath $log -Encoding utf8 -Append; Write-Host $m }

"" | Out-File -FilePath $log -Encoding utf8
Log "=== $(Get-Date -Format 'HH:mm:ss') 更新 cloudflared ==="

$dst = 'D:\ReverseTools\cloudflared\cloudflared.exe'
$new = 'D:\ReverseTools\cloudflared\cloudflared_2026.10.7.exe'

Log "旧版本: $(& $dst --version 2>&1)"
Log "新版本: $(& $new --version 2>&1)"

try {
    Stop-Service Cloudflared -Force -ErrorAction Stop
    Log "服务已停止"
} catch {
    Log "停止服务失败: $($_.Exception.Message)"
    exit 1
}

Start-Sleep -Seconds 2
try {
    Copy-Item $new $dst -Force -ErrorAction Stop
    Log "exe 已替换"
} catch {
    Log "替换失败: $($_.Exception.Message)"
    Start-Service Cloudflared
    exit 1
}

Log "替换后版本: $(& $dst --version 2>&1)"

try {
    Start-Service Cloudflared -ErrorAction Stop
    Log "服务已启动"
} catch {
    Log "启动服务失败: $($_.Exception.Message)"
    exit 1
}

Start-Sleep -Seconds 10
$svc = Get-Service Cloudflared
Log "服务状态: $($svc.Status)"
$p = Get-Process cloudflared -ErrorAction SilentlyContinue
Log "进程: $($p.Id -join ',')"
$ready = & curl.exe -s --max-time 8 'http://127.0.0.1:20241/ready'
Log "ready: $ready"
Log "=== 完成 ==="
