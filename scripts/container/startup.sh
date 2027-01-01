#!/bin/sh
# OpenWrt 容器启动脚本 (在容器内执行)
# 作用: 从持久卷 /data 恢复安装、打兼容补丁、启动服务
# 容器的 command 是 sleep infinity, 本脚本由 docker exec 手动触发

set -e

DATA=/data
[ -f "$DATA/etc/v9200.env" ] && . "$DATA/etc/v9200.env"
LAN_IP=${LAN_IP:-192.168.10.1}
LAN_CIDR=${LAN_CIDR:-192.168.10.0/24}
LAN_PREFIX=${LAN_CIDR#*/}
[ "$LAN_PREFIX" = "$LAN_CIDR" ] && LAN_PREFIX=24
NAT_TZ=${NAT_TZ:-CST-8}
PKG=$DATA/pkg/hwm-power

# 容器根无 /tmp/TZ 时默认 UTC，导致 arp-static.log 等时间戳慢 8 小时；统一设为 $NAT_TZ
echo "$NAT_TZ" > /tmp/TZ 2>/dev/null || true

log() {
    case "$*" in
        *警告*|*失败*|*错误*|*已启动*|*已重启*|*已切换*|*已生成*) echo "[startup] $*" ;;
        *) [ "${STARTUP_QUIET:-0}" = "1" ] || echo "[startup] $*" ;;
    esac
}

# ---- 0. root 密码持久化 ----
# 容器重建会重置 /etc/shadow; 哈希保存在持久卷 etc/root.hash (600), 启动时套用。
# 该文件由 bin/persist-root-hash.sh 生成; 本脚本不打印哈希。
if [ -s "$DATA/etc/root.hash" ] && [ -f /etc/shadow ]; then
    H=$(cat "$DATA/etc/root.hash")
    if [ -n "$H" ]; then
        awk -F: -v h="$H" 'BEGIN{OFS=":"} $1=="root"{$2=h} {print}' /etc/shadow > /etc/shadow.tmp
        mv /etc/shadow.tmp /etc/shadow
        chmod 600 /etc/shadow
        log "root 密码已从持久卷恢复"
    fi
fi

# ---- 1. hwm-power 采集脚本 ----
if [ -f "$PKG/files/hwm-power" ]; then
    cp "$PKG/files/hwm-power" /usr/sbin/hwm-power
    chmod +x /usr/sbin/hwm-power
    log "hwm-power 已安装"
fi

# ---- 2. UCI 配置 (容器经 veth 访问宿主 192.168.99.1:8068) ----
if [ ! -f /etc/config/hwm-power ] && [ -f "$PKG/files/hwm-power.config" ]; then
    cp "$PKG/files/hwm-power.config" /etc/config/hwm-power
fi
uci set hwm-power.main.host=192.168.99.1 2>/dev/null || true
uci commit hwm-power 2>/dev/null || true
log "UCI 配置: host=$(uci -q get hwm-power.main.host)"

# ---- 3. LuCI 页面与 ACL ----
if [ -d "$PKG/luci" ]; then
    mkdir -p /www/luci-static/resources/view/hwm-power
    cp -f "$PKG/luci/htdocs/luci-static/resources/view/hwm-power/status.js" \
          /www/luci-static/resources/view/hwm-power/ 2>/dev/null || true
    cp -f "$PKG/luci/root/usr/share/luci/menu.d/luci-app-hwm-power.json" \
          /usr/share/luci/menu.d/ 2>/dev/null || true
    cp -f "$PKG/luci/root/usr/share/rpcd/acl.d/luci-app-hwm-power.json" \
          /usr/share/rpcd/acl.d/ 2>/dev/null || true
    log "LuCI 文件已安装"
fi

# ---- 3b. GNSS 授时页面 (数据由宿主 gnss-sync 写入 /data/run/gnss.json) ----
GSP=$DATA/pkg/gnss-status/luci
if [ -d "$GSP" ]; then
    mkdir -p /www/luci-static/resources/view/gnss-status
    cp -f "$GSP/htdocs/luci-static/resources/view/gnss-status/status.js" \
          /www/luci-static/resources/view/gnss-status/ 2>/dev/null || true
    cp -f "$GSP/root/usr/share/luci/menu.d/luci-app-gnss-status.json" \
          /usr/share/luci/menu.d/ 2>/dev/null || true
    cp -f "$GSP/root/usr/share/rpcd/acl.d/luci-app-gnss-status.json" \
          /usr/share/rpcd/acl.d/ 2>/dev/null || true
    log "GNSS 页面已安装"
fi

# ---- 4. 主题兼容补丁 ----
# 本容器不跑 procd, ubus 的 system 对象不存在, 主题模板取 board 信息会拿到 null,
# 补一个空对象兜底 (LuCI 上游未做空值保护)
for t in bootstrap bootstrap-dark bootstrap-light; do
    f="/usr/share/ucode/luci/template/themes/$t/header.ut"
    [ -f "$f" ] || continue
    grep -q "ubus.call('system', 'board') ?? {}" "$f" 2>/dev/null && continue
    sed -i "s|const boardinfo = ubus.call('system', 'board');|const boardinfo = ubus.call('system', 'board') ?? {};|" "$f" 2>/dev/null || true
done
log "主题补丁已应用"

# ---- 5. LAN 网桥 ETH1..ETH4 (eth19/eth18/eth7/eth100) ----
# macvlan(mv-ow) 不能作为网桥端口, 故 LMT 单独走三层; 两口共用池靠 proxy_arp
# 防回灌关键设计: ETH1..ETH4 在交换芯片侧共用唯一 CPU0(800) 端口; 若 br-lan 成员口不设
# isolated=on, 第二口插线后 Linux 软桥会把主口主机广播/未知单播经第二口打回 CPU0(800),
# 触发 ASIC FDB 把全网主机 MAC 错学到 CPU0 -> 水平分割全丢(插线即全网瘫痪)。
# 全部成员口设 isolated=on 阻断软桥口间反射, 口间二层直通由 ASIC 硬件 egress 矩阵完成。
set_mac_if_diff() {
    if [ -r "/sys/class/net/$1/address" ]; then
        if [ "$(cat "/sys/class/net/$1/address" 2>/dev/null)" != "$2" ]; then
            ip link set "$1" address "$2" 2>/dev/null || true
        fi
    fi
}
if ! ip link show br-lan >/dev/null 2>&1; then
    brctl addbr br-lan
fi
# 芯片默认 00:00:00:00:xx:xx 的 OUI 未注册, 企业交换机可能当无效帧丢弃
# (02: 前缀为本地管理地址; 已一致时不重复写, 避免刷 dmesg already using mac)
set_mac_if_diff eth19  02:00:00:00:24:00
set_mac_if_diff eth18  02:00:00:00:23:00
set_mac_if_diff eth7   02:00:00:00:18:00
set_mac_if_diff eth100 02:00:00:00:11:00
for p in eth19 eth18 eth7 eth100; do
    if ip link show "$p" >/dev/null 2>&1; then
        ip link set "$p" up 2>/dev/null || true
        brctl addif br-lan "$p" 2>/dev/null || true
        if [ -x "$DATA/pkg/iproute2/ip-full" ]; then
            LD_LIBRARY_PATH="$DATA/pkg/iproute2/lib" "$DATA/pkg/iproute2/ip-full"                 link set dev "$p" type bridge_slave isolated on 2>/dev/null || true
        fi
    fi
done
ip link set br-lan up
set_mac_if_diff br-lan 02:00:00:00:21:01
ip addr add "$LAN_IP/$LAN_PREFIX" dev br-lan 2>/dev/null || true
log "br-lan 已配置 $LAN_IP/$LAN_PREFIX (ETH1-4: eth19/eth18/eth7/eth100, isolated=on)"

# ---- WAN 口 ETH5 (eth16) MAC ----
# 芯片默认 MAC 00:00:00:00:21:00 属无效 OUI, 上游交换机/路由器可能当无效帧丢弃。
# natd 启动时经 ioctl SIOCGIFHWADDR 读取此 MAC 作为出向源地址, 必须在其之前设好。
if ip link show eth16 >/dev/null 2>&1; then
    set_mac_if_diff eth16 02:00:00:00:21:10
    log "eth16 (ETH5/WAN) MAC 已设为 02:00:00:00:21:10"
fi

# ---- 5a. WAN 平面: wan100 (macvlan) —— 容器侧不做任何事 ----
# 2026-11-04 起 WAN 从 eth16.16(VLAN16) 搬到 wan100(macvlan, 厂商原生 VLAN100).
# 创建、MAC/MTU、sysctl 全部由宿主 nat-up.sh 负责(watchdog 每 15s 重放), 原因:
#   * 容器 /sbin/ip 是 BusyBox, 不能 `link add ... type vlan|macvlan`;
#   * 容器 /proc/sys 只读, sysctl 写不进去(access(W_OK) 仍返回真, 不能用 test -w 判断)。
# 旧版本这里还会建 eth16.16 并给它设 sysctl, 每次启动刷 4 行 "Read-only file system",
# 而 nat-up.sh 本来就会把 eth16.16 当废弃平面删掉 —— 纯噪声, 已移除。

# ---- 5b. 管理口 macvlan 三层配置 ----
# 接口本身由宿主 setup-host.sh 创建并移入本 netns; 这里只做 up + 地址
if ip link show mv-ow >/dev/null 2>&1; then
    ip link set mv-ow up 2>/dev/null || true
    ip addr add 192.254.1.17/16 dev mv-ow 2>/dev/null || true
    ip addr del 192.254.200.1/24 dev mv-ow 2>/dev/null || true
    # 2026-10-30: 摘掉 192.168.10.2/24。LMT 是独立管理段, 迁移后 eth1 必然
    # NO-CARRIER; 该地址既是 192.168.10.0/24 双路由的根源, 也会与交换机 SVI
    # 抢 .2。管理面保留 192.254.1.17。
    ip addr del 192.168.10.2/24 dev mv-ow 2>/dev/null || true
    log "mv-ow 已配置 192.254.1.17/16 (已摘除 192.168.10.2/24)"
else
    log "警告: mv-ow 不存在, 需先运行宿主 setup-host.sh"
fi

# 同网段跨接口互通: br-lan 与 mv-ow 同属 192.168.10.0/24, 由容器代答 ARP
# proxy_arp 由 docker run --sysctl net.ipv4.conf.default.proxy_arp=1 注入,
# 容器内 /proc/sys 只读, 这里只校验 (新接口继承 default 模板)
for i in br-lan mv-ow; do
    log "proxy_arp $i=$(cat /proc/sys/net/ipv4/conf/$i/proxy_arp 2>/dev/null)"
done

# ---- 5c. 自研 webui 部署到 /www2 ----
# /www2 在容器 tmpfs 上, 容器每次重建都会丢; 源在持久卷 pkg/webui/www。
# 2026-11-01 事故复盘: startup.sh 原先完全没有这段, 每次重启后 uhttpd 只能
# 退回 LuCI 的 /www, 新前端静默消失。本段是唯一的重建点, 不要删。
WEBUI_SRC=$DATA/pkg/webui/www
WEBUI_ROOT=/www
WEBUI_TITLE=OpenWrt
WEBUI_CGI=/cgi-bin
if [ -f "$WEBUI_SRC/login.html" ]; then
    mkdir -p /www2
    if cp -a "$WEBUI_SRC/." /www2/ 2>/dev/null && [ -f /www2/login.html ]; then
        chmod 755 /www2/api/* 2>/dev/null || true
        WEBUI_ROOT=/www2
        WEBUI_TITLE=V9200
        WEBUI_CGI=/api
        log "webui 已部署到 /www2 (前端 V9200, API 走 /api)"
        if [ ! -s "$DATA/etc/webui.pass" ]; then
            log "警告: $DATA/etc/webui.pass 缺失, /api/login 将无法通过鉴权"
        fi
    else
        log "警告: webui 复制失败, 回退 LuCI /www"
    fi
else
    log "未发现 $WEBUI_SRC, 使用 LuCI /www"
fi

# ---- 5d. 静态 ARP 绑定重放 ----
# NUD_PERMANENT 条目属于 netns, 容器重建即丢; 绑定表在 $DATA/etc/arp-static.conf,
# 由 /api/arp 维护, 这里重新灌回内核 (失败只告警, 不影响启动)。
if [ -x "$DATA/bin/arp-static.sh" ]; then
    sh "$DATA/bin/arp-static.sh" || log "警告: ARP 静态绑定重放有失败项"
fi

# ---- 6. 服务启动 ----
# ubusd 必须用默认 socket 路径 /var/run/ubus/ubus.sock, ucode 客户端才连得上
# 注意: /var -> /tmp, 全新容器首次启动时 /var/run/ubus 不存在, 必须显式创建
mkdir -p /var/run/ubus

if ! ps w | grep -q '[u]busd'; then
    /sbin/ubusd &
    i=0
    while [ $i -lt 10 ]; do
        [ -S /var/run/ubus/ubus.sock ] && break
        sleep 1
        i=$((i + 1))
    done
    log "ubusd 已启动"
fi

if ! ps w | grep -q '[r]pcd'; then
    /sbin/rpcd &
    sleep 1
    log "rpcd 已启动"
fi

# HTTPS 自签证书：放在持久卷里，丢了就在开机时重新生成（$DATA 每次重启会被整卷回滚，
# 回滚源里没有证书也不影响，本段会自愈）。
if [ ! -f "$DATA/etc/uhttpd/uhttpd.crt" ] || [ ! -f "$DATA/etc/uhttpd/uhttpd.key" ]; then
    mkdir -p "$DATA/etc/uhttpd"
    /usr/sbin/px5g selfsigned -der -newkey rsa:2048 -days 3650 \
        -subj "/CN=V9200-OpenWrt" \
        -keyout "$DATA/etc/uhttpd/uhttpd.key" \
        -out "$DATA/etc/uhttpd/uhttpd.crt" >/dev/null 2>&1
    [ -f "$DATA/etc/uhttpd/uhttpd.crt" ] && log "已生成 HTTPS 自签证书"
fi

# uhttpd: 只有未运行、或运行中的文档根与本次选择不一致时才重启。
# 必须比对 -h, 否则上一轮以 LuCI 参数启动的实例会一直占着端口, 新前端永远不生效。
UH_LINE=$(ps w 2>/dev/null | grep '[u]httpd' | head -1)
if [ -z "$UH_LINE" ]; then
    /usr/sbin/uhttpd -h "$WEBUI_ROOT" -r "$WEBUI_TITLE" -x "$WEBUI_CGI" \
        -t 100 -T 30 -k 20 -A 1 -n 3 -N 100 -R \
        -p 192.168.99.2:80 -p 192.254.1.17:80 -p "$LAN_IP:80" \
        -s 192.168.99.2:443 -s 192.254.1.17:443 -s "$LAN_IP:443" \
        -C "$DATA/etc/uhttpd/uhttpd.crt" -K "$DATA/etc/uhttpd/uhttpd.key" \
        -u /ubus -U /var/run/ubus/ubus.sock || log "uhttpd 启动失败"
    log "uhttpd 已启动 (根=$WEBUI_ROOT)"
elif ! echo "$UH_LINE" | grep -q -- "-h $WEBUI_ROOT" || echo "$UH_LINE" | grep -q -- "-s 0.0.0.0:443" || ! echo "$UH_LINE" | grep -q -- "-t 100"; then
    killall uhttpd 2>/dev/null || true
    sleep 1
    /usr/sbin/uhttpd -h "$WEBUI_ROOT" -r "$WEBUI_TITLE" -x "$WEBUI_CGI" \
        -t 100 -T 30 -k 20 -A 1 -n 3 -N 100 -R \
        -p 192.168.99.2:80 -p 192.254.1.17:80 -p "$LAN_IP:80" \
        -s 192.168.99.2:443 -s 192.254.1.17:443 -s "$LAN_IP:443" \
        -C "$DATA/etc/uhttpd/uhttpd.crt" -K "$DATA/etc/uhttpd/uhttpd.key" \
        -u /ubus -U /var/run/ubus/ubus.sock || log "uhttpd 重启失败"
    log "uhttpd 已切换文档根 -> $WEBUI_ROOT"
fi

# ---- 6a. dropbear (迁移到机房后唯一的管理面) ----
# 容器 /etc 是 tmpfs, 主机密钥与公钥必须放持久卷 /data/etc。
# 公钥同时铺到 /root/.ssh 与 /etc/dropbear (OpenWrt 版 dropbear 用后者)。
if [ ! -f "$DATA/etc/dropbear/dropbear_ed25519_host_key" ]; then
    mkdir -p "$DATA/etc/dropbear"
    dropbearkey -t ed25519 -f "$DATA/etc/dropbear/dropbear_ed25519_host_key" >/dev/null 2>&1 || \
        log "警告: dropbearkey 生成主机密钥失败"
fi
if [ -s "$DATA/etc/authorized_keys" ]; then
    mkdir -p /root/.ssh /etc/dropbear
    cp -f "$DATA/etc/authorized_keys" /root/.ssh/authorized_keys 2>/dev/null || true
    cp -f "$DATA/etc/authorized_keys" /etc/dropbear/authorized_keys 2>/dev/null || true
    chmod 700 /root/.ssh 2>/dev/null || true
    chmod 600 /root/.ssh/authorized_keys /etc/dropbear/authorized_keys 2>/dev/null || true
fi
# 故障 banner（faultd 维护）：已运行的 dropbear 若缺 -b，重启一次以收敛参数
if ps w | grep -q '[d]ropbear' && [ -s "$DATA/etc/fault-banner" ] && \
        ! ps w | grep '[d]ropbear' | grep -q -- '-b '; then
    kill $(pidof dropbear) 2>/dev/null
    sleep 1
    log "dropbear 重启以启用故障 banner"
fi
if ! ps w | grep -q '[d]ropbear'; then
    if [ -f "$DATA/etc/dropbear/dropbear_ed25519_host_key" ]; then
        # 绝不能写成 `-p 22`: 那是 0.0.0.0:22。迁移后 eth16 就是 WAN,
        # 会把 SSH 直接暴露在上游网络上。只绑已就绪的管理地址
        # (地址未配好时 dropbear 会 bind 失败直接退出, 表现为"没进程没报错")。
        #
        # 2026-10-30 实测: 不要再绑 192.254.1.17。LMT 口的入向过滤是 ASIC 上
        # 「目的 IP == 192.254.1.16」的 /32 精确匹配(见 2026-10-26 静态邻居实验),
        # 广播/组播放行所以 ARP 能解析, 但任何发往 .17 的单播一律被丢:
        # PC ping .17 全超时、容器 Icmp InEchos 不增, 而 .17 <-> .16 却通
        # (同父口 macvlan 兄弟在内核内短路, 根本没上线), 极易误判为网络故障。
        # LMT 侧唯一可达的地址是宿主 192.254.1.16。
        DP_ARGS=""
        for A in "$LAN_IP"; do
            if ip addr show 2>/dev/null | grep -q "inet $A/"; then
                DP_ARGS="$DP_ARGS -p $A:22"
            fi
        done
        if [ -n "$DP_ARGS" ]; then
            # 登录 banner 由 faultd 每 15s 刷新, dropbear 每次会话重读该文件
            BAN_ARGS=""
            if [ -s "$DATA/etc/fault-banner" ]; then
                BAN_ARGS="-b $DATA/etc/fault-banner"
            fi
            # shellcheck disable=SC2086  # 需要按空格拆分成独立参数
            /usr/sbin/dropbear $DP_ARGS $BAN_ARGS \
                -r "$DATA/etc/dropbear/dropbear_ed25519_host_key" \
                -W 65536 >/tmp/dropbear.log 2>&1 || log "dropbear 启动失败"
            log "dropbear 已启动:$DP_ARGS"
        else
            log "dropbear 跳过: 管理面地址均未就绪"
        fi
    else
        log "dropbear 跳过: 无主机密钥"
    fi
fi

# ---- 6b. system ubus 对象 (替代 procd 的 board/info) ----
# 不跑 procd -> ubus 无 system 对象 -> LuCI 概览页 Hostname/Model/Kernel/
# Uptime/Load/Memory 全是 "?". uloop.so 取自官方 24.10.8 x86_64 包
# ucode-mod-uloop, 放在持久卷里, 容器重建后按需安装.
if [ ! -f /usr/lib/ucode/uloop.so ] && [ -f "$DATA/pkg/ucode-mod-uloop/uloop.so" ]; then
    mkdir -p /usr/lib/ucode
    cp "$DATA/pkg/ucode-mod-uloop/uloop.so" /usr/lib/ucode/uloop.so
    log "uloop 模块已安装"
fi

if ! ps w | grep -q '[s]ystem-stub.uc'; then
    # TZ 供 stub 计算 LuCI 的 Local Time (容器无 /etc/TZ, 默认 UTC)
    TZ=CST-8 /usr/bin/ucode "$DATA/bin/system-stub.uc" >/tmp/system-stub.log 2>&1 &
    log "system-stub 已启动"
fi

if ! ps w | grep -q '[h]wm-power daemon'; then
    /usr/sbin/hwm-power daemon &
    log "hwm-power daemon 已启动"
fi

# ---- 6d. NTP 服务器 (下行设备填 192.168.10.1) ----
# 时钟由宿主 gnss-sync 校正, 容器与宿主共享同一份内核时钟, 这里只负责对外服务。
# 注意: 本 busybox 的 -I 只指定查询源接口, 实际监听仍是 :: 全接口 ——
# 无 netfilter 可做限制, WAN 侧同样可达, 属已知暴露面 (应答仅含本机时间)。
if ! ps w | grep -q '[n]tpd'; then
    /usr/sbin/ntpd -n -I br-lan >/tmp/ntpd.log 2>&1 &
    log "ntpd 已启动 (UDP 123, 全接口, 推荐客户端使用 192.168.10.1)"
fi

# ---- 7. LAN DHCP (dnsmasq 裸启动, 无 procd) ----
if [ -f "$DATA/etc/dnsmasq-lan.conf" ]; then
    if ! ps w | grep -q '[d]nsmasq'; then
        /usr/sbin/dnsmasq -C "$DATA/etc/dnsmasq-lan.conf" || log "dnsmasq 启动失败"
        log "dnsmasq 已启动 (DHCP 192.168.10.100-200)"
    fi
fi

# ---- 7b. 容器内系统解析器 ----
# 镜像自带 /etc/resolv.conf = 8.8.8.8/8.8.4.4, 上游网络不通 (实测 nslookup 直接超时),
# 容器内所有走 libc 解析的程序都会静默卡 5-10 s。指向本地 dnsmasq。
# 容器根文件系统是 tmpfs, 每次启动都会退回镜像内容, 所以必须在这里修正。
printf 'nameserver 127.0.0.1\nnameserver %s\n' "$LAN_IP" > /etc/resolv.conf 2>/dev/null &&
    log "resolv.conf 已指向本地 dnsmasq ($LAN_IP)"

log "完成"
