#!/usr/bin/env bash
# 使用 mkcert 一键签发内网多 IP / 主机名 HTTPS 证书，供 fes/scada/rtdb/pas/samp/formula 全部 Web 服务共用。
# 用法示例：
#   bash scripts/setup_https_mkcert.sh 198.120.0.200
#   bash scripts/setup_https_mkcert.sh 198.120.0.200 scada.local ./certs
set -euo pipefail

TARGET_IP="${1:-198.120.0.200}"
EXTRA_HOST="${2:-}"
OUT_DIR="${3:-./certs}"

if ! command -v mkcert >/dev/null 2>&1; then
  echo "未检测到 mkcert，请先安装："
  echo "  Ubuntu/Debian: sudo apt install -y libnss3-tools && curl -JLO 'https://dl.filippo.io/mkcert/latest?for=linux/amd64' && chmod +x mkcert-v*-linux-amd64 && sudo mv mkcert-v*-linux-amd64 /usr/local/bin/mkcert"
  echo "  或参考：https://github.com/FiloSottile/mkcert"
  exit 1
fi

mkdir -p "${OUT_DIR}"
mkcert -install

CERT_FILE="${OUT_DIR}/server.pem"
KEY_FILE="${OUT_DIR}/server-key.pem"

HOSTS=("${TARGET_IP}" "localhost" "127.0.0.1" "::1")
if [[ -n "${EXTRA_HOST}" ]]; then
  HOSTS+=("${EXTRA_HOST}")
fi

mkcert -cert-file "${CERT_FILE}" -key-file "${KEY_FILE}" "${HOSTS[@]}"

CAROOT="$(mkcert -CAROOT)"
echo ""
echo "============================================================"
echo "HTTPS 证书已生成："
echo "  证书：$(realpath "${CERT_FILE}")"
echo "  私钥：$(realpath "${KEY_FILE}")"
echo "  根CA：${CAROOT}/rootCA.pem"
echo ""
echo "1. 服务端一键启用（设置环境变量后全部模块自动走 HTTPS）："
echo "   export SCADA_SSL_CERT=\"$(realpath "${CERT_FILE}")\""
echo "   export SCADA_SSL_KEY=\"$(realpath "${KEY_FILE}")\""
echo "   # 或单服务传参：--ssl-cert \"${CERT_FILE}\" --ssl-key \"${KEY_FILE}\""
echo ""
echo "2. 客户端 Windows 电脑导入根证书（仅需导入一次，Chrome/Edge 即完全信任）："
echo "   将 ${CAROOT}/rootCA.pem 复制到客户端，改名为 rootCA.crt 后双击 ->"
echo "   安装证书 -> 本地计算机 -> 放入「受信任的根证书颁发机构」，重启浏览器即可。"
echo "============================================================"
