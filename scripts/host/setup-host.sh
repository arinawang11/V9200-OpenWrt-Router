#!/bin/sh
# 宿主侧: 为 openwrt 容器重建网络通道 (幂等, 可反复执行)
# 用法: sh setup-host.sh [容器名, 默认 openwrt]
#
# 通道一: veth 控制通道  192.168.99.1/30 <-- veth --> 192.168.99.2/30
#         容器是 --network none, 这是它访问宿主 8068 的唯一路径
# 通道二: 管理口 macvlan  物理 eth1 (原厂 eth0 macvlan 的父口) 上再挂一个
#         macvlan 直接送进容器 -> OpenWrt 多出一个可用网口, 宿主管理 IP 不受影响
# 通道三: 面板业务口      ETH1=eth19, ETH2=eth18, ETH3=eth7, ETH4=eth100, ETH5=eth16 移入容器

set -e
NAME=${1:-openwrt}
DATA=${DATA:-/var/lib/docker/volumes/openwrt-data/_data}
[ -f "$DATA/etc/v9200.env" ] && . "$DATA/etc/v9200.env"
LAN_CIDR=${LAN_CIDR:-192.168.10.0/24}
FAIL=0

PID=$(docker inspect -f '{{.State.Pid}}' "$NAME" 2>/dev/null || echo 0)
if [ "$PID" = "0" ] || [ -z "$PID" ]; then
    echo "错误: 容器 $NAME 未运行" >&2
    exit 1
fi

# ---- 通道一: veth (幂等) ----
if ip link show veth-ow >/dev/null 2>&1 && \
   docker exec "$NAME" ip link show veth-ow-c >/dev/null 2>&1; then
    :
else
    ip link del veth-ow 2>/dev/null || true
    ip link add veth-ow type veth peer name veth-ow-c
    ip link set veth-ow-c netns "$PID"
    ip addr add 192.168.99.1/30 dev veth-ow 2>/dev/null || true
    ip link set veth-ow up
    if docker exec "$NAME" sh -c '
        ip link set veth-ow-c up
        ip addr add 192.168.99.2/30 dev veth-ow-c 2>/dev/null || true
    '; then
        echo "veth 就绪: 宿主 192.168.99.1 <-> 容器 192.168.99.2"
    else
        echo "错误: veth 容器侧配置失败 (容器未就绪?)" >&2
        FAIL=1
    fi
fi

# ---- 通道二: 管理口 macvlan ----
# 容器重启后旧 netns 销毁, mv-ow 一并消失, 这里重建.
# MAC 固定, 避免每次重建后上游 ARP/交换机表变化.
if docker exec "$NAME" ip link show mv-ow >/dev/null 2>&1; then
    # 容器重启后接口会保留但状态可能回落为 DOWN
    docker exec "$NAME" ip link set mv-ow up 2>/dev/null || true
    :
else
    ip link add mv-ow link eth1 address 40:00:c0:fe:01:11 type macvlan mode bridge
    ip link set mv-ow netns "$PID"
    docker exec "$NAME" ip link set mv-ow up
    echo "mv-ow 就绪: eth1 -> 容器 (MAC 40:00:c0:fe:01:11)"
fi

# ---- 通道三: 面板业务口 ----
# 容器重启/netns 销毁后内核会把物理口退回宿主 netns, 这里重新移入.
for IF in eth19 eth18 eth7 eth100 eth16; do
    if ip link show "$IF" >/dev/null 2>&1; then
        if ip link set "$IF" netns "$PID" 2>/dev/null; then
            echo "$IF 已移入容器"
        else
            echo "警告: $IF 迁移失败" >&2
            FAIL=1
            continue
        fi
    fi
    if docker exec "$NAME" ip link show "$IF" >/dev/null 2>&1; then
        docker exec "$NAME" ip link set "$IF" up 2>/dev/null || true
    else
        echo "警告: 容器内不存在 $IF" >&2
        FAIL=1
    fi
done

# ---- 通道四: 宿主到 LAN 网段的回程路由 ----
# LAN 客户端用 $LAN_CIDR; 宿主回包默认无此路由 (只有 192.254.0.0/16),
# 会导致切 DHCP 后 SSH 失联. 经管理口 eth0 发出, ARP 由容器 proxy_arp 代答.
ip route add "$LAN_CIDR" dev eth0 2>/dev/null || true

# ---- 通道五: 免费电力性能优化 (CPU performance + ice_sw IRQ 分核) ----
# 机房电力免费: 锁定非隔离核 performance (2.2GHz), 并将各面板口硬中断打散出 CPU0,
# 避免 LAN(eth19)/WAN(eth16)/LMT 争抢同一单核 (全热生效、零断流、绝不触碰隔离核 9-15)。
for g in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
    [ -w "$g" ] || continue
    [ "$(cat "$g" 2>/dev/null)" = "performance" ] || echo performance > "$g" 2>/dev/null || true
done
pin_irq() {
    _pat=$1; _cpu=$2
    _irq=$(grep -E "ice_sw-${_pat}-TxRx-0$" /proc/interrupts 2>/dev/null | head -1 | awk -F: '{print $1}' | tr -d ' ')
    if [ -n "$_irq" ] && [ -w "/proc/irq/$_irq/smp_affinity_list" ]; then
        [ "$(cat "/proc/irq/$_irq/smp_affinity_list" 2>/dev/null)" = "$_cpu" ] ||             echo "$_cpu" > "/proc/irq/$_irq/smp_affinity_list" 2>/dev/null || true
    fi
}
pin_irq eth19  1
pin_irq eth16  2
pin_irq eth18  3
pin_irq eth7   4
pin_irq eth100 5
pin_irq eth1   6

exit $FAIL
