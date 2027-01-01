#!/bin/sh
# Core Switch (Dell OS6) 配置执行守护（宿主侧）
#
# 为什么要有这一层: 容器（uhttpd/CGI）到不了交换机的管理网，只有宿主能
# telnet 192.168.10.2。所以 CGI 只往 $DATA/run/switch-cmd 丢一个请求文件，
# 这里有锁地把它翻译成 CLI 下发，再把结果写成同名 .out。
#
# 单实例: 用 mkdir 锁目录（switch_poll.sh 里踩过 pidfile 竞态）。
# 顺序执行: 配置是串行语义，并发下发会互相覆盖。
DATA=${DATA:-/var/lib/docker/volumes/openwrt-data/_data}
SPOOL=$DATA/run/switch-cmd
# 备份放 etc/ 而不是 run/: 整卷在开机时从 /mnt/flash 备份恢复, run/ 下的东西
# 重启即消失（2026-11-04 冷启动实测 15 份 running-*.txt 全丢）。放 etc/ 后由
# switch_cfgd.py 再镜像到 BK1/BK2, 重启才能跟着整卷一起回来。
BACKUP=$DATA/etc/switch-backup
LOCK=/var/run/switch_cfgd.lock
LOG=${SWITCH_CFGD_LOG:-$DATA/logs/switch-cfg.log}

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

cleanup() {
    [ "$(cat "$LOCK/pid" 2>/dev/null)" = "$$" ] && rm -rf "$LOCK"
}
# TERM 必须显式退出，否则 kill 之后进程删掉锁继续跑，会和新建实例并存
trap cleanup EXIT
trap 'cleanup; exit 0' INT TERM

mkdir -p "$SPOOL" "$BACKUP" 2>/dev/null
[ -f "$DATA/etc/switch.cred" ] || { echo "$(date '+%F %T') 缺少 switch.cred，退出" >>"$LOG"; exit 1; }

while true; do
    for f in "$SPOOL"/*.req; do
        [ -f "$f" ] || continue
        ID=$(basename "$f" .req)
        echo "$(date '+%F %T') 执行 $ID" >>"$LOG"
        /usr/bin/python2 -u "$DATA/bin/switch_cfgd.py" \
            "$DATA/etc/switch.cred" "$f" "$SPOOL/$ID.out" "$BACKUP" >>"$LOG" 2>&1
        rm -f "$f"
    done
    sleep 1
done
