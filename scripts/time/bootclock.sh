#!/bin/sh
# 开机后把系统时钟对到真值。
#
# 为什么不用 GNSS 日志行做绝对基准（2026-11-01 实测两次踩坑）：
#   ① HWM 的行时间比文件 mtime 稳定滞后约 9 s（缓冲/处理延迟）→ 按 mtime 补偿会多拨 9 s；
#   ② 该日志可能长时间不刷新（实测停了 155 s）→ 按"最后一行"对表会把时钟拨走 155 s。
#   所以绝对时间只认 HTTP Date 多站点求交（clock_probe.py），精度 0.03–0.07 s。
#
# 本机 CMOS RTC 停在 2021 年，每次重启系统时钟固定落后约 165 s，必须开机补一次。
DATA=/var/lib/docker/volumes/openwrt-data/_data
LOG="$DATA/logs/bootclock.log"
NAME=openwrt
MIN=${1:-1.0}
TRIES=12
GAP=15

log() {
    mkdir -p "$DATA/logs" 2>/dev/null
    echo "$(date '+%F %T') $*" >> "$LOG"
}

i=0
while [ "$i" -lt "$TRIES" ]; do
    CPID=$(docker inspect -f '{{.State.Pid}}' "$NAME" 2>/dev/null)
    if [ -n "$CPID" ] && [ -d "/proc/$CPID" ]; then
        OUT=$(nsenter --net="/proc/$CPID/ns/net" -- /usr/bin/python2 \
              "$DATA/bin/clock_probe.py" 20 --step --min="$MIN" 2>&1)
        log "第 $((i + 1)) 次: $(echo "$OUT" | tr '\n' ' ')"
        case "$OUT" in
            *settimeofday*|*"小于阈值"*) exit 0 ;;
        esac
    else
        log "第 $((i + 1)) 次: 容器未就绪"
    fi
    i=$((i + 1))
    sleep "$GAP"
done
log "放弃: $TRIES 次均未成功"
exit 1
