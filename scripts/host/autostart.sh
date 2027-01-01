#!/bin/sh
# V9200 开机扩展点: 由 /sbin/initdps.sh 在 rcS 启动链中调用
# 只做一件事: 后台拉起 openwrt watchdog, 不阻塞启动
# 注意: 本文件位于 /mnt/flash (持久 ext4), 设备重启不丢失

DATA=/var/lib/docker/volumes/openwrt-data/_data
BK1=/mnt/flash/autotest/openwrt-backup
BK2=/mnt/flash/autotest/openwrt-backup-b
# 日志与 watchdog 一致放持久卷: /var/lib/logs 顶层会被平台 logrotate 整目录删除,
# 目录消失后 ">> $LOG" 的重定向会让该命令整体不执行 (含下面的后台拉起)
LOG=${WATCHDOG_BOOT_LOG:-$DATA/logs/boot.log}
LOG_DIR=$(dirname "$LOG")

if ! mkdir -p "$LOG_DIR" 2>/dev/null; then
    LOG=/tmp/openwrt-boot.log
    LOG_DIR=/tmp
fi
if ! : >> "$LOG" 2>/dev/null; then
    LOG=/tmp/openwrt-boot.log
    LOG_DIR=/tmp
    : >> "$LOG" 2>/dev/null || true
fi

# 2026-11-04: 时区必须抢在 watchdog/服务之前补上。
# 链路是 /etc/localtime -> /zone/etc/localtime -> /zone/usr/share/zoneinfo/defaultzone,
# 而 defaultzone 由平台在开机约 6 分钟后才生成。这 6 分钟里所有日志按 UTC 写;
# 更糟的是 natd 是静态链接, 启动时 localtime_r() 取一次就缓存, 于是永久留 UTC。
# 持久卷/备份里存一份, 开机先补上, 让 natd 起来时就能拿到正确的时区。
TZSRC=""
for CAND in "$BK1/etc/defaultzone.cst" "$BK2/etc/defaultzone.cst" "$DATA/etc/defaultzone.cst"; do
    [ -f "$CAND" ] && { TZSRC=$CAND; break; }
done
if [ ! -f /zone/usr/share/zoneinfo/defaultzone ] && [ -n "$TZSRC" ]; then
    cp "$TZSRC" /zone/usr/share/zoneinfo/defaultzone 2>/dev/null \
        && echo "$(date '+%F %T') defaultzone 已预置 (源 $TZSRC)" >> "$LOG"
fi

# 2026-11-04 (用户点名授权): SSH 公钥恢复。
# 宿主 / 是 tmpfs 且主机密钥每次冷启动重建，/home/itran/.ssh 下的 authorized_keys
# 重启即丢，全机没有第二条恢复路径 —— 上架后没有现场，只能口令登录会直接卡死排障。
# 公钥常驻 $DATA/etc 与两份 flash 备份，开机在 sshd 接受连接前重建（0700/0600）。
# ⚠️ 2026-11-04 L4 实测: 平台在本脚本(rcS)之后才创建 /home/<user>，原来那句
# `[ -d /home/itran ]` 会在开机时静默跳过，导致免密登录根本没恢复。这里不再依赖
# 目录已存在，直接 mkdir -p；万一平台随后重建 home，由 watchdog.sh 每轮兜底补写。
SSHSRC=""
for CAND in "$DATA/etc/authorized_keys" "$BK1/etc/authorized_keys" "$BK2/etc/authorized_keys"; do
    [ -s "$CAND" ] && { SSHSRC=$CAND; break; }
done
if [ -n "$SSHSRC" ]; then
    mkdir -p /home/itran/.ssh 2>/dev/null
    chmod 700 /home/itran/.ssh 2>/dev/null
    if ! cmp -s "$SSHSRC" /home/itran/.ssh/authorized_keys 2>/dev/null; then
        cp "$SSHSRC" /home/itran/.ssh/authorized_keys.new 2>/dev/null &&
            chmod 600 /home/itran/.ssh/authorized_keys.new 2>/dev/null &&
            mv /home/itran/.ssh/authorized_keys.new /home/itran/.ssh/authorized_keys 2>/dev/null &&
            echo "$(date '+%F %T') authorized_keys 已重建 (源 $SSHSRC)" >> "$LOG"
    fi
fi

# 外层守护: watchdog 异常退出时 30 秒后重启 (watchdog 自带单实例锁)
# 持久卷被清时回退到 /mnt/flash 备份副本, watchdog 自己会再从备份恢复持久卷
(
    # 绝不允许 exit: 一旦退出, watchdog 与 keepalive 整条链永久消失且不自愈
    # (2026-10-28 事故: SFTP put 丢了 +x 位 -> [ -x ] 失败 -> exit 0)
    DELAY=30
    while true; do
        RAN=""
        for CAND in "$DATA/bin/watchdog.sh" "$BK1/bin/watchdog.sh" "$BK2/bin/watchdog.sh"; do
            [ -f "$CAND" ] || continue
            if [ -x "$CAND" ]; then
                "$CAND"
            else
                echo "$(date '+%F %T') $CAND 不可执行(权限位丢失?), 用 sh 兜底" >> "$LOG"
                sh "$CAND"
            fi
            RAN="$CAND"
            break
        done
        if [ -z "$RAN" ]; then
            echo "$(date '+%F %T') watchdog 与备份均不存在, ${DELAY}s 后重试" >> "$LOG"
            sleep "$DELAY"
            DELAY=$((DELAY * 2))
            [ "$DELAY" -gt 300 ] && DELAY=300
            continue
        fi
        DELAY=30
        sleep 30
    done
) >>"$LOG" 2>&1 &

echo "$(date '+%F %T') watchdog 已拉起 (pid $!)" >>"$LOG"
# 面板口(lgport50 -> 容器 eth16 -> br-lan) 接入: 幂等, 脚本自带 HWM/容器等待
if [ -f "$DATA/bin/panel-port.sh" ]; then
    if [ -x "$DATA/bin/panel-port.sh" ]; then
        ( "$DATA/bin/panel-port.sh" ) >>"$LOG" 2>&1 &
    else
        ( sh "$DATA/bin/panel-port.sh" ) >>"$LOG" 2>&1 &
    fi
    echo "$(date '+%F %T') panel-port 已拉起 (pid $!)" >>"$LOG"
fi

exit 0
