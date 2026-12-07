param(
    [string]$Python = "",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8765,
    [switch]$Foreground
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $Python) {
    $VenvPy = Join-Path $Root ".venv\Scripts\python.exe"
    if (Test-Path $VenvPy) {
        $Python = $VenvPy
    } else {
        $Python = "python"
    }
}
$ProbeHost = if ($BindHost -in @("0.0.0.0", "::", "[::]")) { "127.0.0.1" } else { $BindHost }
$HealthUrl = "http://$ProbeHost`:$Port/api/health"

$LogDir = Join-Path $Root "log"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }
$PidFile = Join-Path $LogDir "agc_web.pid"

try {
    $resp = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 2
    if ($resp.ok -and $resp.service -eq "qinling-agc") {
        if ($resp.pid) {
            Set-Content -LiteralPath $PidFile -Value "$($resp.pid)" -Encoding Ascii
        }
        Write-Host "AGC 服务已在运行: http://$ProbeHost`:$Port/ (PID=$($resp.pid))"
        exit 0
    }
    throw "端口 $Port 已被其他服务占用"
} catch {
    if ($_.Exception.Message -like "*占用*") { throw }
}

if ($Foreground) {
    Write-Host "正在前台启动 AGC 服务: http://$ProbeHost`:$Port/ (Ctrl+C 停止)"
    & $Python -X utf8 (Join-Path $Root "run_agc.py") --foreground --host $BindHost --port "$Port"
    exit $LASTEXITCODE
}

$OutLog = Join-Path $LogDir "agc_web.stdout.log"
$ErrLog = Join-Path $LogDir "agc_web.stderr.log"

$proc = Start-Process -FilePath $Python `
    -ArgumentList @("-X", "utf8", (Join-Path $Root "run_agc.py"), "--foreground", "--host", $BindHost, "--port", "$Port") `
    -WorkingDirectory $Root `
    -WindowStyle Hidden `
    -RedirectStandardOutput $OutLog `
    -RedirectStandardError $ErrLog `
    -PassThru

for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 300
    if ($proc.HasExited) {
        $errText = if (Test-Path $ErrLog) { Get-Content -LiteralPath $ErrLog -Raw -ErrorAction SilentlyContinue } else { "" }
        throw "AGC 服务启动失败 (退出码 $($proc.ExitCode)): $errText"
    }
    try {
        $resp = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 2
        if ($resp.ok -and $resp.service -eq "qinling-agc") {
            $servicePid = if ($resp.pid) { $resp.pid } else { $proc.Id }
            Set-Content -LiteralPath $PidFile -Value "$servicePid" -Encoding Ascii
            Write-Host "AGC 服务启动成功: http://$ProbeHost`:$Port/ (PID=$servicePid，已脱离后台运行)"
            exit 0
        }
    } catch {}
}

throw "AGC 服务启动超时，请检查日志: $ErrLog"
