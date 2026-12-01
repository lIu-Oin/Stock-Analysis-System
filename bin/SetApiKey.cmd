@echo off
setlocal DisableDelayedExpansion
set "HITHINK_SETUP_SCRIPT=%~f0"
powershell.exe -NoLogo -NoProfile -Command "$ErrorActionPreference = 'Stop'; $content = Get-Content -LiteralPath $env:HITHINK_SETUP_SCRIPT -Encoding UTF8 -Raw; $parts = $content -split '(?m)^# POWERSHELL\r?$', 2; & ([scriptblock]::Create($parts[1]))"
echo.
echo Close this window to exit.
:hold
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "try { [Console]::TreatControlCAsInput = $true } catch {}; while ($true) { Start-Sleep -Seconds 3600 }"
goto hold

# POWERSHELL
$name = 'HITHINK_FINANCE_API_KEY'
$userKey = [Environment]::GetEnvironmentVariable($name, 'User')
$currentKey = [Environment]::GetEnvironmentVariable($name, 'Process')
if (-not [string]::IsNullOrWhiteSpace($userKey) -or
    -not [string]::IsNullOrWhiteSpace($currentKey)) {
    Write-Host '[已配置] 同花顺 API Key 已配置。'
    return
}

$managementUrl = 'https://fuyao.aicubes.cn/admin/'
$probeUrl = 'https://fuyao.aicubes.cn/api/meta/tickers/search?q=002938.SZ&asset_type=a-share&limit=1'
Write-Host "请在同花顺 API Key 管理页获取 Key：$managementUrl"

while ($true) {
    $secureKey = Read-Host '请输入同花顺 API Key' -AsSecureString
    if ($null -eq $secureKey) {
        throw '无法读取 API Key，请在交互式终端中运行脚本。'
    }

    $key = [System.Net.NetworkCredential]::new('', $secureKey).Password.Trim()
    if ([string]::IsNullOrWhiteSpace($key)) {
        Write-Host 'API Key 不能为空。'
        continue
    }

    if ($key -match '[^\x21-\x7E]') {
        Write-Host 'API Key 格式不正确，请从管理页复制完整的 Key。'
        continue
    }

    Write-Host '正在验证 API Key…'
    try {
        $response = Invoke-RestMethod -Uri $probeUrl -Headers @{'X-api-key' = $key} -TimeoutSec 15 -MaximumRedirection 0
    }
    catch {
        $httpResponse = $_.Exception.Response
        if ($null -ne $httpResponse -and [int]$httpResponse.StatusCode -in 401, 403) {
            Write-Host '同花顺拒绝了该 Key，请检查 Key 或接口授权后重新输入。'
            continue
        }
        throw '暂时无法完成同花顺验证。此次未保存，请稍后重试。'
    }

    if ($response.code -in 2001, 2003, 2004) {
        Write-Host '同花顺拒绝了该 Key，请检查 Key 或接口授权后重新输入。'
        continue
    }

    if ($null -ne $response.code -and $response.code -eq 0 -and
        $response.data.item.thscode -contains '002938.SZ') {
        break
    }

    throw '同花顺未返回预期的验证结果。此次未保存，请稍后重试。'
}

[Environment]::SetEnvironmentVariable($name, $key, 'User')
Write-Host '[配置成功] 同花顺 API Key 已通过验证并保存。请打开新终端后运行项目。'
