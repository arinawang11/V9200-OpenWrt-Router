#!/bin/sh
# ==============================================================================
# V9200-OpenWrt-Router — One-Stop Host Installer (LMT Quick Start)
# ------------------------------------------------------------------------------
# Run this script on the ZTE V9200 host (typically connected via LMT 192.254.1.16).
# It automatically deploys Docker OpenWrt 24.10.8, 4-port plug-and-play LAN
# (ETH1-ETH4), userspace NAT (ETH5/WAN), GNSS+OCXO NTP, Web UI, faultd, and
# dual-flash cold-boot persistence.
#
# After completion, plug any PC/switch into ETH1/ETH2/ETH3/ETH4 to obtain a
# DHCP address and open http://<LAN_IP> to configure WAN & router settings.
#
# Usage:
#   sh install.sh                          # Interactive wizard (Enter for defaults)
#   sh install.sh --yes                    # Zero-prompt defaults (192.168.10.1, WAN DHCP)
#   sh install.sh --yes --lan-ip 192.168.50.1 --wan-mode static \
#       --wan-ip 203.0.113.10 --wan-gw 203.0.113.1 --admin-pass MyPass1234
# ==============================================================================

set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
CONTAINER=${CONTAINER:-openwrt}
IMG=${IMG:-openwrt:base}
VOL=${VOL:-openwrt-data}
DATA=${DATA:-/var/lib/docker/volumes/openwrt-data/_data}
BK1=${BK1:-/mnt/flash/autotest/openwrt-backup}
BK2=${BK2:-/mnt/flash/autotest/openwrt-backup-b}
AUTOSTART_DST=${AUTOSTART_DST:-/mnt/flash/autotest/autostart.sh}

OPENWRT_VER="24.10.8"
OPENWRT_ROOTFS_URL="https://downloads.openwrt.org/releases/${OPENWRT_VER}/targets/x86/64/openwrt-${OPENWRT_VER}-x86-64-rootfs.tar.gz"

# Defaults (out-of-the-box plug-and-play router)
NON_INTERACTIVE=0
INSTALL_AUTOSTART=1
LAN_IP="192.168.10.1"
WAN_MODE="dhcp"
WAN_IP="203.0.113.10"
WAN_GW="203.0.113.1"
WAN_DNS="223.5.5.5"
WAN_DNS2="119.29.29.29"
ADMIN_PASS=""
CUSTOM_ROOTFS=""

say()  { printf '%s\n' "$*"; }
info() { printf '[install] %s\n' "$*"; }
warn() { printf '[WARN]    %s\n' "$*" >&2; }
die()  { printf '[ERROR]   %s\n' "$*" >&2; exit 1; }

usage() {
    cat <<'EOF'
V9200-OpenWrt-Router One-Stop Installer

Options:
  -y, --yes                 Non-interactive mode (accept defaults / CLI flags)
      --lan-ip IP           LAN gateway IPv4 (default: 192.168.10.1, /24 subnet)
      --wan-mode MODE       WAN mode: dhcp | static (default: dhcp)
      --wan-ip IP           Static WAN IPv4 (used when --wan-mode static)
      --wan-gw IP           Static WAN gateway IPv4 (used when --wan-mode static)
      --wan-dns IP          Primary upstream DNS (default: 223.5.5.5)
      --wan-dns2 IP         Secondary upstream DNS (default: 119.29.29.29)
      --admin-pass PASS     Initial Web UI password for 'admin' (min 8 chars)
      --rootfs FILE         Path to openwrt-*-x86-64-rootfs.tar.gz
      --no-autostart        Skip installing /mnt/flash/autotest/autostart.sh
  -h, --help                Show this help
EOF
}

valid_ipv4() {
    printf '%s' "$1" | awk -F. '
        NF != 4 { exit 1 }
        { for (i = 1; i <= 4; i++)
              if ($i !~ /^[0-9]+$/ || $i < 0 || $i > 255) exit 1 }
        { exit 0 }'
}

# ---- Parse CLI flags ----
while [ $# -gt 0 ]; do
    case "$1" in
        -y|--yes)          NON_INTERACTIVE=1; shift ;;
        --lan-ip)          LAN_IP=$2; shift 2 ;;
        --wan-mode)        WAN_MODE=$2; shift 2 ;;
        --wan-ip)          WAN_IP=$2; shift 2 ;;
        --wan-gw)          WAN_GW=$2; shift 2 ;;
        --wan-dns)         WAN_DNS=$2; shift 2 ;;
        --wan-dns2)        WAN_DNS2=$2; shift 2 ;;
        --admin-pass)      ADMIN_PASS=$2; shift 2 ;;
        --rootfs)          CUSTOM_ROOTFS=$2; shift 2 ;;
        --no-autostart)    INSTALL_AUTOSTART=0; shift ;;
        -h|--help)         usage; exit 0 ;;
        *)                 die "未知参数: $1 (运行 sh install.sh --help 查看用法)" ;;
    esac
done

# ---- 1. Pre-flight checks ----
say "============================================================"
say "  ZTE V9200 -> OpenWrt 软路由一站式部署向导"
say "============================================================"

[ "$(id -u)" -eq 0 ] || die "请以 root 权限运行（例如 sudo sh install.sh）"
[ -d "$SCRIPT_DIR/scripts/host" ] && [ -d "$SCRIPT_DIR/pkg/webui" ] || \
    die "请在仓库根目录运行 install.sh（未找到 scripts/ 与 pkg/）"

for CMD in docker ip nsenter tar; do
    command -v "$CMD" >/dev/null 2>&1 || die "宿主缺少必需工具: $CMD"
done
docker info >/dev/null 2>&1 || die "dockerd 未运行，请等待原厂平台完成启动后再运行"
[ -c /dev/net/tun ] || warn "/dev/net/tun 不存在，用户态 NAT 可能无法创建 tun0"

info "LMT 管理口状态检查（本安装器绝不修改原厂 LMT 192.254.1.16）:"
ip -4 -o addr show dev eth0 2>/dev/null | awk '{print "  " $2 ": " $4}' || true

# ---- 2. Interactive wizard (skipped with --yes) ----
ask() { # $1=prompt $2=default
    _p=$1; _d=$2
    printf '%s [%s]: ' "$_p" "$_d" >&2
    read -r _ans || _ans=""
    [ -n "$_ans" ] && printf '%s' "$_ans" || printf '%s' "$_d"
}

if [ "$NON_INTERACTIVE" = "0" ] && [ -t 0 ]; then
    say ""
    say "--- 基础网络配置（全部支持装完后在浏览器里随时修改，直接回车用默认值）---"
    LAN_IP=$(ask "LAN 网关地址 (/24)" "$LAN_IP")
    WAN_MODE=$(ask "ETH5 (WAN) 接入方式 (dhcp / static)" "$WAN_MODE")
    if [ "$WAN_MODE" = "static" ]; then
        WAN_IP=$(ask "WAN 静态 IPv4" "$WAN_IP")
        WAN_GW=$(ask "WAN 默认网关" "$WAN_GW")
    fi
    WAN_DNS=$(ask "主上游 DNS" "$WAN_DNS")
    if [ -z "$ADMIN_PASS" ]; then
        ADMIN_PASS=$(ask "Web 管理台 admin 初始密码 (至少 8 位)" "v9200admin")
    fi
fi

[ -n "$ADMIN_PASS" ] || ADMIN_PASS="v9200admin"

# Validate parameters
valid_ipv4 "$LAN_IP" || die "无效的 LAN IP: $LAN_IP"
case "$WAN_MODE" in
    dhcp|static) ;;
    *) die "WAN 模式仅支持 dhcp 或 static，收到: $WAN_MODE" ;;
esac
if [ "$WAN_MODE" = "static" ]; then
    valid_ipv4 "$WAN_IP" || die "无效的 WAN IP: $WAN_IP"
    valid_ipv4 "$WAN_GW" || die "无效的 WAN 网关: $WAN_GW"
fi
valid_ipv4 "$WAN_DNS" || die "无效的主 DNS: $WAN_DNS"
if [ -n "$WAN_DNS2" ]; then
    valid_ipv4 "$WAN_DNS2" || die "无效的备 DNS: $WAN_DNS2"
fi
[ "${#ADMIN_PASS}" -ge 8 ] || die "Web 管理台密码至少 8 位"

LAN_NET3=$(printf '%s' "$LAN_IP" | awk -F. '{print $1"."$2"."$3}')
LAN_CIDR="${LAN_NET3}.0/24"
LAN_DHCP_START="${LAN_NET3}.100"
LAN_DHCP_END="${LAN_NET3}.200"
NATD_STATIC=0
[ "$WAN_MODE" = "static" ] && NATD_STATIC=1

# ---- 3. Locate or download OpenWrt rootfs ----
ROOTFS_TAR=""
for CAND in \
    "$CUSTOM_ROOTFS" \
    "$SCRIPT_DIR/bundle/openwrt-${OPENWRT_VER}-x86-64-rootfs.tar.gz" \
    "$SCRIPT_DIR/openwrt-${OPENWRT_VER}-x86-64-rootfs.tar.gz" \
    "$DATA/openwrt-${OPENWRT_VER}-x86-64-rootfs.tar.gz" \
    $(ls "$SCRIPT_DIR"/bundle/openwrt-*-rootfs.tar.gz "$SCRIPT_DIR"/openwrt-*-rootfs.tar.gz "$DATA"/openwrt-*-rootfs.tar.gz 2>/dev/null); do
    [ -n "$CAND" ] && [ -s "$CAND" ] && { ROOTFS_TAR=$CAND; break; }
done

if [ -z "$ROOTFS_TAR" ]; then
    info "本地未发现 OpenWrt rootfs 包，尝试在线拉取官方 ${OPENWRT_VER}..."
    DL_TARGET="/tmp/openwrt-${OPENWRT_VER}-x86-64-rootfs.tar.gz"
    if command -v curl >/dev/null 2>&1; then
        curl -fL --connect-timeout 15 -o "$DL_TARGET" "$OPENWRT_ROOTFS_URL" 2>/dev/null || rm -f "$DL_TARGET"
    elif command -v wget >/dev/null 2>&1; then
        wget -T 15 -O "$DL_TARGET" "$OPENWRT_ROOTFS_URL" 2>/dev/null || rm -f "$DL_TARGET"
    fi
    if [ -s "$DL_TARGET" ]; then
        ROOTFS_TAR=$DL_TARGET
        info "已下载: $ROOTFS_TAR"
    else
        die "无法获取 OpenWrt rootfs（LMT 离线环境属正常）。\n请在有网的电脑上先运行: sh scripts/host/prepare-bundle.sh\n再把生成的 v9200-offline-bundle.tar.gz 传到本机解压运行，或用 --rootfs 指定本地路径。"
    fi
else
    info "使用 OpenWrt rootfs: $ROOTFS_TAR"
fi

# ---- 4. Create persistent volume & backup existing /etc if upgrading ----
docker volume create "$VOL" >/dev/null 2>&1 || true
mkdir -p "$DATA/bin" "$DATA/etc" "$DATA/pkg" "$DATA/logs" "$DATA/run" "$DATA/ti"

if [ -d "$DATA/etc" ] && [ "$(ls -A "$DATA/etc" 2>/dev/null | wc -l)" -gt 0 ]; then
    ETC_BAK="/tmp/v9200-etc-backup-$(date +%Y%m%d-%H%M%S)"
    cp -a "$DATA/etc" "$ETC_BAK" 2>/dev/null && info "已备份既有配置到 $ETC_BAK"
fi

# Copy rootfs into persistent volume for watchdog cold-boot self-healing
ROOTFS_BASE=$(basename "$ROOTFS_TAR")
if [ "$ROOTFS_TAR" != "$DATA/$ROOTFS_BASE" ]; then
    cp -f "$ROOTFS_TAR" "$DATA/$ROOTFS_BASE"
fi

# ---- 5. Install scripts, packages, and optional offline binaries ----
info "部署脚本与功能包到 $DATA ..."
for SUB in host container time monitoring security; do
    [ -d "$SCRIPT_DIR/scripts/$SUB" ] || continue
    cp -f "$SCRIPT_DIR/scripts/$SUB/"* "$DATA/bin/"
done
chmod +x "$DATA/bin/"*.sh "$DATA/bin/"*.py "$DATA/bin/faultctl" 2>/dev/null || true
cp -f "$SCRIPT_DIR/scripts/host/autostart.sh" "$DATA/autostart.sh"
chmod +x "$DATA/autostart.sh"

for P in hwm-power gnss-status webui; do
    rm -rf "${DATA:?}/pkg/$P"
    cp -a "$SCRIPT_DIR/pkg/$P" "$DATA/pkg/$P"
done
chmod 755 "$DATA/pkg/webui/www/api/"* 2>/dev/null || true

# Optional iproute2 (ip-full for bridge_slave isolated=on) & uloop.so from bundle (.ipk or pre-extracted)
if [ -d "$SCRIPT_DIR/bundle/ipks" ]; then
    _IPK_TMP="/tmp/v9200-ipk-unpack.$$"
    rm -rf "$_IPK_TMP"
    mkdir -p "$_IPK_TMP/ip" "$_IPK_TMP/ul"
    for _ipk in "$SCRIPT_DIR"/bundle/ipks/*.ipk; do
        [ -f "$_ipk" ] || continue
        _one="$_IPK_TMP/one"
        rm -rf "$_one" && mkdir -p "$_one"
        tar -xzf "$_ipk" -C "$_one" 2>/dev/null || continue
        [ -f "$_one/data.tar.gz" ] || continue
        case "$(basename "$_ipk")" in
            ucode-mod-uloop*) tar -xzf "$_one/data.tar.gz" -C "$_IPK_TMP/ul" 2>/dev/null || true ;;
            *)                tar -xzf "$_one/data.tar.gz" -C "$_IPK_TMP/ip" 2>/dev/null || true ;;
        esac
    done
    _IP_BIN=$(find "$_IPK_TMP/ip" -type f \( -name 'ip-full' -o -name 'ip' \) 2>/dev/null | head -1)
    if [ -n "$_IP_BIN" ]; then
        rm -rf "$DATA/pkg/iproute2"
        mkdir -p "$DATA/pkg/iproute2/lib"
        cp -f "$_IP_BIN" "$DATA/pkg/iproute2/ip-full"
        chmod +x "$DATA/pkg/iproute2/ip-full"
        for _so in $(find "$_IPK_TMP/ip" \( -type f -o -type l \) -name '*.so*' 2>/dev/null); do
            cp -P "$_so" "$DATA/pkg/iproute2/lib/" 2>/dev/null || true
        done
        info "已从 bundle/ipks 安装 iproute2 (ip-full + 共享库)，ETH1-ETH4 将自动启用 bridge_slave isolated=on"
    fi
    _UL_SO=$(find "$_IPK_TMP/ul" -type f -name 'uloop.so' 2>/dev/null | head -1)
    if [ -n "$_UL_SO" ]; then
        mkdir -p "$DATA/pkg/ucode-mod-uloop"
        cp -f "$_UL_SO" "$DATA/pkg/ucode-mod-uloop/uloop.so"
        info "已从 bundle/ipks 安装 ucode-mod-uloop/uloop.so"
    fi
    rm -rf "$_IPK_TMP"
fi

if [ -x "$SCRIPT_DIR/bundle/iproute2/ip-full" ]; then
    rm -rf "$DATA/pkg/iproute2"
    cp -a "$SCRIPT_DIR/bundle/iproute2" "$DATA/pkg/iproute2"
    chmod +x "$DATA/pkg/iproute2/ip-full"
    info "已安装 iproute2 (ip-full)，ETH1-ETH4 将自动启用 bridge_slave isolated=on"
elif [ ! -x "$DATA/pkg/iproute2/ip-full" ]; then
    warn "未检测到 iproute2/ip-full：单接 ETH1 可正常使用，但同时插 ETH2-ETH4 前建议用 prepare-bundle.sh 补齐 ip-full 以开启软桥端口隔离"
fi

if [ -f "$SCRIPT_DIR/bundle/ucode-mod-uloop/uloop.so" ]; then
    mkdir -p "$DATA/pkg/ucode-mod-uloop"
    cp -f "$SCRIPT_DIR/bundle/ucode-mod-uloop/uloop.so" "$DATA/pkg/ucode-mod-uloop/uloop.so"
    info "已安装 ucode-mod-uloop/uloop.so"
fi

if [ -f "$SCRIPT_DIR/configs/network.uci.example" ] && [ ! -f "$DATA/network" ]; then
    cp -f "$SCRIPT_DIR/configs/network.uci.example" "$DATA/network"
fi

# ---- 6. Generate v9200.env, dnsmasq-lan.conf, webui.pass, placeholders ----
NAT_IMPL="py"
[ -x "$DATA/bin/natd" ] && NAT_IMPL="natd"

cat > "$DATA/etc/v9200.env" <<EOF
# Generated by V9200-OpenWrt-Router install.sh on $(date '+%F %T')
CONTAINER=$CONTAINER
DATA=$DATA
LOG_DIR=$DATA/logs
NAT_TZ=CST-8

# WAN (ETH5 = eth16 -> macvlan wan100 on vendor native VLAN 100)
WAN_IF=wan100
WAN_PARENT=eth16
WAN_TYPE=macvlan
WAN_IP=$WAN_IP
WAN_GW=$WAN_GW
WAN_DNS=$WAN_DNS
WAN_PREFIX=32
WAN_MAC=02:00:00:00:21:11
NATD_STATIC=$NATD_STATIC

# LAN (ETH1-ETH4 bridged on br-lan with isolated=on)
LAN_CIDR=$LAN_CIDR
LAN_IP=$LAN_IP
LAN_DHCP_START=$LAN_DHCP_START
LAN_DHCP_END=$LAN_DHCP_END

# Host <-> Container veth & LMT
VETH_HOST=192.168.99.1
VETH_CONT=192.168.99.2
LMT_IP=192.254.1.16
LMT_MACVLAN=192.254.1.17

# NAT implementation (auto-selected: natd if present, else built-in nat.py)
NAT_IMPL=$NAT_IMPL
NAT_MTU=1500

# Optional Core Switch (create $DATA/etc/switch.cred to enable)
SWITCH_HOST=${LAN_NET3}.2
SWITCH_PORT=23
SWITCH_UPLINK=Te1/0/1

WATCHDOG_INTERVAL=15
SETTLE_SECONDS=120
EOF

cat > "$DATA/etc/dnsmasq-lan.conf" <<EOF
# Generated by V9200-OpenWrt-Router install.sh
interface=br-lan
interface=mv-ow
bind-interfaces

no-resolv
no-poll
server=$WAN_DNS
$( [ -n "$WAN_DNS2" ] && printf 'server=%s\n' "$WAN_DNS2" )
dns-forward-max=5000
cache-size=10000

domain=internal
local=/internal/
local-ttl=3600
no-ident
host-record=router.internal,$LAN_IP
host-record=localhost.internal,127.0.0.1

stop-dns-rebind
rebind-localhost-ok

dhcp-authoritative
dhcp-fqdn
dhcp-range=interface:br-lan,$LAN_DHCP_START,$LAN_DHCP_END,255.255.255.0,86400
dhcp-option=6,0.0.0.0
dhcp-option=interface:br-lan,42,$LAN_IP
dhcp-hostsfile=/data/etc/dhcp-hosts.conf

dhcp-leasefile=/data/etc/dnsmasq.leases
dhcp-lease-max=300
pid-file=/var/run/dnsmasq.pid
log-dhcp
log-facility=/data/logs/dnsmasq.log
EOF

# Create initial empty tables if absent (preserve existing entries on upgrade)
for F in arp-static.conf dhcp-hosts.conf nat-forward.conf; do
    [ -f "$DATA/etc/$F" ] || : > "$DATA/etc/$F"
done

# Generate salted SHA-256 Web UI password file (compatible with pkg/webui/www/api/login)
if [ ! -s "$DATA/etc/webui.pass" ] || [ "$NON_INTERACTIVE" = "0" ] || [ "$ADMIN_PASS" != "v9200admin" ]; then
    gen_web_pass() {
        if command -v python2 >/dev/null 2>&1; then
            python2 -c 'import hashlib, os, sys; s = os.urandom(8).encode("hex"); h = hashlib.sha256(s + sys.argv[1]).hexdigest(); sys.stdout.write("%s %s\n" % (s, h))' "$1"
        elif command -v python3 >/dev/null 2>&1; then
            python3 -c 'import hashlib, os, sys; s = os.urandom(8).hex(); h = hashlib.sha256((s + sys.argv[1]).encode()).hexdigest(); sys.stdout.write(f"{s} {h}\n")' "$1"
        else
            _s=$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c1-16)
            _h=$(printf '%s' "${_s}$1" | sha256sum | awk '{print $1}')
            printf '%s %s\n' "$_s" "$_h"
        fi
    }
    gen_web_pass "$ADMIN_PASS" > "$DATA/etc/webui.pass.tmp" && chmod 600 "$DATA/etc/webui.pass.tmp"
    mv -f "$DATA/etc/webui.pass.tmp" "$DATA/etc/webui.pass"
    info "Web 管理台密码文件已写入 ($DATA/etc/webui.pass, 600)"
fi

# Pre-seed timezone file for early boot (prevents static natd UTC lock)
if [ ! -f "$DATA/etc/defaultzone.cst" ]; then
    for TZ_CAND in /zone/usr/share/zoneinfo/defaultzone /usr/share/zoneinfo/Asia/Shanghai /etc/localtime; do
        if [ -f "$TZ_CAND" ]; then
            cp -f "$TZ_CAND" "$DATA/etc/defaultzone.cst" 2>/dev/null && break
        fi
    done
fi

# Preserve existing host SSH authorized_keys if present
if [ ! -s "$DATA/etc/authorized_keys" ]; then
    for AK in /home/itran/.ssh/authorized_keys /root/.ssh/authorized_keys; do
        if [ -s "$AK" ]; then
            cp -f "$AK" "$DATA/etc/authorized_keys" && chmod 600 "$DATA/etc/authorized_keys"
            info "已同步宿主 SSH 公钥到 $DATA/etc/authorized_keys"
            break
        fi
    done
fi

# ---- 7. Import OpenWrt image & start container ----
if ! docker image inspect "$IMG" >/dev/null 2>&1; then
    info "导入 OpenWrt Docker 镜像 ($IMG)..."
    docker import "$DATA/$ROOTFS_BASE" "$IMG" >/dev/null || die "docker import 失败"
else
    info "镜像 $IMG 已存在，跳过导入"
fi

if docker inspect "$CONTAINER" >/dev/null 2>&1; then
    if [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" != "true" ]; then
        info "启动既有容器 $CONTAINER..."
        docker start "$CONTAINER" >/dev/null || die "docker start 失败"
    else
        info "容器 $CONTAINER 已在运行"
    fi
else
    info "创建并启动容器 $CONTAINER (--network none)..."
    docker run -d --name "$CONTAINER" --network none \
        --cap-add NET_ADMIN --cap-add NET_RAW \
        --sysctl net.ipv4.conf.default.proxy_arp=1 \
        --restart no -v "$VOL:/data" "$IMG" sleep infinity >/dev/null \
        || die "docker run 失败"
fi
sleep 2

# ---- 8. Wire networking, startup services, ASIC panel ports, and NAT ----
info "1/4 建立宿主↔容器网络通道与性能调优 (setup-host.sh)..."
sh "$DATA/bin/setup-host.sh" "$CONTAINER" || warn "setup-host.sh 返回非零（请稍后检查日志）"

info "2/4 初始化 OpenWrt 容器服务与自研 Web UI (startup.sh)..."
docker exec "$CONTAINER" sh /data/bin/startup.sh || warn "startup.sh 返回非零"

info "3/4 配置前面板 ETH1-ETH4 即插即用 LAN 与 ETH5 WAN 隔离 (panel-port.sh)..."
sh "$DATA/bin/panel-port.sh" || warn "panel-port.sh 返回非零（若无 HWM.EXE 可忽略）"

info "4/4 拉起用户态 NAT (nat-up.sh, impl=$NAT_IMPL, mode=$WAN_MODE)..."
sh "$DATA/bin/nat-up.sh" || warn "nat-up.sh 返回非零（未插 WAN 线时 watchdog 会每 15s 自动重试）"

# ---- 9. Mirror to dual Flash backups & install autostart ----
if [ -d /mnt/flash ] && [ -w /mnt/flash ]; then
    info "同步持久卷到双份 Flash 备份 ($BK1 & $BK2)..."
    mkdir -p "$BK1" "$BK2"
    cp -a "$DATA/." "$BK1/" 2>/dev/null || warn "备份到 $BK1 失败"
    cp -a "$DATA/." "$BK2/" 2>/dev/null || warn "备份到 $BK2 失败"
    if [ "$INSTALL_AUTOSTART" = "1" ]; then
        mkdir -p "$(dirname "$AUTOSTART_DST")"
        cp -f "$DATA/autostart.sh" "$AUTOSTART_DST"
        chmod +x "$AUTOSTART_DST"
        info "开机自启已安装: $AUTOSTART_DST"
    fi
else
    warn "/mnt/flash 不可写，跳过双 Flash 备份与开机自启安装"
fi

# Start watchdog daemon cleanly in background
if ! [ -f /var/run/openwrt-watchdog.pid ] || ! kill -0 "$(cat /var/run/openwrt-watchdog.pid 2>/dev/null)" 2>/dev/null; then
    nohup sh "$DATA/bin/watchdog.sh" >/dev/null 2>&1 &
    info "后台守护 watchdog.sh 已拉起 (pid $!)"
fi

# ---- 10. Quick readiness check & Out-of-the-Box Router Card ----
sleep 2
WEB_OK="FAIL"
docker exec "$CONTAINER" wget -q -O /dev/null "http://${LAN_IP}/login.html" 2>/dev/null && WEB_OK="OK"
DHCP_OK="FAIL"
docker exec "$CONTAINER" sh -c 'pidof dnsmasq >/dev/null 2>&1' && DHCP_OK="OK"

say ""
say "============================================================"
say "  V9200 OpenWrt 软路由一站式部署完成！"
say "============================================================"
say "  Web 管理台检查 : $WEB_OK   |   DHCP/DNS 检查 : $DHCP_OK"
say "  NAT 引擎       : $NAT_IMPL  |   WAN 模式      : $WAN_MODE"
say "------------------------------------------------------------"
say "  现在可以像普通路由器一样直接使用了："
say "  1. 将电脑或交换机插入前面板任意 LAN 口 (ETH1 / ETH2 / ETH3 / ETH4)"
say "  2. 网卡设为自动获取 IP (将分到 ${LAN_DHCP_START}-${LAN_DHCP_END})"
say "  3. 浏览器打开  : http://${LAN_IP}  (或 https://${LAN_IP})"
say "  4. 登录账号    : admin"
say "     初始密码    : ${ADMIN_PASS}  (首次登录后请到 System 页修改)"
say "  5. 将上游网线插入 ETH5 (WAN)，在网页 Network 页切换 DHCP / 静态 IP"
say "  6. 应急退路    : LMT 口 192.254.1.16 保持原厂配置未改动"
say "------------------------------------------------------------"
say "  冷重启验收命令 : sh $DATA/bin/verify_boot.sh"
say "============================================================"
