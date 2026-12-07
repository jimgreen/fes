<#
.SYNOPSIS
  使用 mkcert 一键签发内网 HTTPS 证书，供 fes/scada/rtdb/pas/samp/formula 全部 Web 服务共用。
.EXAMPLE
  .\scripts\setup_https_mkcert.ps1 -TargetIp 198.120.0.200
#>
param(
  [string]$TargetIp = "198.120.0.200",
  [string]$ExtraHost = "",
  [string]$OutDir = ".\certs"
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command mkcert -ErrorAction SilentlyContinue)) {
  Write-Error "未检测到 mkcert，请先执行：winget install FiloSottile.mkcert （或 choco install mkcert）"
  exit 1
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
Write-Host "HTTPS 证书已生成："
Write-Host "  证书：$certFile"
Write-Host "  私钥：$keyFile"
Write-Host "  根CA：$caRoot\rootCA.pem"
Write-Host ""
Write-Host "1. 服务端启用方式（环境变量全模块通用，或单服务 --ssl-cert / --ssl-key）："
Write-Host "   `$env:SCADA_SSL_CERT = '$certFile'"
Write-Host "   `$env:SCADA_SSL_KEY  = '$keyFile'"
Write-Host ""
Write-Host "2. 其他客户端电脑信任（仅需一次）："
Write-Host "   复制 $caRoot\rootCA.pem 为 rootCA.crt，以管理员执行："
Write-Host "   certutil -addstore -f Root rootCA.crt"
Write-Host "============================================================"
