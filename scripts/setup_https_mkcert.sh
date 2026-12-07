#!/usr/bin/env bash
# 使用 mkcert 一键签发内网 HTTPS 证书到共同上级根目录 ../certs/（如 /home/user/qinling/certs/），
# 签发一份即可被 fes/scada/pas/samp/formula 全部 HTTPS 服务零参数自动共享，且不污染各 Git 仓库。
# 用法：
#   bash scripts/setup_https_mkcert.sh 198.120.0.200
#   bash scripts/setup_https_mkcert.sh 198.120.0.200 "" /指定共享目录/certs
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SHARED_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

TARGET_IP="${1:-198.120.0.200}"
EXTRA_HOST="${2:-}"
OUT_DIR="${3:-${SHARED_ROOT}/certs}"

if ! command -v mkcert >/dev/null 2>&1; then
  echo "未检测到 mkcert，请先安装："
  echo "  Ubuntu/Debian: sudo apt install -y libnss3-tools && curl -JLO 'https://dl.filippo.io/mkcert/latest?for=linux/amd64' && chmod +x mkcert-v*-linux-amd64 && sudo mv mkcert-v*-linux-amd64 /usr/local/bin/mkcert"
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
echo "HTTPS 根目录共享证书已生成（全套服务零参数自动共享）："
echo "  证书：$(realpath "${CERT_FILE}")"
echo "  私钥：$(realpath "${KEY_FILE}")"
echo "  根CA：${CAROOT}/rootCA.pem"
echo ""
echo "1. 服务端直接用原命令零参数启动即可自动走 HTTPS："
echo "   python3 -m scdfe_s.web.server"
echo "   python3 -m scdfe_c.web.server"
echo "   python3 -m scdfe_d.web.server"
echo "   python3 -m scada_portal.server"
echo "   python3 -m pas.webapp"
echo "   python3 -m samp"
echo "   python3 -m formula"
echo "   （如需某服务临时走明文 HTTP，加 --http 即可）"
echo ""
echo "2. 客户端 Windows 电脑导入根证书（仅需一次）："
echo "   将 ${CAROOT}/rootCA.pem 复制到客户端，改名为 rootCA.crt 后双击 ->"
echo "   安装证书 -> 本地计算机 -> 放入「受信任的根证书颁发机构」，重启浏览器即可。"
echo "============================================================"
