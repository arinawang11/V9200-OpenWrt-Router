#!/bin/sh
# ==============================================================================
# prepare-bundle.sh — Run on your Internet-connected PC/Mac/Linux (or Git Bash)
# ------------------------------------------------------------------------------
# Downloads the official OpenWrt 24.10.8 x86/64 rootfs plus minimal required
# packages (ip-full + libbpf/libelf for bridge_slave isolated=on, and
# ucode-mod-uloop for system-stub.uc), packs everything with this repo into
# a single ~6 MB offline bundle, and optionally deploys it straight to a
# V9200 connected via LMT (192.254.1.16).
#
# Usage:
#   # 1) Build offline bundle only:
#   sh scripts/host/prepare-bundle.sh
#
#   # 2) Build AND one-command deploy to V9200 over LMT:
#   sh scripts/host/prepare-bundle.sh --deploy root@192.254.1.16 -- --yes
#   sh scripts/host/prepare-bundle.sh --deploy itran@192.254.1.16 -- --yes --lan-ip 192.168.10.1
# ==============================================================================

set -eu

REPO_DIR=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
OPENWRT_VER="24.10.8"
BASE_URL="https://downloads.openwrt.org/releases/${OPENWRT_VER}"
ROOTFS_URL="${BASE_URL}/targets/x86/64/openwrt-${OPENWRT_VER}-x86-64-rootfs.tar.gz"
PKG_BASE_URL="${BASE_URL}/packages/x86_64/base"
BUNDLE_OUT="${REPO_DIR}/v9200-offline-bundle.tar.gz"

DEPLOY_TARGET=""
INSTALL_ARGS=""

say()  { printf '%s\n' "$*"; }
info() { printf '[bundle] %s\n' "$*"; }
die()  { printf '[ERROR]  %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --deploy) DEPLOY_TARGET=$2; shift 2 ;;
        --out)    BUNDLE_OUT=$2; shift 2 ;;
        --)       shift; INSTALL_ARGS="$*"; break ;;
        -h|--help)
            sed -n '2,18p' "$0"
            exit 0
            ;;
        *) die "未知参数: $1" ;;
    esac
done

fetch() { # $1=url $2=dest
    if command -v curl >/dev/null 2>&1; then
        curl -fL --retry 3 --connect-timeout 15 -o "$2" "$1"
    elif command -v wget >/dev/null 2>&1; then
        wget -T 15 -O "$2" "$1"
    else
        die "需要 curl 或 wget 来下载 OpenWrt 官方文件"
    fi
}

WORK=$(mktemp -d 2>/dev/null || mktemp -d -t v9200bundle)
trap 'rm -rf "$WORK"' EXIT

STAGE="$WORK/v9200-openwrt-router"
mkdir -p "$STAGE/bundle/ipks"

info "1/4 复制仓库文件..."
tar -cf - -C "$REPO_DIR" \
    --exclude='.git' \
    --exclude='v9200-offline-bundle.tar.gz' \
    . | tar -xf - -C "$STAGE"

info "2/4 下载官方 OpenWrt ${OPENWRT_VER} x86/64 rootfs (~4.6 MB)..."
fetch "$ROOTFS_URL" "$STAGE/bundle/openwrt-${OPENWRT_VER}-x86-64-rootfs.tar.gz"

info "3/4 拉取官方 ip-full / libbpf1 / libelf1 / libmnl0 / zlib / ucode-mod-uloop (.ipk 原包，由 V9200 Linux 端原生解包保留符号链接)..."
fetch "${PKG_BASE_URL}/Packages.gz" "$WORK/Packages.gz"
gzip -dc "$WORK/Packages.gz" > "$WORK/Packages"

pkg_filename() {
    awk -v p="$1" '
        $0 == "Package: " p { hit=1; next }
        hit && /^Filename: / { print $2; exit }
        /^$/ { hit=0 }
    ' "$WORK/Packages"
}

download_ipk() { # $1=pkg_name [$2=optional]
    _fn=$(pkg_filename "$1")
    if [ -z "$_fn" ]; then
        [ "${2:-}" = "optional" ] && return 0
        die "在 OpenWrt ${OPENWRT_VER} 索引中未找到包: $1"
    fi
    info "  下载 $_fn"
    fetch "${PKG_BASE_URL}/${_fn}" "$STAGE/bundle/ipks/${_fn}"
}

download_ipk "ip-full"
download_ipk "libbpf1" "optional"
download_ipk "libelf1" "optional"
download_ipk "libmnl0" "optional"
download_ipk "zlib"    "optional"
download_ipk "ucode-mod-uloop" "optional"

info "4/4 打包全离线安装包: $BUNDLE_OUT"
tar -czf - -C "$WORK" v9200-openwrt-router > "$BUNDLE_OUT"
ls -lh "$BUNDLE_OUT"

if [ -n "$DEPLOY_TARGET" ]; then
    info "推送到 LMT 目标 $DEPLOY_TARGET 并自动执行一站式部署..."
    scp "$BUNDLE_OUT" "${DEPLOY_TARGET}:/tmp/v9200-offline-bundle.tar.gz"
    ssh -t "$DEPLOY_TARGET" "rm -rf /tmp/v9200-openwrt-router && tar -xzf /tmp/v9200-offline-bundle.tar.gz -C /tmp && cd /tmp/v9200-openwrt-router && if [ \"\$(id -u)\" -eq 0 ]; then sh install.sh $INSTALL_ARGS; else sudo sh install.sh $INSTALL_ARGS; fi"
else
    say ""
    say "打包完成！接下来把电脑网线接到 V9200 的 LMT 口 (192.254.1.16)，执行："
    say "  scp $(basename "$BUNDLE_OUT") root@192.254.1.16:/tmp/"
    say "  ssh root@192.254.1.16 'tar -xzf /tmp/$(basename "$BUNDLE_OUT") -C /tmp && sh /tmp/v9200-openwrt-router/install.sh'"
    say ""
    say "部署完成后把网线插到前面板 ETH1-ETH4 任意口，浏览器打开 http://192.168.10.1 即可像普通路由器一样设置。"
fi
