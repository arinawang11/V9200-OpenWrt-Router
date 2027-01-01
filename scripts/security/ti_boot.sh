#!/bin/sh
# 威胁情报引擎保活 + IOC 库每日刷新 + blackhole 路由维持 (2026-11-13)
# 由 watchdog.sh 每轮调用 (~21~26s 一次)。本脚本只做检查与后台拉起，
# 绝不同步等待网络，保证 watchdog 主循环不被拖慢。
#
# 关键约束: tid.py / tiblock.py 都必须在 natd 所在的容器 netns 里跑，
# 否则看不到 br-lan 也改不到正确的路由表。宿主侧 python2 没有出网能力，
# IOC 下载同样必须切进容器 netns。
set -u

D=/var/lib/docker/volumes/openwrt-data/_data
TI=$D/ti
ENG=$D/bin/tid.py
UPD=$D/bin/ti_update.py
BLK=$D/bin/tiblock.py
QUAR=$D/bin/tiquar.py
LOG=$TI/tid.log
PY=/usr/bin/python2
IP_BIN=/sbin/ip
BK1=/mnt/flash/autotest/openwrt-backup
BK2=/mnt/flash/autotest/openwrt-backup-b

[ -f "$ENG" ] || exit 0
[ -x "$PY" ] || exit 0
mkdir -p "$TI" 2>/dev/null

# ---------- 0. 离线 GNSS+OCXO 硬件时钟驯服保活 (ptp2sys.py) ----------
# 必须放在 natd 检查之前：无 WAN / 离线启动时 natd 未运行，时钟锁相仍需独立工作。
PTP_BIN=$D/bin/ptp2sys.py
if [ -f "$PTP_BIN" ] && [ -c /dev/ptp0 ]; then
    PPID_CLK=$(ps w | awk '/[p]tp2sys\.py/ {print $1; exit}')
    if [ -z "$PPID_CLK" ] || ! kill -0 "$PPID_CLK" 2>/dev/null; then
        setsid "$PY" -u "$PTP_BIN" >/dev/null 2>&1 </dev/null &
    fi
fi

# natd 持有容器 netns
NPID=$(ps w | awk '/[n]atd/ {print $1; exit}')
[ -n "$NPID" ] || exit 0
NSID=$(readlink /proc/$NPID/ns/net 2>/dev/null)
[ -n "$NSID" ] || exit 0
NSENTER="nsenter --net=/proc/$NPID/ns/net --"

# ---------- 1. 引擎保活 ----------
# 判断是否需要（重新）拉起: 不存在 / 已死 / netns 已随 natd 重建
TPID=$(ps w | awk '/[t]id\.py/ {print $1; exit}')
NEED=0
if [ -z "$TPID" ]; then
    NEED=1
elif ! kill -0 "$TPID" 2>/dev/null; then
    NEED=1
else
    TNS=$(readlink /proc/$TPID/ns/net 2>/dev/null)
    [ "$TNS" = "$NSID" ] || NEED=1
fi

if [ "$NEED" = 1 ]; then
    [ -n "$TPID" ] && kill -TERM "$TPID" 2>/dev/null
    sleep 1
    setsid $NSENTER "$PY" -u "$ENG" >>"$LOG" 2>&1 </dev/null &
    echo "$(date '+%F %T') tid.py 拉起 (natd=$NPID ns=$NSID 旧pid=${TPID:-无})" \
        >> "$TI/engine.log"
fi

# ---------- 2. blackhole 路由维持 ----------
# 路由是易失状态: 容器重建 / 网络栈重启 / 开机都会丢光。
# 每轮比对 state 与实际条数，缺口超过一半就重下（tiblock.py 自带 diff，
# 正常轮次是幂等的，重复执行不会产生变更）。
ensure_block() {
    [ -f "$BLK" ] || return 0
    NW=$(wc -l < "$TI/block-routes.state" 2>/dev/null | tr -d ' ')
    case "$NW" in ''|*[!0-9]*) NW=0 ;; esac
    NH=$($NSENTER "$IP_BIN" route show table main 2>/dev/null | grep -c '^blackhole')
    case "$NH" in ''|*[!0-9]*) NH=0 ;; esac
    [ "$NW" -gt 0 ] || return 0
    [ "$NH" -lt $((NW / 2)) ] || return 0
    # 手工执行 ti_boot.sh 与 watchdog 轮次可能撞在同一秒，各自判定路由缺失
    # 就会并发重下两遍。用 mkdir 原子锁串行化，抢不到的直接跳过本轮
    # （抢到的那个已经在重建，下一轮自然看到结果）。
    mkdir "$TI/.blocking" 2>/dev/null || return 0
    trap 'rmdir "$TI/.blocking" 2>/dev/null' EXIT
    # 抢到锁后重读一次，避免锁等待期间已被别人修好
    NH=$($NSENTER "$IP_BIN" route show table main 2>/dev/null | grep -c '^blackhole')
    case "$NH" in ''|*[!0-9]*) NH=0 ;; esac
    if [ "$NH" -lt $((NW / 2)) ]; then
        $NSENTER "$PY" -u "$BLK" >> "$TI/block.log" 2>&1
        NA=$($NSENTER "$IP_BIN" route show table main 2>/dev/null | grep -c '^blackhole')
        echo "$(date '+%F %T') blackhole 重建: state=$NW 前=$NH 后=$NA" \
            >> "$TI/engine.log"
    fi
    rmdir "$TI/.blocking" 2>/dev/null
    trap - EXIT
    return 0
}

ensure_block

# ---------- 2b. 可疑设备隔离维持 ----------
# ip rule + 路由表同样是易失状态: natd 重建 netns / 冷启动都会丢。
# 丢了就等于隔离设备重新拿到完整出网能力 —— 必须每轮巡检补齐。
ensure_quarantine() {
    [ -f "$QUAR" ] || return 0
    [ -s "$TI/quarantine.state" ] || return 0
    # 逐个核对 state 里的 IP 是否真有对应 ip rule。
    # 不能用 "grep -c lookup 3[0-9][0-9]" 数总数: 表号是 300+末段，
    # 末段 >99 会落到 400~555（.192 -> 492），正则漏计导致每轮误判缺失、
    # 反复重建（实测日志 endless "前=1 后=1"）。
    NE=0; NMISS=0
    RULES=$($NSENTER "$IP_BIN" rule show 2>/dev/null)
    while IFS= read -r QIP; do
        case "$QIP" in ''|'#'*) continue ;; esac
        NE=$((NE + 1))
        LAST=${QIP##*.}
        case "$LAST" in ''|*[!0-9]*) continue ;; esac
        T=$((300 + LAST))
        echo "$RULES" | grep -q "from $QIP lookup $T" || NMISS=$((NMISS + 1))
    done < "$TI/quarantine.state"
    [ "$NE" -gt 0 ] || return 0
    [ "$NMISS" -gt 0 ] || return 0
    mkdir "$TI/.quarantining" 2>/dev/null || return 0
    trap 'rmdir "$TI/.quarantining" 2>/dev/null' EXIT
    $NSENTER "$PY" -u "$QUAR" >> "$TI/quarantine.log" 2>&1
    NLEFT=0
    RULES2=$($NSENTER "$IP_BIN" rule show 2>/dev/null)
    while IFS= read -r QIP; do
        case "$QIP" in ''|'#'*) continue ;; esac
        LAST=${QIP##*.}
        case "$LAST" in ''|*[!0-9]*) continue ;; esac
        echo "$RULES2" | grep -q "from $QIP lookup $((300 + LAST))" || NLEFT=$((NLEFT + 1))
    done < "$TI/quarantine.state"
    echo "$(date '+%F %T') 隔离重建: state=$NE 缺失=$NMISS 剩余缺失=$NLEFT" >> "$TI/engine.log"
    rmdir "$TI/.quarantining" 2>/dev/null
    trap - EXIT
    return 0
}

ensure_quarantine

# ---------- 2c. dnsmasq 域名规则重载 ----------
# 每日 IOC 刷新会重写 block-domains.conf，但 dnsmasq 只在进程不存在时才启动，
# 于是新规则要等冷启动才生效（实测刷新后新增 372 条，抽查 4/4 仍正常解析）。
# 用 md5 版本戳判断是否需要重载；重启前必须 --test 通过，失败就保持原状。
DNS_CONF=$D/etc/dnsmasq-lan.conf
DNS_RULES=$TI/block-domains.conf
DNS_STAMP=$TI/.dns-rules.md5

ensure_dns_rules() {
    [ -f "$DNS_CONF" ] || return 0
    [ -s "$DNS_RULES" ] || return 0
    which docker >/dev/null 2>&1 || return 0

    CUR=$(md5sum "$DNS_RULES" 2>/dev/null | awk '{print $1}')
    [ -n "$CUR" ] || return 0
    OLD=$(cat "$DNS_STAMP" 2>/dev/null)

    # 首次运行: 只记录，不重启（当下内存里的规则就是这份或更新的）
    if [ -z "$OLD" ]; then
        printf '%s\n' "$CUR" > "$DNS_STAMP" 2>/dev/null
        return 0
    fi
    [ "$CUR" = "$OLD" ] || RELOAD=1
    [ "${RELOAD:-0}" = 1 ] || return 0

    mkdir "$TI/.dnsreloading" 2>/dev/null || return 0
    trap 'rmdir "$TI/.dnsreloading" 2>/dev/null' EXIT

    # 语法预检: 不通过绝不动线上进程
    if ! docker exec openwrt dnsmasq --test -C /data/etc/dnsmasq-lan.conf 2>&1 \
            | grep -q 'syntax check OK'; then
        echo "$(date '+%F %T') dnsmasq 语法检查未通过，跳过重载 (md5=$CUR)" \
            >> "$TI/engine.log"
        rmdir "$TI/.dnsreloading" 2>/dev/null
        trap - EXIT
        return 0
    fi

    # 容器内 kill（宿主 /bin/kill 是假符号链接；宿主 pid 在容器里不存在）
    DPID=$(docker exec openwrt pidof dnsmasq 2>/dev/null | tr -d ' \r')
    [ -n "$DPID" ] && docker exec openwrt kill "$DPID" 2>/dev/null
    i=0
    while [ $i -lt 25 ]; do
        [ -z "$(docker exec openwrt pidof dnsmasq 2>/dev/null)" ] && break
        i=$((i+1)); sleep 0.2
    done
    docker exec openwrt /usr/sbin/dnsmasq -C /data/etc/dnsmasq-lan.conf 2>/dev/null
    sleep 1
    NPID=$(docker exec openwrt pidof dnsmasq 2>/dev/null | tr -d ' \r')

    if [ -n "$NPID" ]; then
        printf '%s\n' "$CUR" > "$DNS_STAMP" 2>/dev/null
        echo "$(date '+%F %T') dnsmasq 已重载规则 (md5=${CUR:0:8} pid=$NPID)" \
            >> "$TI/engine.log"
    else
        echo "$(date '+%F %T') !! dnsmasq 重启失败，规则未更新 (md5=${CUR:0:8})" \
            >> "$TI/engine.log"
    fi
    rmdir "$TI/.dnsreloading" 2>/dev/null
    trap - EXIT
    return 0
}

ensure_dns_rules

# ---------- 3. IOC 库每日刷新 ----------
[ -f "$UPD" ] || exit 0
NOW=$(date +%s)
LAST=$(cat "$TI/.last_update" 2>/dev/null || echo 0)
case "$LAST" in ''|*[!0-9]*) LAST=0 ;; esac

if [ $((NOW - LAST)) -ge 86400 ] && [ ! -d "$TI/.updating" ]; then
    mkdir "$TI/.updating" 2>/dev/null || exit 0
    (
        $NSENTER "$PY" -u "$UPD" >>"$TI/update.log" 2>&1
        RC=$?
        if [ "$RC" = 0 ] && [ -s "$TI/iocs.json" ]; then
            date +%s > "$TI/.last_update"
            # 情报更新后必须立刻重算路由，否则新 IOC 要等下一轮 watchdog
            $NSENTER "$PY" -u "$BLK" >>"$TI/block.log" 2>&1
            [ -f "$QUAR" ] && $NSENTER "$PY" -u "$QUAR" \
                >>"$TI/quarantine.log" 2>&1
            # iocs.json / state 是开机后唯一依赖的数据，$DATA 冷启动会被整卷重建，
            # 没有这两份就只能等首次联网刷新成功 —— 期间完全不拦。
            for B in "$BK1" "$BK2"; do
                [ -d "$B" ] || continue
                mkdir -p "$B/ti" 2>/dev/null
                for F in iocs.json block-domains.conf block-routes.state \
                         quarantine.state; do
                    [ -s "$TI/$F" ] || continue
                    cp -f "$TI/$F" "$B/ti/.$F.new" 2>/dev/null &&
                        mv -f "$B/ti/.$F.new" "$B/ti/$F" 2>/dev/null
                done
            done
            echo "$(date '+%F %T') 刷新完成，已重算路由并镜像到备份树" \
                >> "$TI/update.log"
        fi
        rmdir "$TI/.updating" 2>/dev/null
    ) </dev/null >/dev/null 2>&1 &
fi


exit 0
