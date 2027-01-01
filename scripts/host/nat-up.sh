#!/bin/sh
# nat-up.sh —— 启动用户态 NAT（内核 CONFIG_NETFILTER 缺失时的替代方案）
#
# 结构:  LAN 客户端 -> br-lan -> 内核转发 -> tun0 -> NAT 进程 -> wan100(AF_PACKET) -> 上游
#
# 实现选择:
#   natd  C 版静态二进制，纯处理 8.3M pkt/s，1G 线速余量 100x（默认）
#   py    Python 版 nat.py，纯处理 39k pkt/s ≈ 455 Mbps（回退用）
#   覆盖: NAT_IMPL=py nat-up.sh
#
# 幂等: 已在运行直接返回；WAN 口不存在时由 watchdog 重试。
#
# ==== 2026-11-04: WAN 改走 VLAN100 平面 (macvlan wan100) ====
# 旧方案是 802.1Q 子接口 eth16.16(VLAN16)。2026-11-04 定速实测证明自建 VLAN16
# 平面本身不可用: 出向被硬顶在 26.9 Mbps(与提供速率、单播/广播/未知单播无关),
# 入向因该平面没有 FDB 学习域也上不去; 同一物理路径换 VLAN100 后双向线速
# (出 920 / 入 898 Mbps)。VLAN100 是厂商原生平面, 有完整 learning 域。
#
# 为什么用 macvlan 而不是裸 eth16 或 VLAN 子接口:
#   1. 端口 50 的 pvid=100, 无 tag 帧本来就会归入 VLAN100, 不需要内核再打 tag;
#      用 VLAN 子接口反而会打出 tag, 与 [100:untag] 对不上。
#   2. 裸 eth16 的 MAC 当前是 xx:xx:xx:xx:xx:xx(克隆的产品/测试机地址, 改不回),
#      natd 启动时用 SIOCGIFHWADDR 从 --wan 读源 MAC, 只能靠 macvlan 指定。
#   3. 建 macvlan 必须用宿主 iproute2(容器 BusyBox 的 ip 不支持 type macvlan),
#      所以一律显式写 /sbin/ip(符号链接 -> ip.iproute2)。不能写 /sbin/ip.iproute2:
#      iproute2 会按 argv[0] 当多调用名, 报 `Object ".iproute2" is unknown`。
#   4. 重建必须在幂等早退之前。VIF 被删而 natd 还活着时, natd 的 AF_PACKET
#      socket 绑的是已失效的 ifindex, 只补设备不重启 natd 等于没修。
#
# 回退: WAN_IF=eth16 WAN_TYPE=none nat-up.sh  (裸口, 无 VLAN, 用于手工验证)
#       WAN_IF=eth16.16 WAN_TYPE=vlan WAN_VID=16 nat-up.sh  (回到旧 VLAN16 平面)
#
# ==== 2026-11-04 v2: ifindex 不变量校验 ====
# 新增: 每轮比对 natd 已绑定的 ifindex 与 $WAN_IF 当前 ifindex, 不符即重启 natd。
# 起因(可靠性验证 R4): panel-port.sh 旧版会带外重建 wan100 且不重启 natd, 于是
# nat-up 看到"设备已存在" -> VIF_RECREATED=0 -> 幂等早退 -> natd 的 AF_PACKET
# socket 继续绑在已失效的 ifindex 上, WAN 静默黑洞且无任何自愈能修。
# panel-port.sh v2 已不再建 wan100; 这里再加一道与来源无关的兜底。

DATA=${DATA:-/var/lib/docker/volumes/openwrt-data/_data}
# Load user/Web-UI-managed environment overrides if present
[ -f "$DATA/etc/v9200.env" ] && . "$DATA/etc/v9200.env"
LOG=${NAT_LOG:-$DATA/logs/nat.log}
PIDF=${NAT_PID:-$DATA/logs/nat.pid}
WAN_IF=${WAN_IF:-wan100}
WAN_PARENT=${WAN_PARENT:-eth16}
WAN_TYPE=${WAN_TYPE:-macvlan}
WAN_VID=${WAN_VID:-16}
# ==== 2026-11-04 P0-6: 子口 MAC 必须与父口不同 ====
# startup.sh:101 把父口 eth16 设成 02:00:00:00:21:10。macvlan 子口若用同一个值，
# 内核拒绝(子父同 MAC)，`ip link set` 静默失败，wan100 永远停在随机 MAC，
# 每次重建都换新值 -> 上游 ARP/上游外网认证会话键失效且无人值守时无法察觉。
# 这里用 …:21:11，与父口区分；MAC 一改就重启 natd（它启动时 SIOCGIFHWADDR 取一次源 MAC 并缓存）。
WAN_MAC=${WAN_MAC:-02:00:00:00:21:11}
TUN_IF=${TUN_IF:-tun0}
MTU=${NAT_MTU:-1500}
NAT_IMPL=${NAT_IMPL:-natd}
IPROUTE=${IPROUTE:-/sbin/ip}

# ==== 2026-10-31: 静态 WAN (A′ 设计) ====
# 本网段 DHCP 的 ACK 缺 option 3(网关), natd 的 DHCP 分支还会把 gw_ip 置 0,
# 于是 arp_ensure() 首行 return、handle_lan 全丢 —— 必须走静态。
# 内核在 VIF 上持 /32(不是 /24): 让内核代答上游对 WAN_IP 的 ARP(arp_ignore=1
# 要求地址确实在收包接口上), 又不产生 connected 路由; 回程帧因 rp_filter=1
# 在进入 local 交付前被丢, 内核不会替 natd 的 NAT 流回 RST。
# 依赖: $DATA/bin/natd 必须是 2026-10-31 之后修复过 parse_ip 字节序的版本
# (旧版对新版参数会把地址字节写反, 去 ARP 254.43.11.10, 永远无应答)。
WAN_IP=${WAN_IP:-203.0.113.10}
WAN_GW=${WAN_GW:-203.0.113.1}
WAN_DNS=${WAN_DNS:-223.5.5.5}
WAN_PREFIX=${WAN_PREFIX:-32}
NATD_STATIC=${NATD_STATIC:-1}

# ==== 2026-11-02: 入向端口转发 (DNAT) ====
# 规则文件每行 tcp|udp:EXT_PORT:LAN_IP:LAN_PORT；'#' 开头为注释。
# natd 启动时把规则装成常驻条目，LAN 回程自动改写源地址端口。
# 改规则后本脚本下一轮会检测到运行参数不符并重启 natd（约 15 s）。
# 只接受指向私网地址的规则，避免误配到 WAN/公网。
FWD_CONF=${FWD_CONF:-$DATA/etc/nat-forward.conf}

valid_fwd() {
    printf '%s\n' "$1" | awk -F: '
        NF == 4 && ($1 == "tcp" || $1 == "udp") &&
        $2 ~ /^[0-9]+$/ && $2 + 0 >= 1 && $2 + 0 <= 65535 &&
        $3 ~ /^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)[0-9.]+$/ &&
        $4 ~ /^[0-9]+$/ && $4 + 0 >= 1 && $4 + 0 <= 65535 { exit 0 }
        { exit 1 }'
}

# 输出 " --forward <rule>" 序列，非法行打印警告并跳过
forward_args() {
    [ -f "$FWD_CONF" ] || return 0
    while read -r line; do
        case "$line" in ''|\#*) continue ;; esac
        if valid_fwd "$line"; then
            printf ' --forward %s' "$line"
        else
            echo "忽略非法转发规则: $line" >&2
        fi
    done < "$FWD_CONF"
}

FWD_ARGS=$(forward_args)
FWD_N=0
for _r in $FWD_ARGS; do
    [ "$_r" = "--forward" ] || FWD_N=$((FWD_N + 1))
done

mkdir -p "$(dirname "$LOG")" 2>/dev/null

# timeout 与 panel-port.sh 的 F5 对齐: watchdog 同步调用本脚本, dockerd 卡死
# 会拖死整条自愈链。
CPID=$(timeout -t 15 docker inspect -f '{{.State.Pid}}' openwrt 2>/dev/null)
if [ -z "$CPID" ] || [ "$CPID" = "0" ]; then
    echo "openwrt 容器未运行"
    exit 1
fi

NS="nsenter --net=/proc/$CPID/ns/net --"

vif_mac() { # 读 WAN 口当前 MAC (空串表示读不到)
    $NS "$IPROUTE" -o link show "$WAN_IF" 2>/dev/null | \
        awk '{ for (i = 1; i < NF; i++) if ($i == "link/ether") { print $(i + 1); exit } }'
}

# ---- 清理驻留在已废弃 netns 的旧 natd (必须放在 VIF 创建之前) ----
# 容器重启后 netns 换新, 旧 natd 仍持有旧 netns, 内核便把物理口 eth16/18/19
# 留在旧 netns 里: 宿主侧 ip link 看不到它们, setup-host.sh 移不进新容器,
# 于是本脚本报「容器内无父接口 eth16」提前退出 —— 而下面的 kill 逻辑在早退
# 之后, 永远走不到。死锁: 旧 natd 不杀 -> 面板口回不来 -> 脚本早退 -> 旧 natd
# 永不被杀。2026-10-31 实测 docker restart openwrt 必现, 只能人工 kill 恢复。
CUR_NS=$(stat -L -c %i "/proc/$CPID/ns/net" 2>/dev/null)
if [ -n "$CUR_NS" ]; then
    # 按 argv[0] 的 basename 精确识别，不能用 ps 全行匹配：命令行里只要出现
    # "natd "（例如 `echo 'natd 已退出'`、grep 模式）就会误伤无关进程，
    # 2026-11-02 实测杀掉了正在执行本脚本的外层 shell。
    for P in $(for F in /proc/[0-9]*/cmdline; do
        # 用 cat 而不是重定向：枚举期间进程会退出，重定向失败由 shell 报错，
        # 2>/dev/null 挂在命令上吃不掉，watchdog 每 15s 跑一次会刷满日志。
        A0=$(cat "$F" 2>/dev/null | tr '\0' '\n' | head -n 1)
        case "${A0##*/}" in natd|nat.py) echo "${F#/proc/}" | sed 's|/cmdline$||' ;; esac
    done); do
        PNS=$(stat -L -c %i "/proc/$P/ns/net" 2>/dev/null) || continue
        [ "$PNS" = "$CUR_NS" ] && continue
        echo "natd (pid $P) 驻留在废弃 netns, 杀掉以释放面板口"
        kill "$P" 2>/dev/null
        i=0
        while [ $i -lt 10 ] && kill -0 "$P" 2>/dev/null; do
            i=$((i + 1)); sleep 0.3
        done
    done
fi

# ---- 清理旧平面接口 (2026-11-04 起 WAN 走 wan100) ----
# eth16.16(VLAN16 子接口) 与 wan-dhcp(DHCP 用 macvlan) 都是同一父口上的旧平面。
# 留着会与 wan100 争抢同一批入向帧(同 MAC / 同父口分流规则), 必须删掉。
# 删除放在 natd 重启判定之前是安全的: 旧 natd 反正会因为 --wan 不匹配被重启。
for OLD in eth16.16 wan-dhcp; do
    [ "$OLD" = "$WAN_IF" ] && continue
    if $NS "$IPROUTE" link show "$OLD" >/dev/null 2>&1; then
        $NS "$IPROUTE" link del "$OLD" 2>/dev/null && echo "已删除废弃接口 $OLD (旧 VLAN16 平面)"
    fi
done

# ---- WAN 子接口/子设备幂等创建 (必须放在幂等早退之前, watchdog 每 15s 重放) ----
VIF_RECREATED=0
if [ "$WAN_IF" != "$WAN_PARENT" ]; then
    if ! $NS "$IPROUTE" link show "$WAN_IF" >/dev/null 2>&1; then
        if ! $NS "$IPROUTE" link show "$WAN_PARENT" >/dev/null 2>&1; then
            echo "容器内无父接口 $WAN_PARENT, 等下一轮"
            exit 1
        fi
        case "$WAN_TYPE" in
            macvlan) ADD_SPEC="type macvlan mode bridge" ;;
            vlan)    ADD_SPEC="type vlan id $WAN_VID" ;;
            *)
                echo "未知 WAN_TYPE=$WAN_TYPE, 等下一轮"
                exit 1
                ;;
        esac
        if $NS "$IPROUTE" link add link "$WAN_PARENT" name "$WAN_IF" $ADD_SPEC 2>/dev/null; then
            VIF_RECREATED=1
            echo "$WAN_IF 不存在, 已创建 ($WAN_TYPE parent=$WAN_PARENT)"
        else
            echo "创建 $WAN_IF 失败: $IPROUTE 不可用或驱动不支持 $WAN_TYPE"
            exit 1
        fi
        $NS "$IPROUTE" link set "$WAN_IF" address "$WAN_MAC" 2>/dev/null || true
        $NS "$IPROUTE" link set "$WAN_IF" mtu "$MTU" 2>/dev/null || true
        $NS "$IPROUTE" link set "$WAN_IF" up 2>/dev/null || true
    fi
fi

# ---- WAN 口属性归一 (幂等; MAC 变了才写, 避免每 15s 触发 CHANGEADDR) ----
MAC_CHANGED=0
if $NS "$IPROUTE" link show "$WAN_IF" >/dev/null 2>&1; then
    if [ "$(vif_mac)" != "$WAN_MAC" ]; then
        # 芯片默认 MAC 00:00:00:00:21:00 属无效 OUI, 上游可能当无效帧丢弃;
        # natd 启动时经 SIOCGIFHWADDR 取此值作出向源地址, 必须在拉起前设好。
        # 2026-11-04 P0-6: 设置成功要记下来 —— natd 缓存源 MAC, 改完必须重启它,
        # 否则接口换了 MAC、线上仍是旧源地址, 上游会话键对不上。
        if $NS "$IPROUTE" link set "$WAN_IF" address "$WAN_MAC" 2>/dev/null; then
            MAC_CHANGED=1
            echo "$WAN_IF MAC 已设为 $WAN_MAC"
        else
            echo "设置 $WAN_IF MAC 失败 (期望 $WAN_MAC, 当前 $(vif_mac))"
        fi
    fi
    # MTU/UP 只对子设备强制; 对裸 eth16 (WAN_IF=WAN_PARENT 的手工回退) 保持
    # 旧行为(只改 MAC), 免得把父口 MTU 从 9702 改成 1500。
    if [ "$WAN_IF" != "$WAN_PARENT" ]; then
        $NS "$IPROUTE" link set "$WAN_IF" mtu "$MTU" 2>/dev/null || true
        $NS "$IPROUTE" link set "$WAN_IF" up 2>/dev/null || true
    fi
fi

# ---- WAN sysctl 重放 (同样必须在早退之前) ----
# 容器内 /proc/sys 是 ro 挂载 (2026-10-30 实测: 写入报 "Read-only file system",
# 而 access(W_OK) 仍返回真, 不能靠 test -w 判断), 所以只能从宿主用 nsenter 写。
# /32 地址 + arp_ignore=1 内核才会用 WAN 口回 ARP; 内核取 max(all, iface)。
if $NS "$IPROUTE" link show "$WAN_IF" >/dev/null 2>&1; then
    for kv in rp_filter=1 arp_ignore=1 proxy_arp=0 send_redirects=0 arp_notify=1; do
        $NS sh -c "echo ${kv#*=} > /proc/sys/net/ipv4/conf/$WAN_IF/${kv%%=*}" 2>/dev/null || true
    done
    $NS sh -c "echo 1 > /proc/sys/net/ipv4/conf/all/arp_ignore" 2>/dev/null || true
fi

# ---- 内核 WAN 地址幂等维护 (静态模式; 同样必须在早退之前) ----
# 容器重建会丢地址, 这里每轮补齐。用 addr replace 而不是 add, 重复执行不报错。
if [ "$NATD_STATIC" = "1" ] && [ "$WAN_IF" != "$WAN_PARENT" ]; then
    if ! $NS "$IPROUTE" addr replace "$WAN_IP/$WAN_PREFIX" dev "$WAN_IF" 2>/dev/null; then
        echo "置 $WAN_IP/$WAN_PREFIX 到 $WAN_IF 失败"
    fi
fi

# ---- 幂等: 进程存活、用的是当前 WAN 口、且 tun0 仍在当前容器的 netns 里 ----
if [ -f "$PIDF" ]; then
    OP=$(cat "$PIDF" 2>/dev/null)
    if [ -n "$OP" ] && kill -0 "$OP" 2>/dev/null; then
        CMDL=$(tr '\0' ' ' <"/proc/$OP/cmdline" 2>/dev/null)
        case "$CMDL" in
            *natd* | *nat.py*) : ;;
            *)
                # pid 已被别的进程复用, 绝不能 kill; 丢掉陈旧 pidfile 后继续
                echo "pid $OP 不是 natd/nat.py, 丢弃陈旧 pidfile"
                rm -f "$PIDF"
                OP=""
                ;;
        esac
    else
        OP=""
    fi
    if [ -n "$OP" ]; then
        CUR_WAN=$(printf '%s\n' "$CMDL" | sed -n 's/.*--wan \([^ ][^ ]*\).*/\1/p')
        REASON=""
        if [ "$VIF_RECREATED" = "1" ]; then
            REASON="$WAN_IF 刚被重建, 旧 ifindex 已失效"
        elif [ -n "$CUR_WAN" ] && [ "$CUR_WAN" != "$WAN_IF" ]; then
            REASON="natd 仍在 --wan $CUR_WAN, 期望 $WAN_IF"
        elif ! $NS "$IPROUTE" link show "$TUN_IF" >/dev/null 2>&1; then
            # 容器已重建, 旧进程的 netns 已失效
            REASON="tun0 不在当前 netns"
        elif [ "$NATD_STATIC" = "1" ]; then
            # Static mode: restart if IP or GW changed (e.g. via Web UI /api/wan-config)
            case "$CMDL" in
                *"--static-ip $WAN_IP "*"--static-gw $WAN_GW "*) : ;;
                *) REASON="natd 静态参数变更 (期望 $WAN_IP gw $WAN_GW)" ;;
            esac
        elif [ "$NATD_STATIC" = "0" ]; then
            # DHCP mode: restart if still running with --static-ip
            case "$CMDL" in
                *"--static-ip "*) REASON="已切换为 DHCP 模式, 重启 natd" ;;
            esac
        fi
        # ==== 2026-11-04 v2: ifindex 不变量 (可靠性验证 R4) ====
        # natd 的 AF_PACKET socket 在启动时按 ifindex 绑定(natd.c: if_nametoindex
        # + sll_ifindex), 设备被删/重建后 ifindex 会变, natd 不会重绑。
        # "只补设备不重启 natd" 等于没修 —— 而且这条路径随时可能被带外触发:
        # panel-port.sh 旧版会自己建 wan100、厂商进程/驱动也可能重建设备。
        # 这里直接读 natd 已绑定的 ifindex 与设备当前 ifindex 比对, 兜住所有路径。
        #
        # 解析要点(2026-11-04 实测):
        #   /proc/<pid>/net/packet 是空格分隔的列, 不是 "Proto:0800" 形式:
        #     sk               RefCnt Type Proto Iface R Rmem User Inode
        #     00000000ac964032 3      3    0800  18    1 0    0    89299892
        #   故取 $4=="0800" 行的第 5 列。
        #   当前 ifindex 不能用 `nsenter --net=... cat /sys/class/net/...`:
        #   sysfs 的 net 目录由**挂载时**的 netns 决定, 只切 netns 仍读到宿主视图。
        #   用容器 init 的 root(挂载命名空间)读 /proc/$CPID/root/sys 才对, 4ms 纯 /proc。
        # 2026-11-04 P0-6: 本轮刚改过接口 MAC -> natd 缓存的源 MAC 已过期。
        # 这一条同时兜住"MAC 被带外改动后又改回来"的情况: 只要本轮发生写入就重启。
        if [ -z "$REASON" ] && [ "$MAC_CHANGED" = "1" ]; then
            REASON="WAN 口 MAC 已改为 $WAN_MAC, natd 仍持旧源 MAC"
        fi
        if [ -z "$REASON" ]; then
            BOUND_IDX=$(awk '$4 == "0800" && $5 ~ /^[0-9]+$/ { print $5; exit }' \
                "/proc/$OP/net/packet" 2>/dev/null)
            CUR_IDX=$(cat "/proc/$CPID/root/sys/class/net/$WAN_IF/ifindex" 2>/dev/null)
            if [ -z "$BOUND_IDX" ] || [ -z "$CUR_IDX" ]; then
                # 判据逻辑不变(维持 fail-open), 但不再静默: 读不到绑定/当前
                # ifindex 时这一轮等于没有校验, 必须留痕。
                echo "ifindex 判据不可用: bound=[$BOUND_IDX] cur=[$CUR_IDX]"
            elif [ "$BOUND_IDX" != "$CUR_IDX" ]; then
                REASON="natd 绑定 ifindex=$BOUND_IDX, $WAN_IF 当前 $CUR_IDX (设备被重建过)"
            fi
        fi
        if [ -z "$REASON" ]; then
            # 转发规则变更同样要求重启（natd 只在启动时装配规则）
            CUR_FWD=$(printf '%s\n' "$CMDL" | awk '{ n += gsub(/--forward/, "") } END { print n + 0 }')
            if [ "$CUR_FWD" != "$FWD_N" ]; then
                REASON="转发规则数变更 ($CUR_FWD -> $FWD_N)"
            else
                for _r in $FWD_ARGS; do
                    [ "$_r" = "--forward" ] && continue
                    case "$CMDL" in
                        *"--forward $_r"*) : ;;
                        *) REASON="转发规则变更 ($_r 未在运行参数中)"; break ;;
                    esac
                done
            fi
        fi
        if [ -z "$REASON" ]; then
            exit 0
        fi
        echo "$REASON -> 重启 natd"
        kill "$OP" 2>/dev/null
        i=0
        while [ $i -lt 10 ] && kill -0 "$OP" 2>/dev/null; do
            i=$((i + 1)); sleep 0.3
        done
        if kill -0 "$OP" 2>/dev/null; then
            echo "旧 natd (pid $OP) 未退出, 本轮不重启(避免双实例抢 tun0)"
            exit 1
        fi
    fi
fi

# ---- WAN 口存在性
if ! $NS "$IPROUTE" link show "$WAN_IF" >/dev/null 2>&1; then
    echo "容器内无 $WAN_IF"
    exit 1
fi

static_args() { # 静态 WAN 参数; NATD_STATIC=0 时输出空(回到 DHCP 模式)
    [ "$NATD_STATIC" = "1" ] || return 0
    printf '%s' "--no-dhcp --static-ip $WAN_IP --static-gw $WAN_GW --static-dns $WAN_DNS"
}

start_natd() {
    # shellcheck disable=SC2046  # 需要按空格拆成独立参数
    # shellcheck disable=SC2086  # $FWD_ARGS 需要按空格拆成多条 --forward 参数
    # 2026-11-04 L4 实测: natd 启动时 localtime_r() 取一次就缓存, 而开机那一刻
    # /etc/localtime -> /zone/usr/share/zoneinfo/defaultzone 还没生成, 于是永久停在
    # UTC(nat.log 比系统时间早 8 h)。显式给 TZ, 不依赖那条符号链接链的生成时机。
    TZ=${NAT_TZ:-CST-8} nohup $NS "$DATA/bin/natd" --wan "$WAN_IF" --lan "$TUN_IF" --mtu "$MTU" \
        $(static_args) $FWD_ARGS >>"$LOG" 2>&1 &
    echo $! >"$PIDF"
}

start_py() {
    # shellcheck disable=SC2046
    TZ=${NAT_TZ:-CST-8} nohup $NS /usr/bin/python2 "$DATA/bin/nat.py" --wan "$WAN_IF" --lan "$TUN_IF" --mtu "$MTU" \
        $(static_args) >>"$LOG" 2>&1 &
    echo $! >"$PIDF"
}

if [ "$NAT_IMPL" = "natd" ] && [ -x "$DATA/bin/natd" ]; then
    start_natd
    sleep 2
    P=$(cat "$PIDF" 2>/dev/null)
    if [ -z "$P" ] || ! kill -0 "$P" 2>/dev/null; then
        echo "natd 启动失败 (见 $LOG), 回退 Python 版"
        rm -f "$PIDF"
        start_py
    fi
else
    start_py
fi

# ---- 等 tun0 出现
i=0
while [ $i -lt 20 ]; do
    $NS "$IPROUTE" link show "$TUN_IF" >/dev/null 2>&1 && break
    i=$((i + 1)); sleep 0.5
done

if ! $NS "$IPROUTE" link show "$TUN_IF" >/dev/null 2>&1; then
    echo "tun0 创建失败, 见 $LOG"
    exit 1
fi

# ---- 配置 tun0（内核只做转发，NAT 在用户态）
$NS "$IPROUTE" link set "$TUN_IF" up 2>/dev/null
$NS "$IPROUTE" link set "$TUN_IF" mtu "$MTU" 2>/dev/null
$NS "$IPROUTE" addr replace 169.254.255.1/30 dev "$TUN_IF" 2>/dev/null
$NS "$IPROUTE" route replace default dev "$TUN_IF" 2>/dev/null

echo "NAT 已启动 impl=$NAT_IMPL pid=$(cat "$PIDF") wan=$WAN_IF tun=$TUN_IF mtu=$MTU fwd=$FWD_N"
