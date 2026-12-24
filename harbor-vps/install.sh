#!/bin/sh
# Harbor VPS one-click install: Mihomo core + sing-box front (per-country DNS)
# + Caddy edge + refresh, as systemd services under /opt/harbor.
# Does not touch other services on the machine and does not change the firewall.
set -eu

DOMAIN=""
COUNTRIES="JP,KR,US,CA,VN,TH,MX,AR,AE,EC,HU,UA,RU"
SWAP=1
DRY_RUN=0
NO_START=0
PREFIX=/opt/harbor

usage() {
  cat <<'EOF'
用法：./install.sh --domain sub.example.com [选项]
  --domain 域名      必填：已解析到本机的域名（A 记录指向本机，80/443 已放行）
  --countries 列表   可选：逗号分隔国家代码，默认 13 国全开
                     JP,KR,US,CA,VN,TH,MX,AR,AE,EC,HU,UA,RU
  --swap 1|0         可选：是否加 1G swap 并设 vm.swappiness=100，默认 1（加）
  --no-start         可选：只安装不启动
  --dry-run          可选：只生成配置到 --prefix 目录并打印计划，不装系统
  --prefix 路径      可选：安装目录，默认 /opt/harbor（dry-run 时可指临时目录）
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --domain) DOMAIN=$2; shift 2 ;;
    --countries) COUNTRIES=$2; shift 2 ;;
    --swap) SWAP=$2; shift 2 ;;
    --prefix) PREFIX=$2; shift 2 ;;
    --no-start) NO_START=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数：$1" >&2; usage >&2; exit 1 ;;
  esac
done

SRC=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO=$(dirname "$SRC")

# Reuse existing identity on reinstall so subscription links stay valid.
UUID=""
TOKEN=""
if [ -f "$PREFIX/harbor.env" ]; then
  # shellcheck disable=SC1091
  . "$PREFIX/harbor.env"
  UUID=${HARBOR_UUID:-}
  TOKEN=${HARBOR_FEED_TOKEN:-}
  [ -n "$DOMAIN" ] || DOMAIN=${HARBOR_DOMAIN:-}
fi
[ -n "$DOMAIN" ] || { echo "缺少 --domain（域名：填已解析到本机的域名，例如 sub.example.com）" >&2; exit 1; }
case "$DOMAIN" in
  *[!a-zA-Z0-9.-]*|.*|*.) echo "域名格式不对：$DOMAIN" >&2; exit 1 ;;
esac

gen_uuid() {
  if [ -r /proc/sys/kernel/random/uuid ]; then
    cat /proc/sys/kernel/random/uuid
  else
    python3 -c 'import uuid; print(uuid.uuid4())'
  fi
}
gen_token() {
  python3 -c 'import secrets; print(secrets.token_urlsafe(24))'
}
[ -n "$UUID" ] || UUID=$(gen_uuid)
[ -n "$TOKEN" ] || TOKEN=$(gen_token)

if [ "$DRY_RUN" = 1 ]; then
  mkdir -p "$PREFIX"
  python3 "$SRC/scripts/gen_config.py" --domain "$DOMAIN" --uuid "$UUID" \
    --token "$TOKEN" --countries "$COUNTRIES" --out-dir "$PREFIX" --prefix /opt/harbor
  echo "dry-run 完成：配置已生成到 $PREFIX（未下载二进制、未装 systemd、未改 swap）"
  echo "订阅链接：https://$DOMAIN/feed-$TOKEN"
  exit 0
fi

[ "$(id -u)" = 0 ] || { echo "请用 root 运行" >&2; exit 1; }
command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ] || {
  echo "本机没有 systemd，无法按此方式部署，请换带 systemd 的系统" >&2; exit 1; }

ARCH=$(uname -m)
case "$ARCH" in
  x86_64|amd64) GOARCH=amd64 ;;
  aarch64|arm64) GOARCH=arm64 ;;
  *) echo "不支持的架构：$ARCH（只支持 amd64/arm64）" >&2; exit 1 ;;
esac

DISTRO=unknown
if [ -r /etc/os-release ]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  DISTRO=${ID:-unknown}
fi
case "$DISTRO" in
  debian|ubuntu|rhel|centos|fedora|rocky|almalinux) ;;
  *) echo "警告：未在 $DISTRO 上验证过，继续尝试（需要 systemd 与 glibc 基础环境）" >&2 ;;
esac

# Dependencies: curl tar gzip python3 unzip; install when missing.
need=""
for c in curl tar gzip python3 unzip; do
  command -v "$c" >/dev/null 2>&1 || need="$need $c"
done
if [ -n "$need" ]; then
  echo "缺少依赖：$need，尝试自动安装"
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y curl tar gzip python3 unzip ca-certificates
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y curl tar gzip python3 unzip ca-certificates
  elif command -v yum >/dev/null 2>&1; then
    yum install -y curl tar gzip python3 unzip ca-certificates
  else
    echo "无法自动安装，请手动安装后重跑：$need" >&2; exit 1
  fi
fi

# Port check: 80/443 must be free (or already ours on reinstall).
for p in 80 443; do
  if python3 -c "import socket,sys; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); sys.exit(0 if s.connect_ex(('127.0.0.1',$p))!=0 else 1)"; then
    :
  elif systemctl is-active --quiet harbor-edge 2>/dev/null; then
    echo "端口 $p 已被现有 harbor-edge 占用（重装），继续"
  else
    echo "端口 $p 已被其它服务占用，请先释放（本脚本不会停其它服务）" >&2; exit 1
  fi
done

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | cut -d' ' -f1
  else openssl dgst -sha256 "$1" | sed 's/.*= //'; fi
}

fetch() { # url sha256 outfile
  echo "下载 $1"
  curl -fsSL --retry 3 -o "$3" "$1"
  got=$(sha256_of "$3")
  [ "$got" = "$2" ] || { echo "SHA256 校验失败：$3（期望 $2，实际 $got），已中止" >&2; exit 1; }
}

# Pinned versions + SHA256. The front sing-box is our own fork build,
# distributed as a bare binary in the node-backend release (v0.1.22);
# the other components are official upstream release assets.
case "$GOARCH" in
  amd64)
    MIHOMO_URL=https://github.com/MetaCubeX/mihomo/releases/download/v1.19.35/mihomo-linux-amd64-compatible-v1.19.35.gz
    MIHOMO_SHA=798912cbd19709af3851cfa774870c60750f6475d78dbf3379b56c68cd81ed6f
    CADDY_URL=https://github.com/caddyserver/caddy/releases/download/v2.11.9/caddy_2.11.9_linux_amd64.tar.gz
    CADDY_SHA=5b8cb7faf8726a2028ad96a66e54e6e81e8f361bc6175e5d22bbd997cc5177fb
    SINGBOX_URL=https://github.com/nbbk/zhexuexi-node-backend/releases/download/v0.1.22/sing-box-1.14.4-with-v2ray-api-amd64
    SINGBOX_SHA=9a58203fa8bb873ac5e33c391834fd899a76adbd82c4c706572dec037b2e34a0
    XRAY_URL=https://github.com/XTLS/Xray-core/releases/download/v26.11.9/Xray-linux-64.zip
    XRAY_SHA=b651f7e1d9966ee2c1b1ee1bf8b52c72771824d3065dce96bbc8bcc19ed95f82
    GO_SHA=5901c52b7a78002aeff14a21f93e0f064f74ce1360fce51c6ee68cd471216a17
    ;;
  arm64)
    MIHOMO_URL=https://github.com/MetaCubeX/mihomo/releases/download/v1.19.35/mihomo-linux-arm64-v1.19.35.gz
    MIHOMO_SHA=c905e5b269be631c0b0335ea23e26693d168f01ffc6bedcd818f6e7fa86fcf94
    CADDY_URL=https://github.com/caddyserver/caddy/releases/download/v2.11.9/caddy_2.11.9_linux_arm64.tar.gz
    CADDY_SHA=5e377cff994fc9362a6fcf695c53f226cfca3a3ef85bd3a3687cf252d6310165
    SINGBOX_URL=https://github.com/nbbk/zhexuexi-node-backend/releases/download/v0.1.22/sing-box-1.14.4-with-v2ray-api-arm64
    SINGBOX_SHA=da490bfd8bd4613489c00436b5d3b6c5dae65af4ba063be3b2f661376cce6838
    XRAY_URL=https://github.com/XTLS/Xray-core/releases/download/v26.11.9/Xray-linux-arm64-v8a.zip
    XRAY_SHA=64ed6858982a7f5eb85d88b811089063bd4f17561f4c8f44e0f1dc8e6f6430be
    GO_SHA=36e720b2d564980c162a48c7e97da2e407dfcc4239e1e58d98082dfa2486a0c1
    ;;
esac

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$PREFIX/bin" "$PREFIX/lists" "$PREFIX/feed" "$PREFIX/seeds" \
         "$PREFIX/edge-data" "$PREFIX/edge-config" "$PREFIX/scripts"

fetch "$MIHOMO_URL" "$MIHOMO_SHA" "$TMP/mihomo.gz"
gzip -dc "$TMP/mihomo.gz" > "$PREFIX/bin/core"
fetch "$CADDY_URL" "$CADDY_SHA" "$TMP/caddy.tar.gz"
tar -xzf "$TMP/caddy.tar.gz" -C "$TMP" caddy
cp "$TMP/caddy" "$PREFIX/bin/edge"
fetch "$SINGBOX_URL" "$SINGBOX_SHA" "$TMP/front"
cp "$TMP/front" "$PREFIX/bin/front"
fetch "$XRAY_URL" "$XRAY_SHA" "$TMP/xray.zip"
unzip -o -q "$TMP/xray.zip" xray -d "$TMP"
cp "$TMP/xray" "$PREFIX/bin/xray"

# refresh: build from the upstream source in this repo (pinned Go if needed).
if [ ! -f "$REPO/paas-persistent/refresh/main.go" ]; then
  echo "找不到 paas-persistent/refresh 源码，请 clone 整个分支后在仓库内运行 install.sh" >&2
  exit 1
fi
if command -v go >/dev/null 2>&1; then
  GO=go
else
  fetch "https://dl.google.com/go/go1.22.2.linux-$GOARCH.tar.gz" "$GO_SHA" "$TMP/go.tar.gz"
  tar -xzf "$TMP/go.tar.gz" -C "$TMP"
  GO="$TMP/go/bin/go"
fi
(cd "$REPO/paas-persistent/refresh" && CGO_ENABLED=0 "$GO" build -o "$PREFIX/bin/refresh" .)

# Seeds: reuse upstream builder; countries without a gateway get an empty
# provider (refresh fills them later), never another country's exit.
if [ -f "$REPO/paas-persistent/scripts/build_seeds.py" ]; then
  python3 "$REPO/paas-persistent/scripts/build_seeds.py" \
    --countries "$COUNTRIES" --max-per-country 3 --out "$PREFIX/seeds" || \
    echo "警告：种子构建未完全成功，refresh 会在运行后补齐" >&2
fi
for cc in $(echo "$COUNTRIES" | tr ',' ' ' | tr 'A-Z' 'a-z'); do
  [ -f "$PREFIX/seeds/$cc.yaml" ] || printf 'proxies: []\n' > "$PREFIX/seeds/$cc.yaml"
done

# Back up existing configs before regenerating.
STAMP=$(date +%Y%m%d%H%M%S)
for f in core.yaml front.json edge.conf harbor.env; do
  [ -f "$PREFIX/$f" ] && cp -a "$PREFIX/$f" "$PREFIX/$f.bak-$STAMP"
done
python3 "$SRC/scripts/gen_config.py" --domain "$DOMAIN" --uuid "$UUID" \
  --token "$TOKEN" --countries "$COUNTRIES" --out-dir "$PREFIX" --prefix "$PREFIX"
cp "$SRC/scripts/gen_config.py" "$SRC/scripts/maintain.py" "$PREFIX/scripts/"
[ -f "$PREFIX/maintain-state.json" ] || printf '{}\n' > "$PREFIX/maintain-state.json"
cp "$SRC/scripts/prepare.sh" "$PREFIX/bin/prepare.sh"

id harbor >/dev/null 2>&1 || useradd --system --home "$PREFIX" --shell /usr/sbin/nologin harbor 2>/dev/null \
  || useradd --system --home "$PREFIX" --shell /sbin/nologin harbor
chown -R harbor:harbor "$PREFIX"
chmod 750 "$PREFIX"
chmod 600 "$PREFIX/core.yaml" "$PREFIX/front.json" "$PREFIX/edge.conf" \
          "$PREFIX/harbor.env" "$PREFIX/feed/list.txt" "$PREFIX/links.txt" \
          "$PREFIX/maintain-state.json"
chmod 755 "$PREFIX/bin/core" "$PREFIX/bin/front" "$PREFIX/bin/edge" \
          "$PREFIX/bin/refresh" "$PREFIX/bin/xray" "$PREFIX/bin/prepare.sh"

cp "$SRC"/systemd/harbor-core.service "$SRC"/systemd/harbor-front.service \
   "$SRC"/systemd/harbor-edge.service "$SRC"/systemd/harbor-refresh.service \
   "$SRC"/systemd/harbor-maintain.service "$SRC"/systemd/harbor-maintain.timer \
   "$SRC"/systemd/harbor.target /etc/systemd/system/
systemctl daemon-reload
systemctl enable harbor.target harbor-maintain.timer >/dev/null

if [ "$SWAP" = 1 ]; then
  if [ ! -f /swapfile ]; then
    fallocate -l 1G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=1024
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
    swapon /swapfile
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  fi
  printf 'vm.swappiness=100\n' > /etc/sysctl.d/99-harbor-swap.conf
  sysctl -w vm.swappiness=100 >/dev/null
  echo "swap：1G 已启用，vm.swappiness=100（优先换出到虚拟内存）"
fi

if [ "$NO_START" = 0 ]; then
  systemctl restart harbor.target
  systemctl start harbor-maintain.timer
  sleep 3
  systemctl --no-pager is-active harbor-core harbor-front harbor-edge harbor-refresh || true
  curl -fsS -m 15 -o /dev/null "https://$DOMAIN/" \
    && echo "封面页 https://$DOMAIN/ 正常" \
    || echo "警告：封面页暂未通（域名解析/80/443 放行/证书签发需几分钟），稍后查 journalctl -u harbor-edge" >&2
fi

echo "完成。订阅链接：https://$DOMAIN/feed-$TOKEN"
echo "明文节点清单：$PREFIX/links.txt"
echo "维护定时器每天 09:30/14:00/21:00 逐国验真，超时连续 3 次、非住宅/国家不一致连续 2 次才移除，恢复立即加回；首次可手动跑：systemctl start harbor-maintain.service"
