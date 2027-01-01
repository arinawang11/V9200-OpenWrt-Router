#!/bin/sh
# 重放 $DATA/etc/arp-static.conf 里的静态 ARP 绑定（webui /api/arp 维护）。
#
# 为什么需要重放：neigh 的 NUD_PERMANENT 条目属于 netns，容器重建即丢失。
# startup.sh 每次启动/换 netns 都会执行，因此挂在那里即可自动恢复。
#
# 用法: sh arp-static.sh [apply]   （默认 apply，幂等）
DATA=${DATA:-/data}
FILE=$DATA/etc/arp-static.conf
DEV=br-lan
LOG=${ARP_STATIC_LOG:-$DATA/logs/arp-static.log}

log() { echo "$(date '+%F %T') $*" >>"$LOG" 2>/dev/null; }

# BusyBox ip 不支持 neigh replace/del，用随 webui 一起部署的 ip-full
IPBIN=$DATA/pkg/iproute2/ip-full
if [ -x "$IPBIN" ]; then
    ipn() { LD_LIBRARY_PATH=$DATA/pkg/iproute2/lib "$IPBIN" "$@"; }
else
    ipn() { ip "$@"; }
fi

[ -f "$FILE" ] || exit 0

# 等 br-lan 建好（startup.sh 段序变化时也不会抢跑）
i=0
while [ "$i" -lt 30 ] && ! ip link show "$DEV" >/dev/null 2>&1; do
    i=$((i + 1))
    sleep 2
done
ip link show "$DEV" >/dev/null 2>&1 || { log "br-lan 不存在, 放弃"; exit 1; }

ok=0
fail=0
while read -r ip mac rest; do
    case "$ip" in ''|\#*) continue ;; esac
    [ -n "$mac" ] || continue
    if ipn neigh replace "$ip" lladdr "$mac" nud permanent dev "$DEV" 2>/dev/null; then
        ok=$((ok + 1))
    else
        fail=$((fail + 1))
        log "失败: $ip $mac"
    fi
done < "$FILE"

if [ "$fail" -gt 0 ] || [ "${ARP_STATIC_QUIET:-0}" != "1" ]; then
    log "重放完成: ok=$ok fail=$fail"
fi
[ "$fail" -eq 0 ]
