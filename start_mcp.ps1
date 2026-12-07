# 启动秦岭微电网 AGC 独立 MCP 服务（默认 Streamable HTTP 模式 + --daemon 后台脱离运行，传 -Foreground 或 --foreground 时留前台）
param(
    [string]$Python = "",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8766,
    [string]$Mode = "auto",
    [string]$BaseUrl = "",
    [string]$Prefix = "agc",
    [switch]$Foreground,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$PythonExe = $Python
if (-not $PythonExe) {
    $VenvPy = Join-Path $Root ".venv\Scripts\python.exe"
    if (Test-Path $VenvPy) {
        $PythonExe = $VenvPy
    } else {
        $PythonExe = "python"
    }
}

$HasFg = $Foreground.IsPresent
$HasTransport = $false
$IsStdio = $false
if ($ExtraArgs) {
    for ($i = 0; $i -lt $ExtraArgs.Count; $i++) {
        $arg = $ExtraArgs[$i]
        if ($arg -ieq "--foreground") {
            $HasFg = $true
        }
        if ($arg -ieq "--transport") {
            $HasTransport = $true
            if (($i + 1) -lt $ExtraArgs.Count -and $ExtraArgs[$i + 1] -ieq "stdio") {
                $IsStdio = $true
            }
        } elseif ($arg -ilike "--transport=*") {
            $HasTransport = $true
            if ($arg -ieq "--transport=stdio") {
                $IsStdio = $true
            }
        }
    }
}

$CmdArgs = @("-X", "utf8", (Join-Path $Root "run_agc_mcp.py"))
if (-not $HasTransport) {
    $CmdArgs += @("--transport", "streamable-http")
}
if ($BindHost) {
    $CmdArgs += @("--host", $BindHost)
}
if ($Port -gt 0) {
    $CmdArgs += @("--port", "$Port")
}
if ($Mode) {
    $CmdArgs += @("--mode", $Mode)
}
if ($BaseUrl) {
    $CmdArgs += @("--base-url", $BaseUrl)
}
if ($Prefix) {
    $CmdArgs += @("--prefix", $Prefix)
}

# 仅在非 stdio 模式下启用后台脱离；stdio 模式严禁转后台
if (-not $IsStdio) {
    if ($HasFg) {
        $CmdArgs += "--foreground"
    } else {
        $CmdArgs += "--daemon"
    }
}

if ($ExtraArgs) {
    foreach ($arg in $ExtraArgs) {
        if ($arg -ine "--foreground" -and $arg -ine "--daemon" -and $arg -ine "--background") {
            $CmdArgs += $arg
        }
    }
}

& $PythonExe @CmdArgs
exit $LASTEXITCODE
