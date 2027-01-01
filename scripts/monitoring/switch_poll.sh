#!/bin/sh
# Core Switch (Dell OS6) 状态轮询守护（宿主侧，由 watchdog 拉起）
# 每 60s 用 telnet 采集一次 show 输出，解析成 $DATA/run/switch.json 供 /api/switch 读取。
# 凭据在 $DATA/etc/switch.cred（两行，600），不出现在命令行。
DATA=${DATA:-/var/lib/docker/volumes/openwrt-data/_data}
PIDFILE=/var/run/switch_poll.pid
LOCK=/var/run/switch_poll.lock
LOG=${SWITCH_POLL_LOG:-$DATA/logs/switch.log}
INTERVAL=${SWITCH_POLL_INTERVAL:-60}

# mkdir 是原子的：pidfile 的 "先检查再写" 有竞态，watchdog 与手工启动
# 同时拉起时会跑出两个采集进程（2026-11-02 实测），故用锁目录。
# 注意两点：① mkdir 成功到 pid 落盘之间有极短窗口，读到空 pid 不能立刻
# 抢占，先等 2s 复核；确认陈旧后也只能 mv 原子改名，rm -rf 会误删别人的锁。
# ② 退出清理必须只删自己的锁/pidfile，否则任一副本退出都会拆掉存活实例的锁。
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
# 写完立刻复核：可能刚才在"mkdir 成功但还没落 pid"的窗口里被别的实例抢走了锁
# （2026-11-04 实测：反复部署 + watchdog 同时拉起，堆出 11 个实例，3 个同时在
#  telnet 交换机）。复核不通过就立刻退，别占着会话。
sleep 0.3
if [ "$(cat "$LOCK/pid" 2>/dev/null)" != "$$" ]; then
    exit 0
fi
echo $$ > "$PIDFILE"

cleanup() {
    [ "$(cat "$LOCK/pid" 2>/dev/null)" = "$$" ] && rm -rf "$LOCK"
    [ "$(cat "$PIDFILE" 2>/dev/null)" = "$$" ] && rm -f "$PIDFILE"
}
# TERM 必须显式退出：trap 只是"执行完继续"，不 exit 的话 kill 之后进程会把锁
# 删掉再接着循环 —— 2026-11-04 就是这么堆出 11 个采集实例的。
trap cleanup EXIT
trap 'cleanup; exit 0' INT TERM

mkdir -p "$DATA/run" 2>/dev/null
[ -f "$DATA/etc/switch.cred" ] || { echo "$(date '+%F %T') 缺少 switch.cred，退出" >>"$LOG"; exit 1; }

while true; do
    # 锁不在自己手上就退出。启动竞态下可能同时活下来两个，靠这一条在下一轮
    # 自动收敛成一个 —— 交换机 telnet 会话有限，采集端绝不能长出多份。
    if [ "$(cat "$LOCK/pid" 2>/dev/null)" != "$$" ]; then
        echo "$(date '+%F %T') 检测到锁已被 pid=$(cat "$LOCK/pid" 2>/dev/null) 持有，本实例退出"
        exit 0
    fi
    # 配置执行守护的自愈挂在这里而不是 watchdog.sh：watchdog 的 md5 在
    # verify_reliability.sh 里被钉死，改动它等于引入一次回归面。
    # switch_cfgd.sh 自己有 mkdir 锁，重复拉起是安全的。
    CFGPID=$(cat /var/run/switch_cfgd.lock/pid 2>/dev/null)
    if [ -z "$CFGPID" ] || ! kill -0 "$CFGPID" 2>/dev/null; then
        if [ -f "$DATA/bin/switch_cfgd.sh" ]; then
            sh "$DATA/bin/switch_cfgd.sh" >>"$DATA/logs/switch-cfg.log" 2>&1 &
            echo "$(date '+%F %T') switch_cfgd 未运行(pid='$CFGPID')，已重新拉起" >>"$LOG"
        fi
    fi
    # 2026-11-04: python 侧改为常驻会话(loop) —— 每轮重新登录会在交换机日志环里
    # 留下 4 条审计记录，实测 53 分钟内 540 条全被这类噪声占满，flap 历史无处可查。
    # 常驻后只登录一次；会话失效由 python 自己关连接再重连。
    # 下面的 sleep 只在本进程异常退出后生效（正常情况 python 不返回），兼作退避。
    /usr/bin/python2 -u "$DATA/bin/switch_poll.py" \
        "$DATA/etc/switch.cred" "$DATA/run/switch.json" loop "$INTERVAL" >>"$LOG" 2>&1
    sleep "$INTERVAL"
done
