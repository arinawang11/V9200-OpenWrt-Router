#!/bin/sh
# 静态 ARP 绑定地址的在线探测（宿主运行，nsenter 进容器 netns 发 ARP）。
#
# 为什么需要：NUD_PERMANENT 条目内核永不探测、永不变成 REACHABLE/STALE，
# 光看 ip neigh 无法判断绑定主机是否真的在线。这里每 INTERVAL 秒对
# arp-static.conf 里的每个地址发一个 ARP 请求，结果写 $DATA/run/arp-online.txt：
#   # ts=<epoch>
#   <ip> <0|1>
# /api/neigh 读该文件，把 PERMANENT 行目的 online 换成探测结果。
#
# 用法: sh arp_probe.sh          （常驻，watchdog 兜底拉起）
DATA=${DATA:-/var/lib/docker/volumes/openwrt-data/_data}
LOCK=/tmp/arp-probe.lock
PIDF=/var/run/arp-probe.pid
CONF=$DATA/etc/arp-static.conf
OUT=$DATA/run/arp-online.txt
INTERVAL=${ARP_PROBE_INTERVAL:-30}

if mkdir "$LOCK" 2>/dev/null; then
    :
else
    OLD=$(cat "$LOCK/pid" 2>/dev/null)
    if [ -n "$OLD" ] && kill -0 "$OLD" 2>/dev/null; then
        exit 0
    fi
    sleep 2
    OLD=$(cat "$LOCK/pid" 2>/dev/null)
    if [ -n "$OLD" ] && kill -0 "$OLD" 2>/dev/null; then
        exit 0
    fi
    STALE="$LOCK.stale.$$"
    if mv "$LOCK" "$STALE" 2>/dev/null; then
        rm -rf "$STALE"
        mkdir "$LOCK" 2>/dev/null || exit 0
    else
        exit 0
    fi
fi
echo $$ > "$LOCK/pid"
echo $$ > "$PIDF"

cleanup() {
    [ "$(cat "$LOCK/pid" 2>/dev/null)" = "$$" ] && rm -rf "$LOCK"
    [ "$(cat "$PIDF" 2>/dev/null)" = "$$" ] && rm -f "$PIDF"
}
trap cleanup EXIT INT TERM

while :; do
    CPID=$(docker inspect -f '{{.State.Pid}}' openwrt 2>/dev/null)
    RD=$(mktemp -d /tmp/arp-probe.XXXXXX 2>/dev/null)

    if [ -z "$RD" ]; then
        sleep "$INTERVAL"
        continue
    fi

    if [ -f "$CONF" ]; then
        while read -r ip mac rest; do
            case "$ip" in ''|\#*) continue ;; esac
            [ -n "$mac" ] || continue
            (
                if [ -n "$CPID" ] && [ -e "/proc/$CPID/ns/net" ] &&
                   nsenter --net=/proc/$CPID/ns/net -- \
                       /bin/arping -c 1 -w 1 -I br-lan "$ip" >/dev/null 2>&1; then
                    echo 1 > "$RD/$ip"
                else
                    echo 0 > "$RD/$ip"
                fi
            ) &
        done < "$CONF"
        wait
    fi

    # 临时文件必须与目标同目录（$DATA 与 /tmp 不同文件系统，跨 FS 的 mv
    # 会退化成复制+截断，读方可能看到半截文件）
    TMP=$DATA/run/arp-online.$$
    printf '# ts=%s\n' "$(date +%s)" > "$TMP"
    if [ -f "$CONF" ]; then
        while read -r ip mac rest; do
            case "$ip" in ''|\#*) continue ;; esac
            [ -n "$mac" ] || continue
            v=$(cat "$RD/$ip" 2>/dev/null)
            [ -n "$v" ] || v=0
            printf '%s %s\n' "$ip" "$v" >> "$TMP"
        done < "$CONF"
    fi
    mv "$TMP" "$OUT" 2>/dev/null
    rm -rf "$RD"

    sleep "$INTERVAL"
done
