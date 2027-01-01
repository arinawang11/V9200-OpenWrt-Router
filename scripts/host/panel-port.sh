#!/bin/sh
# V9200 面板口接入 OpenWrt —— 幂等
#
# 用法:
#   panel-port.sh          开机全量: 交换机侧重放 + 容器侧桥接
#   panel-port.sh iface    watchdog 周期检查: 仅容器侧 + 60s 交换机自愈, 不阻塞
#
# ==== 端口映射与二层架构 (2027-01-01 四口标准 LAN 版) ====
# ETH1 = lgport10 = block(0,0,19) = 容器 eth19  (25G/10G LAN)
# ETH2 = lgport20 = block(0,0,18) = 容器 eth18  (25G/10G LAN)
# ETH3 = lgport30 = block(0,0,7)  = 容器 eth7   (100G LAN)
# ETH4 = lgport40 = block(0,0,0)  = 容器 eth100 (100G LAN)
# ETH5 = lgport50 = block(0,0,16) = 容器 eth16 -> wan100 (1G WAN)
#
# 1) 芯片 VLAN100 平面: 10/20/30/40/50 全部 pvid=100 + [100:untag], 共享原生
#    is_learning=1 FDB 学习域, 双向线速可用。
# 2) 芯片硬件 egress 矩阵:
#    - LAN 四口 {10,20,30,40} 互开硬件 egress (op=3 添加), 口间二层直通走芯片线速不经 CPU。
#    - WAN 口 50 与 LAN 四口双向严格隔离 (op=4 移除), 同处 VLAN100 绝不二层串网。
# 3) 容器 br-lan 端口隔离 (isolated=on):
#    - 四口共享芯片侧单一 CPU0(800) 端口; Linux br-lan 成员口全部开启 isolated=on,
#      彻底阻止软桥把一口的主机广播/未知单播经另一口反射回 CPU0(800) 毒化 ASIC FDB。
#    - 客户端 <-> 网关(192.168.10.1)/NAT 走 br-lan 本机栈不受影响; 客户端 <-> 客户端走 ASIC 硬件交换。
#
# ushell 参数分隔符是逗号; esw_port_egress_set op: 1=全开 2=仅CPU0 3=单口加 4=单口删。
# 保留 v2/v2.1 全部可靠性机制 (F1-F10): 3 次读判据、HWM PID 完成标记、防误判回放。

MODE=${1:-all}
DATA=${DATA:-/var/lib/docker/volumes/openwrt-data/_data}
LOG=${PANEL_LOG:-$DATA/logs/panel-port.log}
FULLMARK=${PANEL_FULLMARK:-$DATA/run/panel-port.full.done}
LAN_LGPORTS="10 20 30 40"
ALL_LGPORTS="10 20 30 40 50"
LAN_IFS="eth19 eth18 eth7 eth100"

mkdir -p "$(dirname "$LOG")" 2>/dev/null || LOG=/tmp/panel-port.log
log() {
    [ -d "$(dirname "$LOG")" ] || mkdir -p "$(dirname "$LOG")" 2>/dev/null
    echo "$(date '+%F %T') $*" >>"$LOG" 2>/dev/null
}

# F1/F2/F10: 单端口 VLAN 健康判据 (3 次重试防 FIFO 串道/空串)
# 返回: 0=健康  1=确认漂移(拿到含 pvid= 响应但不匹配)  2=三次全无有效响应(不可用)
port_vlan_ok() {
    _n=0
    _saw=0
    _seen=""
    while [ $_n -lt 3 ]; do
        _out=$(USHELL_QUIET=0.3 timeout -t 3 python2 "$DATA/bin/ushell_client.py" "$HWM" \
            print_fifo debug "esw_port_vlan_show $1" not_debug not_print_fifo 2>&1)
        if [ -n "$_out" ]; then
            [ -z "$_seen" ] && _seen=$(echo "$_out" | tr '\n\r' '  ' | cut -c1-240)
            if echo "$_out" | grep -Eq "^[[:space:]]*$1[[:space:]]+\(.*pvid="; then
                _saw=1
                if echo "$_out" | grep -Eq "^[[:space:]]*$1[[:space:]]+\(.*pvid=$2([^0-9]|\$)" && \
                   echo "$_out" | grep -Eq "^[[:space:]]*$1[[:space:]]+\(.*$3"; then
                    return 0
                fi
            fi
        fi
        _n=$((_n + 1))
    done
    if [ "$_saw" = "1" ]; then
        log "端口$1 VLAN判据不通过(pvid≠$2 或缺成员 $3), 实际: ${_seen:-<空>}"
        return 1
    fi
    return 2
}

# 校验单口 egress 文本段是否含全部 LAN 对端且不含 WAN(50)
# 参数: <lgport> <egress_show 完整输出>
# 返回: 0=健康  1=确认漂移(读到了该口段但缺对端或含50)  2=未读到该口段(不可用)
check_egress_in_buf() {
    _p=$1
    _buf=$2
    _blk=$(printf '%s\n' "$_buf" | awk -v p="$_p" '
        $1 == p && index($0, "[Egress Allow Ports]") { inb=1; print; next }
        inb && ($0 ~ /^value =/ || $0 ~ /^\[   end/ || $0 ~ /^\.\.\./ || $0 ~ /^>> /) { inb=0; exit }
        inb { print }
    ')
    [ -n "$_blk" ] || return 2
    # 必须包含 CPU0(800) 作为有效段哨兵, 避免半截输出误判
    echo "$_blk" | grep -Eq '^[[:space:]]*800[[:space:]]+\(' || return 2
    # 绝不允许 WAN(50) 出现在 LAN 口 egress 中
    if echo "$_blk" | grep -Eq '^[[:space:]]*50[[:space:]]+\('; then
        return 1
    fi
    for _peer in $LAN_LGPORTS; do
        [ "$_peer" = "$_p" ] && continue
        echo "$_blk" | grep -Eq "^[[:space:]]*${_peer}[[:space:]]+\(" || return 1
    done
    return 0
}

replay_port_vlan() {
    _p=$1
    if [ "$_p" = "50" ]; then
        USHELL_QUIET=0.3 timeout -t 10 python2 "$DATA/bin/ushell_client.py" "$HWM" print_fifo debug \
            "esw_port_vlan_del 50,15" \
            "esw_port_vlan_del 50,16" \
            "esw_port_vlan_add 50,100,1" \
            "esw_port_pvid_set 50,100,0" \
            not_debug not_print_fifo >>"$LOG" 2>&1
    else
        USHELL_QUIET=0.3 timeout -t 10 python2 "$DATA/bin/ushell_client.py" "$HWM" print_fifo debug \
            "esw_port_enable_set $_p,1" \
            "esw_port_vlan_del $_p,15" \
            "esw_port_vlan_add $_p,100,1" \
            "esw_port_pvid_set $_p,100,0" \
            not_debug not_print_fifo >>"$LOG" 2>&1
    fi
}

replay_lan_egress_one() {
    _p=$1
    set --
    for _peer in $LAN_LGPORTS; do
        [ "$_peer" = "$_p" ] && continue
        set -- "$@" "esw_port_egress_set $_p,3,$_peer"
    done
    set -- "$@" "esw_port_egress_set $_p,4,50"
    USHELL_QUIET=0.3 timeout -t 10 python2 "$DATA/bin/ushell_client.py" "$HWM" print_fifo debug \
        "$@" not_debug not_print_fifo >>"$LOG" 2>&1
}

if [ "$MODE" = "iface" ]; then WAIT_HWM=1; WAIT_CT=1; WAIT_BR=1; else WAIT_HWM=24; WAIT_CT=36; WAIT_BR=24; fi

# ---------- 1) 交换机侧全量重放 ----------
full_replay() {
    HWM=$(pidof HWM.EXE 2>/dev/null | awk '{print $1}')
    if [ -n "$HWM" ] && [ -f "$DATA/bin/ushell_client.py" ]; then
        _rt=${REPLAY_T:-90}
        USHELL_QUIET=0.35 timeout -t "$_rt" python2 "$DATA/bin/ushell_client.py" "$HWM" \
            print_fifo debug \
            "esw_port_enable_set 10,1" \
            "esw_port_vlan_del 10,15" \
            "esw_port_vlan_add 10,100,1" \
            "esw_port_pvid_set 10,100,0" \
            "esw_mirror_set 800,10,0" \
            "esw_port_enable_set 20,1" \
            "esw_port_vlan_del 20,15" \
            "esw_port_vlan_add 20,100,1" \
            "esw_port_pvid_set 20,100,0" \
            "esw_port_enable_set 30,1" \
            "esw_port_vlan_del 30,15" \
            "esw_port_vlan_add 30,100,1" \
            "esw_port_pvid_set 30,100,0" \
            "esw_port_enable_set 40,1" \
            "esw_port_vlan_del 40,15" \
            "esw_port_vlan_add 40,100,1" \
            "esw_port_pvid_set 40,100,0" \
            "esw_port_enable_set 50,1" \
            "esw_port_vlan_del 50,15" \
            "esw_port_vlan_del 50,16" \
            "esw_port_vlan_add 50,100,1" \
            "esw_port_pvid_set 50,100,0" \
            not_debug not_print_fifo >>"$LOG" 2>&1
        RC1=$?

        USHELL_QUIET=0.35 timeout -t "$_rt" python2 "$DATA/bin/ushell_client.py" "$HWM" \
            print_fifo debug \
            "esw_port_egress_set 10,3,20" \
            "esw_port_egress_set 10,3,30" \
            "esw_port_egress_set 10,3,40" \
            "esw_port_egress_set 10,4,50" \
            "esw_port_egress_set 20,3,10" \
            "esw_port_egress_set 20,3,30" \
            "esw_port_egress_set 20,3,40" \
            "esw_port_egress_set 20,4,50" \
            "esw_port_egress_set 30,3,10" \
            "esw_port_egress_set 30,3,20" \
            "esw_port_egress_set 30,3,40" \
            "esw_port_egress_set 30,4,50" \
            "esw_port_egress_set 40,3,10" \
            "esw_port_egress_set 40,3,20" \
            "esw_port_egress_set 40,3,30" \
            "esw_port_egress_set 40,4,50" \
            "esw_port_egress_set 50,4,10" \
            "esw_port_egress_set 50,4,20" \
            "esw_port_egress_set 50,4,30" \
            "esw_port_egress_set 50,4,40" \
            not_debug not_print_fifo >>"$LOG" 2>&1
        RC2=$?
        log "交换机侧全量重放完成 rc_vlan=$RC1 rc_egress=$RC2 (HWM pid $HWM, timeout ${_rt}s)"

        # F8: 以实况校验为准 (批量一次读 + 单口兜底, 控制耗时)
        _chk=$(USHELL_QUIET=0.3 timeout -t 10 python2 "$DATA/bin/ushell_client.py" "$HWM" \
            print_fifo debug \
            "esw_port_vlan_show 10" "esw_port_vlan_show 20" \
            "esw_port_vlan_show 30" "esw_port_vlan_show 40" \
            "esw_port_vlan_show 50" \
            not_debug not_print_fifo 2>&1)
        _all_ok=1
        _any_unavail=0
        for _p in $ALL_LGPORTS; do
            if printf '%s\n' "$_chk" | grep -Eq "^[[:space:]]*${_p}[[:space:]]+\(.*pvid=100([^0-9]|\$).*\[[[:space:]]*100:untag\]"; then
                continue
            fi
            port_vlan_ok "$_p" 100 "100:untag"; _r=$?
            if [ "$_r" = "2" ]; then
                _all_ok=0; _any_unavail=1
            elif [ "$_r" != "0" ]; then
                _all_ok=0
            fi
        done
        if [ "$_all_ok" = "1" ]; then
            mkdir -p "$(dirname "$FULLMARK")" 2>/dev/null
            echo "$HWM" >"$FULLMARK" 2>/dev/null
            log "端口 10/20/30/40/50 实况校验通过, 写入完成标记 (HWM pid $HWM)"
        elif [ "$_any_unavail" = "1" ]; then
            log "部分端口实况判据不可用, 不写标记, 下轮再试"
        else
            log "部分端口实况校验未通过, 不写标记"
        fi
        return 0
    fi
    log "跳过交换机侧: HWM=${HWM:-未运行} client=$( [ -f "$DATA/bin/ushell_client.py" ] && echo ok || echo missing )"
    return 1
}

if [ "$MODE" != "iface" ]; then
    i=0
    while [ $i -lt $WAIT_HWM ]; do
        HWM=$(pidof HWM.EXE 2>/dev/null | awk '{print $1}')
        [ -n "$HWM" ] && break
        i=$((i + 1)); sleep 5
    done
    rm -f "$FULLMARK" 2>/dev/null
    full_replay
fi

# ---------- 2) 容器侧 ----------
i=0
while [ $i -lt $WAIT_CT ]; do
    CPID=$(timeout -t 15 docker inspect -f '{{.State.Pid}}' openwrt 2>/dev/null)
    [ -n "$CPID" ] && [ "$CPID" != "0" ] && break
    i=$((i + 1)); sleep 5
done
if [ -z "$CPID" ] || [ "$CPID" = "0" ]; then
    log "openwrt 容器未运行, 退出"
    exit 1
fi
NS="nsenter --net=/proc/$CPID/ns/net --"

if ! $NS ip link show eth19 >/dev/null 2>&1; then
    log "警告: 容器内无 eth19, 跳过 br-lan 桥接 (VLAN 自愈仍继续)"
    HAVE_ETH19=0
else
    HAVE_ETH19=1
fi

# ---- iface 模式: 交换机侧自愈 (60s 一次批量探测, 正常约 3-4s) ----
if [ "$MODE" = "iface" ]; then
    NOW=$(date +%s)
    HWM=$(pidof HWM.EXE 2>/dev/null | awk '{print $1}')
    DID_REPLAY=0
    MARKPID=$(cat "$FULLMARK" 2>/dev/null)
    if [ -n "$HWM" ] && { [ ! -f "$FULLMARK" ] || [ "$MARKPID" != "$HWM" ]; }; then
        RSTAMP=/tmp/panel-port.replaystamp
        RLAST=$(cat "$RSTAMP" 2>/dev/null || echo 0)
        case "$RLAST" in ''|*[!0-9]*) RLAST=0 ;; esac
        if [ $((NOW - RLAST)) -ge 300 ]; then
            echo "$NOW" >"$RSTAMP" 2>/dev/null
            log "全量交换机侧重放需补做 (标记='$MARKPID' 当前HWM=$HWM)"
            REPLAY_T=15
            full_replay
            DID_REPLAY=1
        fi
    fi
    if [ "$DID_REPLAY" = "0" ]; then
        STAMP=/tmp/panel-port.swstamp
        LAST=$(cat "$STAMP" 2>/dev/null || echo 0)
        case "$LAST" in ''|*[!0-9]*) LAST=0 ;; esac
        if [ $((NOW - LAST)) -ge 60 ]; then
            echo "$NOW" >"$STAMP" 2>/dev/null
            if [ -n "$HWM" ] && [ -f "$DATA/bin/ushell_client.py" ]; then
                # 单次批量查 VLAN(10/20/30/40/50) + Egress(10/20/30/40)
                _batch=$(USHELL_QUIET=0.25 timeout -t 15 python2 "$DATA/bin/ushell_client.py" "$HWM" \
                    print_fifo debug \
                    "esw_port_vlan_show 10" \
                    "esw_port_vlan_show 20" \
                    "esw_port_vlan_show 30" \
                    "esw_port_vlan_show 40" \
                    "esw_port_vlan_show 50" \
                    "esw_port_egress_show 10" \
                    "esw_port_egress_show 20" \
                    "esw_port_egress_show 30" \
                    "esw_port_egress_show 40" \
                    not_debug not_print_fifo 2>&1)

                for _p in $ALL_LGPORTS; do
                    if printf '%s\n' "$_batch" | grep -Eq "^[[:space:]]*${_p}[[:space:]]+\(.*pvid=100([^0-9]|\$).*100:untag"; then
                        continue
                    fi
                    port_vlan_ok "$_p" 100 "100:untag"; _r=$?
                    if [ "$_r" = "1" ]; then
                        log "端口${_p} VLAN 被重置, 重放 VLAN100"
                        replay_port_vlan "$_p"
                    elif [ "$_r" = "2" ]; then
                        log "端口${_p} VLAN 判据不可用 (3 次无输出), 本轮跳过"
                    fi
                done

                for _p in $LAN_LGPORTS; do
                    check_egress_in_buf "$_p" "$_batch"; _er=$?
                    if [ "$_er" = "1" ]; then
                        # 二次单口复核, 避免批量噪声误触发
                        _eg2=$(USHELL_QUIET=0.3 timeout -t 4 python2 "$DATA/bin/ushell_client.py" "$HWM" \
                            print_fifo debug "esw_port_egress_show $_p" not_debug not_print_fifo 2>&1)
                        check_egress_in_buf "$_p" "$_eg2"; _er2=$?
                        if [ "$_er2" = "1" ]; then
                            log "端口${_p} LAN egress 漂移, 重新放行 LAN 对端并隔离 WAN(50)"
                            replay_lan_egress_one "$_p"
                        fi
                    fi
                done
            fi
        fi
    fi

    # 快速检查容器侧: 所有存在的 LAN 口均须在 br-lan 且 isolated=1
    if [ "$HAVE_ETH19" = "1" ]; then
        _need_heal=0
        for _if in $LAN_IFS; do
            $NS ip link show "$_if" >/dev/null 2>&1 || continue
            if ! $NS ip -o link show "$_if" 2>/dev/null | grep -q " master br-lan "; then
                _need_heal=1; break
            fi
            _iso=$(cat "/proc/$CPID/root/sys/class/net/$_if/brport/isolated" 2>/dev/null)
            if [ "$_iso" != "1" ]; then
                _need_heal=1; break
            fi
        done
        [ "$_need_heal" = "0" ] && exit 0
    else
        exit 0
    fi
fi

if [ "$HAVE_ETH19" != "1" ]; then
    log "容器内无 eth19, 本轮不桥接"
    exit 1
fi

# 容器侧桥接 + 强制开启 bridge_slave isolated=on (防 CPU0 FDB 回灌)
$NS ip link set eth19.15 nomaster 2>/dev/null

set_ct_mac_if_diff() {
    _cur=$(cat "/proc/$CPID/root/sys/class/net/$1/address" 2>/dev/null)
    if [ -n "$_cur" ] && [ "$_cur" != "$2" ]; then
        $NS ip link set "$1" address "$2" 2>/dev/null || true
    fi
}
set_ct_mac_if_diff eth19  02:00:00:00:24:00
set_ct_mac_if_diff eth18  02:00:00:00:23:00
set_ct_mac_if_diff eth7   02:00:00:00:18:00
set_ct_mac_if_diff eth100 02:00:00:00:11:00

i=0
while [ $i -lt $WAIT_BR ]; do
    if $NS ip link show br-lan >/dev/null 2>&1; then
        _joined=""
        for _if in $LAN_IFS; do
            $NS ip link show "$_if" >/dev/null 2>&1 || continue
            $NS ip link set "$_if" up 2>/dev/null || true
            $NS ip link set "$_if" master br-lan 2>/dev/null || log "$_if 加入 br-lan 失败"
            _iso=$(cat "/proc/$CPID/root/sys/class/net/$_if/brport/isolated" 2>/dev/null)
            if [ "$_iso" != "1" ]; then
                timeout -t 10 docker exec openwrt env LD_LIBRARY_PATH=/data/pkg/iproute2/lib \
                    /data/pkg/iproute2/ip-full link set dev "$_if" type bridge_slave isolated on 2>/dev/null || \
                    log "警告: $_if 开启 isolated 失败"
            fi
            _joined="$_joined $_if"
        done
        set_ct_mac_if_diff br-lan 02:00:00:00:21:01
        log "容器侧完成:${_joined} (VLAN100, isolated=1) -> br-lan, MAC=02:00:00:00:21:01"
        exit 0
    fi
    i=$((i + 1)); sleep 5
done
log "br-lan 尚未就绪, 下轮重试"
exit 1
