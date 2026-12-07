<#
.SYNOPSIS
  使用 mkcert 一键签发内网 HTTPS 证书到共同上级根目录 ..\certs\，供 fes/scada/pas/samp/formula 全部服务零参数自动共享。
.EXAMPLE
  .\scripts\setup_https_mkcert.ps1 -TargetIp 198.120.0.200
#>
param(
  [string]$TargetIp = "198.120.0.200",
  [string]$ExtraHost = "",
  [string]$OutDir = ""
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command mkcert -ErrorAction SilentlyContinue)) {
  Write-Error "未检测到 mkcert，请先执行：winget install FiloSottile.mkcert （或 choco install mkcert）"
  exit 1
}

if (-not $OutDir) {
  $sharedRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
  $OutDir = Join-Path $sharedRoot "certs"
}

New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
mkcert -install

$certFile = Join-Path (Resolve-Path $OutDir) "server.pem"
$keyFile  = Join-Path (Resolve-Path $OutDir) "server-key.pem"

$hosts = @($TargetIp, "localhost", "127.0.0.1", "::1")
if ($ExtraHost) { $hosts += $ExtraHost }

mkcert -cert-file $certFile -key-file $keyFile @hosts

$caRoot = (& mkcert -CAROOT).Trim()
Write-Host ""
Write-Host "============================================================"
Write-Host "HTTPS 根目录共享证书已生成（全套服务零参数自动共享）："
Write-Host "  证书：$certFile"
Write-Host "  私钥：$keyFile"
Write-Host "  根CA：$caRoot\rootCA.pem"
Write-Host ""
Write-Host "1. 服务端直接用原命令零参数启动即可自动走 HTTPS（如需明文加 --http）："
Write-Host "   python -m scdfe_s.web.server"
Write-Host ""
Write-Host "2. 其他客户端电脑信任（仅需一次）："
Write-Host "   复制 $caRoot\rootCA.pem 为 rootCA.crt，以管理员执行："
Write-Host "   certutil -addstore -f Root rootCA.crt"
Write-Host "============================================================"
