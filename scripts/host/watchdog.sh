#!/bin/sh
# openwrt 容器 watchdog (宿主侧, 由 /mnt/flash/autotest/autostart.sh 拉起)
# 职责: 等 dockerd -> 自愈持久卷/镜像 -> 保证容器运行 -> 重建网络通道 -> 启动服务 -> 巡检
# 环境变量可在启动前覆盖: WATCHDOG_INTERVAL / PAUSE_LIST / SETTLE_SECONDS / WATCHDOG_LOG

NAME=openwrt
IMG=openwrt:base
VOL=openwrt-data
DATA=/var/lib/docker/volumes/openwrt-data/_data
BK1=/mnt/flash/autotest/openwrt-backup
BK2=/mnt/flash/autotest/openwrt-backup-b
# 日志放持久卷: /var/lib/logs 顶层目录会被平台 logrotate 整目录删除.
# 目录一旦消失, 脚本里 "cmd >> $LOG 2>&1" 的重定向失败会让 cmd 整体不执行,
# 自愈逻辑也跟着失效 —— 所以既要换位置, 也要每次写日志前自愈目录.
LOG=${WATCHDOG_LOG:-$DATA/logs/watchdog.log}
LOG_DIR=$(dirname "$LOG")
PIDFILE=/var/run/openwrt-watchdog.pid
INTERVAL=${WATCHDOG_INTERVAL:-15}
SETTLE=${SETTLE_SECONDS:-120}
PAUSE_LIST=${PAUSE_LIST-""}   # 2026-10-30 停用冻结: pause uds 会让 LPM 判定 NFC 未运行并触发 12h 自救重启
HEALTH_EVERY=20   # 20 * 15s = 5 分钟做一次服务健康检查

# 持久卷不可写 (卷被清 / 只读) 时退回 /tmp, 保证 watchdog 本身仍能跑
if ! mkdir -p "$LOG_DIR" 2>/dev/null; then
    LOG=/tmp/openwrt-watchdog.log
    LOG_DIR=/tmp
fi
if ! : >> "$LOG" 2>/dev/null; then
    LOG=/tmp/openwrt-watchdog.log
    LOG_DIR=/tmp
    : >> "$LOG" 2>/dev/null || true
fi

if [ -f "$LOG" ] && [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 1048576 ]; then
    if tail -c 524288 "$LOG" > "$LOG.cut" 2>/dev/null; then
        cat "$LOG.cut" > "$LOG" 2>/dev/null
        rm -f "$LOG.cut" 2>/dev/null
    fi
fi
log() {
    [ -d "$LOG_DIR" ] || mkdir -p "$LOG_DIR" 2>/dev/null
    echo "$(date '+%F %T') $*" >> "$LOG" 2>/dev/null
}

# docker CLI 偶发卡死会让整个巡检循环停摆（外层 autostart 只在退出后重拉，
# 挂住不重拉）。全部调用统一加 180s 超时；import 12MB 镜像最长也就十几秒。
# 注意: 宿主 timeout 是 ZTE BusyBox，必须是 `timeout -t SECS PROG`，
# GNU 风格的 `timeout SECS PROG` 会把秒数当成程序名直接报错。
DOCKER_BIN=$(command -v docker 2>/dev/null || echo /sbin/docker)
docker() { command timeout -t 180 "$DOCKER_BIN" "$@"; }

# ---- 单实例 ----
if [ -f "$PIDFILE" ]; then
    OLD=$(cat "$PIDFILE" 2>/dev/null)
    if [ -n "$OLD" ] && kill -0 "$OLD" 2>/dev/null; then
        log "已有 watchdog 运行 (pid $OLD), 本实例退出"
        exit 0
    fi
fi
echo $$ > "$PIDFILE"

# ---- 1. 等 dockerd 就绪 (最多 10 分钟) ----
i=0
while [ $i -lt 120 ]; do
    docker info >/dev/null 2>&1 && break
    sleep 5
    i=$((i + 1))
done
if ! docker info >/dev/null 2>&1; then
    log "dockerd 10 分钟未就绪, watchdog 退出"
    rm -f "$PIDFILE"
    exit 1
fi
log "dockerd 就绪"

# ---- 2. 自愈: 持久卷/镜像缺失时从 /mnt/flash 备份恢复 ----
# start_dockerd.sh 在检测到 legacy 目录时会 rm -fr /var/lib/docker/*, 这里兜底.
# 备份放在厂商预留目录 autotest 与 TMP 下, 避免被平台清理未知目录时删除.
BK=""
if [ -d "$BK1" ]; then
    BK=$BK1
elif [ -d "$BK2" ]; then
    BK=$BK2
fi

if [ ! -f "$DATA/bin/watchdog.sh" ]; then
    log "持久卷内容缺失"
    if [ -n "$BK" ]; then
        log "从 $BK 恢复"
        docker volume create "$VOL" >/dev/null 2>&1 || true
        mkdir -p "$DATA"
        cp -a "$BK/." "$DATA/" 2>>"$LOG"
    else
        log "警告: 备份目录不存在 ($BK1 / $BK2)"
    fi
fi

# 标签可能被平台清理掉; 此时优先复用运行中容器的镜像重新打标签,
# 避免每次重启都重新 import, 每次多留一份 12MB 悬空镜像.
if ! docker image inspect "$IMG" >/dev/null 2>&1; then
    CUR=$(docker inspect -f '{{.Image}}' "$NAME" 2>/dev/null)
    if [ -n "$CUR" ] && docker image inspect "$CUR" >/dev/null 2>&1; then
        docker tag "$CUR" "$IMG" && log "运行容器镜像复用并重打标签: $IMG <- $CUR"
    fi
fi

if ! docker image inspect "$IMG" >/dev/null 2>&1; then
    TAR=$(ls "$DATA"/openwrt-*-rootfs.tar.gz 2>/dev/null | head -1)
    [ -z "$TAR" ] && [ -n "$BK" ] && TAR=$(ls "$BK"/openwrt-*-rootfs.tar.gz 2>/dev/null | head -1)
    if [ -n "$TAR" ]; then
        log "导入镜像: $TAR"
        docker import "$TAR" "$IMG" >>"$LOG" 2>&1 || log "镜像导入失败"
    else
        log "错误: 无镜像也无 rootfs 包"
    fi
fi

# ---- 3. 主循环 ----
START_TS=$(date +%s)
HEALTH_CNT=0
NEED_STARTUP=1
LAST_NS=""
while true; do
    # 平台可能在任何时刻删掉日志目录, 每轮补齐一次, 避免下面重定向失败
    [ -d "$LOG_DIR" ] || mkdir -p "$LOG_DIR" 2>/dev/null

    # docker restart 过程中不要碰网络配置
    RESTARTING=$(docker inspect -f '{{.State.Restarting}}' "$NAME" 2>/dev/null)
    if [ "$RESTARTING" = "true" ]; then
        sleep 5
        continue
    fi

    # ---- 容器 netns 变更检测 ----
    # docker restart 期间容器始终 Running=true, 下面的 RUNNING 判断捕获不到,
    # 可 netns 已经换新: veth-ow-c / mv-ow / eth16/18/19 / br-lan / tun0 全部消失。
    # 只靠 HEALTH_EVERY(5 分钟) 的兜底重跑, LAN 侧会空窗 5 分钟;
    # 这里比对 netns inode, 一变就置 NEED_STARTUP, 紧接着重跑 startup.sh。
    CPID_NOW=$(docker inspect -f '{{.State.Pid}}' "$NAME" 2>/dev/null)
    NS_NOW=""
    if [ -n "$CPID_NOW" ] && [ "$CPID_NOW" != "0" ]; then
        NS_NOW=$(stat -L -c %i "/proc/$CPID_NOW/ns/net" 2>/dev/null)
    fi
    if [ -n "$NS_NOW" ] && [ -n "$LAST_NS" ] && [ "$NS_NOW" != "$LAST_NS" ]; then
        log "容器 netns 变更 ($LAST_NS -> $NS_NOW), 重跑 startup.sh"
        NEED_STARTUP=1
    fi
    if [ -n "$NS_NOW" ]; then LAST_NS=$NS_NOW; fi

    RUNNING=$(docker inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null)

    if [ "$RUNNING" != "true" ]; then
        if docker inspect "$NAME" >/dev/null 2>&1; then
            log "容器未运行, 执行 docker start"
            docker start "$NAME" >>"$LOG" 2>&1
        else
            log "容器不存在, 重新创建"
            docker run -d --name "$NAME" --network none \
                --cap-add NET_ADMIN --cap-add NET_RAW \
                --sysctl net.ipv4.conf.default.proxy_arp=1 \
                --restart no -v "$VOL:/data" "$IMG" sleep infinity >>"$LOG" 2>&1
        fi
        NEED_STARTUP=1
        HEALTH_CNT=0
        sleep 3
        if sh "$DATA/bin/setup-host.sh" "$NAME" >>"$LOG" 2>&1; then
            if docker exec "$NAME" sh /data/bin/startup.sh >>"$LOG" 2>&1; then
                NEED_STARTUP=0
            else
                log "startup.sh 失败, 下轮重试"
            fi
        else
            log "setup-host.sh 未完成, 下轮重试"
        fi
    else
        # 网络通道幂等补齐 (容器重启后 veth/mv-ow/物理口会消失)
        if sh "$DATA/bin/setup-host.sh" "$NAME" >>"$LOG" 2>&1; then
            if [ "$NEED_STARTUP" = "1" ]; then
                docker exec "$NAME" sh /data/bin/startup.sh >>"$LOG" 2>&1 && NEED_STARTUP=0
            fi
        fi
        HEALTH_CNT=$((HEALTH_CNT + 1))
        if [ $HEALTH_CNT -ge $HEALTH_EVERY ]; then
            # startup.sh 本身幂等, 低频兜底检查服务（静默常规输出，仅异常/动作写日志）
            docker exec -e STARTUP_QUIET=1 -e ARP_STATIC_QUIET=1 "$NAME" sh /data/bin/startup.sh >>"$LOG" 2>&1 || true
            HEALTH_CNT=0
        fi

        # 开机对时 (2026-11-02 恢复, 11-02 晚增加失败重试): CMOS RTC 停在 2021,
        # 开机系统时钟落后数年。bootclock.sh 在容器 netns 内用 HTTP Date 多站点对表。
        # 原来每 boot 只试一次: WAN/DNS 未就绪时会永久停在错时间（TLS、日志、NTP 全错）。
        # 现在只要年份仍 <2024 就每 10 分钟重试一次, 成功后年份变化自动停止;
        # 与 gnss-sync 启动时的拉起并发也安全（clock_probe 用绝对 SETEPOCH 赋值）。
        BOOT_Y=$(date +%Y 2>/dev/null)
        if [ "$NEED_STARTUP" = "0" ] && [ -n "$BOOT_Y" ] && [ "$BOOT_Y" -lt 2024 ] 2>/dev/null; then
            BC_NOW=$(date +%s)
            BC_LAST=$(cat /var/run/bootclock.last 2>/dev/null || echo 0)
            if [ $((BC_NOW - BC_LAST)) -ge 600 ] && ! ps w | grep -q '[b]ootclock.sh'; then
                echo "$BC_NOW" > /var/run/bootclock.last
                touch /var/run/bootclock.done
                sh "$DATA/bin/bootclock.sh" >>"$DATA/logs/bootclock.log" 2>&1 &
                log "bootclock 已后台对时 (年份 $BOOT_Y, 距上次尝试 $((BC_NOW - BC_LAST))s)"
            fi
        fi
    fi

    # 系统稳定后冻结非关键业务容器 (用户已授权; luban 不干预 pause)
    NOW=$(date +%s)
    if [ $((NOW - START_TS)) -ge "$SETTLE" ]; then
        for c in $PAUSE_LIST; do
            P=$(docker inspect -f '{{.State.Paused}}' "$c" 2>/dev/null)
            if [ "$P" = "false" ]; then
                docker pause "$c" >>"$LOG" 2>&1 && log "已冻结 $c"
            fi
        done
    fi

    # 面板口接入: eth16.15(VLAN15) -> br-lan 幂等补齐 (容器重启后重建)
    if [ -x "$DATA/bin/panel-port.sh" ]; then
        sh "$DATA/bin/panel-port.sh" iface >>"$LOG" 2>&1 || true
    fi
    # 用户态 NAT (内核无 netfilter): WAN 接入后自动 DHCP + 转发
    if [ -x "$DATA/bin/nat-up.sh" ]; then
        sh "$DATA/bin/nat-up.sh" >>"$LOG" 2>&1 || true
    fi

    # LPM 自救保活二级守护 (2026-10-30, 用户授权)
    # keepalive 只在 LPM 启动时由 weblmt_utility.sh 拉起一次, 崩溃后无人接管;
    # 这里做幂等兜底: pidfile 缺失或进程已死就重新拉起 (脚本自带 pidfile 守卫, 不会双实例)
    KPIDF=/var/run/lpm_keepalive.pid
    KPID=$(cat "$KPIDF" 2>/dev/null)
    if [ -z "$KPID" ] || ! kill -0 "$KPID" 2>/dev/null; then
        if [ -x /mnt/flash/litedata/lpm_keepalive.py ] && [ -x /usr/bin/python2 ]; then
            /usr/bin/python2 /mnt/flash/litedata/lpm_keepalive.py >/dev/null 2>&1 &
            log "lpm_keepalive 未运行 (pidfile='$KPID'), 已重新拉起"
        fi
    fi

    # GNSS 对时守护 (2026-10-31, 用户授权)
    # 读 gnsssvinfo.txt 新行 -> 校正系统时钟, 并写 /data/run/gnss.json 给 LuCI 用。
    # 日志是间歇写入的, 守护常驻轮询; 脚本自带 pidfile 守卫, 不会双实例。
    GPIDF=/var/run/gnss-sync.pid
    GPID=$(cat "$GPIDF" 2>/dev/null)
    if [ -z "$GPID" ] || ! kill -0 "$GPID" 2>/dev/null; then
        if [ -f "$DATA/bin/gnss-sync.py" ] && [ -x /usr/bin/python2 ]; then
            /usr/bin/python2 "$DATA/bin/gnss-sync.py" >/dev/null 2>&1 &
            log "gnss-sync 未运行 (pidfile='$GPID'), 已重新拉起"
        fi
    fi

    # 离线 GNSS+OCXO 硬件时钟驯服守护 (ptp2sys.py, 独立于 WAN/natd)
    PPIDF=/var/run/ptp2sys.pid
    PPID_CLK=$(cat "$PPIDF" 2>/dev/null)
    if [ -z "$PPID_CLK" ] || ! kill -0 "$PPID_CLK" 2>/dev/null; then
        if [ -f "$DATA/bin/ptp2sys.py" ] && [ -c /dev/ptp0 ] && [ -x /usr/bin/python2 ]; then
            setsid /usr/bin/python2 -u "$DATA/bin/ptp2sys.py" >/dev/null 2>&1 </dev/null &
            log "ptp2sys 未运行 (pidfile='$PPID_CLK'), 已重新拉起"
        fi
    fi

    # IEEE 1588v2 PTP Grandmaster 守护 (ptpgm.py: 只读 PHC 锁相态, 对 br-lan 全 LAN 口发 UDPv4 E2E)
    GPMPID=$(cat /var/run/ptpgm.pid 2>/dev/null)
    if [ -z "$GPMPID" ] || ! kill -0 "$GPMPID" 2>/dev/null; then
        if [ -f "$DATA/bin/ptpgm.py" ] && [ -x "$DATA/bin/ptp4l" ] && [ -f "$DATA/etc/ptp4l.conf" ] && [ -x /usr/bin/python2 ]; then
            setsid /usr/bin/python2 -u "$DATA/bin/ptpgm.py" >/dev/null 2>&1 </dev/null &
            log "ptpgm 未运行 (pidfile='$GPMPID'), 已重新拉起"
        fi
    fi

    # 隔离核分流 (CPU 21-23: natd / PTP+NTP 专核 / 控制面, 幂等无感)
    if [ -f "$DATA/bin/cpu-offload.py" ] && [ -x /usr/bin/python2 ]; then
        /usr/bin/python2 "$DATA/bin/cpu-offload.py" >/dev/null 2>&1 || true
    fi

    # BSP 只读遥测导出 (clockocxolog.txt -> ocxo.json, OptMoni/BspMoni -> optical.json, 按 mtime 缓存)
    if [ -f "$DATA/bin/bsp-telemetry.py" ] && [ -x /usr/bin/python2 ]; then
        /usr/bin/python2 "$DATA/bin/bsp-telemetry.py" >/dev/null 2>&1 || true
    fi

    # 故障检测/广播守护 faultd (2026-11-02): 网页故障条与 ssh banner 的唯一数据源
    FPIDF=$DATA/run/faultd.pid
    FPID=$(cat "$FPIDF" 2>/dev/null)
    if [ -z "$FPID" ] || ! kill -0 "$FPID" 2>/dev/null; then
        if [ -f "$DATA/bin/faultd.py" ] && [ -x /usr/bin/python2 ]; then
            /usr/bin/python2 -u "$DATA/bin/faultd.py" >>"$DATA/logs/faults.log" 2>&1 &
            log "faultd 未运行 (pidfile='$FPID'), 已重新拉起"
        fi
    fi

    # 威胁情报引擎保活 + IOC 每日刷新 (2026-11-13)
    TIB=$DATA/bin/ti_boot.sh
    if [ -f "$TIB" ]; then sh "$TIB" >/dev/null 2>&1; fi

    # Core Switch (Dell OS6) 状态轮询 (60s 一次, 写 $DATA/run/switch.json)
    # 锁目录里的 pid 才是权威持有者; pidfile 可能被旧版脚本的退出清理误删
    SPID=$(cat /var/run/switch_poll.lock/pid 2>/dev/null)
    [ -n "$SPID" ] || SPID=$(cat /var/run/switch_poll.pid 2>/dev/null)
    if [ -z "$SPID" ] || ! kill -0 "$SPID" 2>/dev/null; then
        if [ -f "$DATA/bin/switch_poll.sh" ] && [ -f "$DATA/etc/switch.cred" ]; then
            sh "$DATA/bin/switch_poll.sh" >>"$DATA/logs/switch.log" 2>&1 &
        fi
    fi

    # 绑定地址的 ARP 主动探测 (30s 一轮, 写 $DATA/run/arp-online.txt)。
    # NUD_PERMANENT 条目内核永不探测, 只能自己发 ARP 才知道设备是否在线。
    APID=$(cat /var/run/arp-probe.pid 2>/dev/null)
    if [ -z "$APID" ] || ! kill -0 "$APID" 2>/dev/null; then
        if [ -f "$DATA/bin/arp_probe.sh" ]; then
            sh "$DATA/bin/arp_probe.sh" >>"$DATA/logs/arp-probe.log" 2>&1 &
            log "arp_probe 未运行 (pid='$APID'), 已重新拉起"
        fi
    fi

    # 核心服务存活检查 (2026-11-02): 缺失就重跑 startup.sh, 把恢复时间从
    # HEALTH_EVERY(5 分钟) 提前到 15 s; startup.sh 是幂等的唯一真理来源。
    if [ "$(docker inspect -f '{{.State.Running}}' openwrt 2>/dev/null)" = "true" ]; then
        MISS=$(docker exec openwrt sh -c 'for s in uhttpd dnsmasq ntpd dropbear; do pidof $s >/dev/null 2>&1 || echo $s; done' 2>/dev/null)
        if [ -n "$MISS" ]; then
            log "服务缺失: $MISS, 重跑 startup.sh"
            docker exec "$NAME" sh /data/bin/startup.sh >>"$LOG" 2>&1 || true
        fi
    fi

    # 静态 ARP / DHCP 租约镜像到备份: /api 只写 $DATA/etc，而整卷在开机时
    # 从备份恢复 —— 不同步的话用户配置会在重启后静默消失。
    ARPS=$DATA/etc/arp-static.conf
    if [ -f "$ARPS" ]; then
        for B in "$BK1" "$BK2"; do
            [ -d "$B/etc" ] || continue
            if ! cmp -s "$ARPS" "$B/etc/arp-static.conf" 2>/dev/null; then
                cp -p "$ARPS" "$B/etc/arp-static.conf.new" 2>/dev/null &&
                    mv "$B/etc/arp-static.conf.new" "$B/etc/arp-static.conf" 2>/dev/null &&
                    log "ARP 绑定表已同步到 $B"
            fi
        done
    fi
    DHCPS=$DATA/etc/dhcp-hosts.conf
    if [ -f "$DHCPS" ]; then
        for B in "$BK1" "$BK2"; do
            [ -d "$B/etc" ] || continue
            if ! cmp -s "$DHCPS" "$B/etc/dhcp-hosts.conf" 2>/dev/null; then
                cp -p "$DHCPS" "$B/etc/dhcp-hosts.conf.new" 2>/dev/null &&
                    mv "$B/etc/dhcp-hosts.conf.new" "$B/etc/dhcp-hosts.conf" 2>/dev/null &&
                    log "DHCP 静态租约已同步到 $B"
            fi
        done
    fi
    # 入向端口转发与主配置文件 (v9200.env / dnsmasq-lan.conf / ptp4l.conf) 同理:
    # 修改后自动镜像到双 Flash 备份，重启不丢。
    for CFGF in etc/nat-forward.conf etc/v9200.env etc/dnsmasq-lan.conf etc/ptp4l.conf; do
        CFGS=$DATA/$CFGF
        [ -f "$CFGS" ] || continue
        for B in "$BK1" "$BK2"; do
            [ -d "$B/etc" ] || continue
            if ! cmp -s "$CFGS" "$B/$CFGF" 2>/dev/null; then
                cp -p "$CFGS" "$B/$CFGF.new" 2>/dev/null &&
                    mv "$B/$CFGF.new" "$B/$CFGF" 2>/dev/null &&
                    log "配置文件 $CFGF 已同步到 $B"
            fi
        done
    done

    # 威胁情报 / 隔离 / webui 运行期文件兜底镜像 (2026-11-14)
    # 这些文件会被 ti_update.py(每日刷新) 与人工编辑改动; $DATA 冷启动整卷
    # 从备份恢复, 不在这里兜底就会静默回滚成上次镜像时的版本。
    for TIF in etc/ti-allowlist.conf etc/ti-suspect.conf \
                etc/ti-quarantine-allow.conf \
                ti/block-domains.conf ti/iocs.json ti/block-routes.state \
                ti/quarantine.state ti/.dns-rules.md5; do
        SRC=$DATA/$TIF
        [ -s "$SRC" ] || continue
        for B in "$BK1" "$BK2"; do
            [ -d "$B" ] || continue
            if ! cmp -s "$SRC" "$B/$TIF" 2>/dev/null; then
                mkdir -p "$B/$(dirname "$TIF")" 2>/dev/null
                cp -p "$SRC" "$B/$TIF.new" 2>/dev/null &&
                    mv "$B/$TIF.new" "$B/$TIF" 2>/dev/null &&
                    log "情报/隔离文件 $TIF 已同步到 $(basename "$B")"
            fi
        done
    done

    # 凭据与管理口令: 只能由 Web UI/接口写, 不在上面三个配置之列。
    # 不同步的话, 改完口令一重启就被整卷回滚成旧值（认证断网 / 管理密码“变回去”）。
    # cp -p 保留 600 权限; 只比较与复制, 绝不把内容写进日志。
    # authorized_keys: 公钥只写 $DATA/etc，重启整卷回滚会丢；开机由 autostart.sh
    # 从这里和备份树重建（2026-11-04 用户点名授权接入启动链）。
    for SECF in etc/switch.cred etc/webui.pass etc/authorized_keys; do
        SEC=$DATA/$SECF
        [ -f "$SEC" ] || continue
        for B in "$BK1" "$BK2"; do
            [ -d "$B/etc" ] || continue
            if ! cmp -s "$SEC" "$B/$SECF" 2>/dev/null; then
                cp -p "$SEC" "$B/$SECF.new" 2>/dev/null &&
                    mv "$B/$SECF.new" "$B/$SECF" 2>/dev/null &&
                    log "凭据文件 $SECF 已同步到 $B"
            fi
        done
    done

    # SSH 公钥兜底 (2026-11-04 L4 实测): 平台在 rcS 之后才创建 /home/itran，
    # autostart 那一步开机时可能整段落空。这里每轮(约 20s)比对一次，缺了就补，
    # 也覆盖"平台重建 home 把 .ssh 删掉"的情况。
    if [ -s "$DATA/etc/authorized_keys" ] && [ -d /home/itran ]; then
        if ! cmp -s "$DATA/etc/authorized_keys" /home/itran/.ssh/authorized_keys 2>/dev/null; then
            mkdir -p /home/itran/.ssh 2>/dev/null
            chmod 700 /home/itran/.ssh 2>/dev/null
            if cp "$DATA/etc/authorized_keys" /home/itran/.ssh/authorized_keys.new 2>/dev/null &&
               chmod 600 /home/itran/.ssh/authorized_keys.new 2>/dev/null &&
               mv /home/itran/.ssh/authorized_keys.new /home/itran/.ssh/authorized_keys 2>/dev/null; then
                log "authorized_keys 已重建"
            fi
        fi
    fi

    # 日志封顶 (2027-01-01): 改用 copy-truncate 保住原 inode，避免 natd/faultd/
    # switch_poll 等持续打开追加 FD 的进程写入已删除 inode 造成日志断链和空间泄漏；
    # 补齐 arp-static/faults/ptp2sys/switch/ti 等所有常驻日志，单文件超 1MB 截到 512KB。
    for LF in "$DATA/logs/watchdog.log" "$DATA/logs/nat.log" \
              "$DATA/logs/panel-port.log" "$DATA/logs/bootclock.log" \
              "$DATA/logs/gnss-sync.log" "$DATA/logs/arp-static.log" \
              "$DATA/logs/faults.log" "$DATA/logs/ptp2sys.log" \
              "$DATA/logs/ptpgm.log" "$DATA/logs/cpu-offload.log" "$DATA/logs/switch.log" "$DATA/logs/arp-probe.log" \
              "$DATA/ti/tid.log" "$DATA/ti/update.log" \
              "$DATA/ti/block.log" "$DATA/ti/quarantine.log" "$DATA/ti/engine.log"; do
        [ -f "$LF" ] || continue
        SZ=$(wc -c < "$LF" 2>/dev/null | tr -d ' ')
        case "$SZ" in ''|*[!0-9]*) SZ=0 ;; esac
        if [ "$SZ" -gt 1048576 ]; then
            if tail -c 524288 "$LF" > "$LF.cut" 2>/dev/null; then
                cat "$LF.cut" > "$LF" 2>/dev/null
                rm -f "$LF.cut" 2>/dev/null
            fi
        fi
    done

    # 日志镜像到 flash 备份 (2027-01-01 降磨损): 原先每 5 分钟无条件双份全写 (~2.5 GB/天)。
    # 改为每小时一次、仅在源文件比备份新 (-nt) 时同步、单文件封顶 256KB，flash 写入降 >99%。
    LM_NOW=$(date +%s)
    LM_LAST=$(cat /var/run/logs-mirror.last 2>/dev/null || echo 0)
    case "$LM_LAST" in ''|*[!0-9]*) LM_LAST=0 ;; esac
    if [ $((LM_NOW - LM_LAST)) -ge 3600 ]; then
        echo "$LM_NOW" > /var/run/logs-mirror.last 2>/dev/null
        for B in "$BK1" "$BK2"; do
            [ -d "$B" ] || continue
            mkdir -p "$B/logs" 2>/dev/null
            for LF in "$DATA"/logs/*.log; do
                [ -f "$LF" ] || continue
                LM_DST="$B/logs/$(basename "$LF")"
                # 源文件未更新则跳过，避免无意义擦写 /dev/sdb6
                if [ -f "$LM_DST" ] && ! [ "$LF" -nt "$LM_DST" ]; then
                    continue
                fi
                LM_SZ=$(wc -c < "$LF" 2>/dev/null | tr -d ' ')
                case "$LM_SZ" in ''|*[!0-9]*) LM_SZ=0 ;; esac
                if [ "$LM_SZ" -gt 262144 ]; then
                    tail -c 262144 "$LF" > "$LM_DST.tmp" 2>/dev/null &&
                        mv "$LM_DST.tmp" "$LM_DST" 2>/dev/null
                else
                    cp -p "$LF" "$LM_DST.tmp" 2>/dev/null &&
                        mv "$LM_DST.tmp" "$LM_DST" 2>/dev/null
                fi
            done
        done
    fi

    # 每天一次核对两份 flash 备份（bin/etc/pkg）内容是否漂移。
    # 结果写 backup-drift.txt：空 = 一致；非空 = 有差异，faultd 会报 warning。
    BV_NOW=$(date +%s)
    BV_LAST=$(cat /var/run/backup-verify.last 2>/dev/null || echo 0)
    if [ $((BV_NOW - BV_LAST)) -ge 86400 ]; then
        echo "$BV_NOW" > /var/run/backup-verify.last
        (
            DRIFT=/mnt/flash/autotest/backup-drift.txt
            : > "$DRIFT.tmp" 2>/dev/null
            for SUB in bin etc pkg; do
                [ -d "$BK1/$SUB" ] || continue
                diff -rq "$BK1/$SUB" "$BK2/$SUB" 2>/dev/null |
                    grep -v -E '\.bak|\.new|\.orig' |
                    head -50 >> "$DRIFT.tmp"
            done
            mv "$DRIFT.tmp" "$DRIFT" 2>/dev/null
        ) >/dev/null 2>&1 &
    fi

    # 2026-11-04: 备份树在 sda 侧的镜像（P0-4 缓解）。
    # BK1/BK2/唯一自启入口全在 /dev/sdb6 同一个 1.2G 分区上，三处"备份"只防 sda 坏、
    # 不防 sdb6 坏。sdb6 一坏自动链路就没了，sda 这份是人工恢复点（约 27MB）。
    # 独立 stamp：开机即做一次（文件不存在 -> 0），之后每天一次，不与 drift 共用。
    SB_NOW=$(date +%s)
    SB_LAST=$(cat /var/run/sda-mirror.last 2>/dev/null || echo 0)
    case "$SB_LAST" in ''|*[!0-9]*) SB_LAST=0 ;; esac
    if [ $((SB_NOW - SB_LAST)) -ge 86400 ] && [ -d "$BK1" ]; then
        echo "$SB_NOW" > /var/run/sda-mirror.last 2>/dev/null
        (
            RB=/var/lib/router-backup
            RB_NEW="$RB.new"
            rm -rf "$RB_NEW" 2>/dev/null
            mkdir -p "$RB_NEW" 2>/dev/null
            # 先写临时目录，校验核心文件存在后再换名；失败保留上一份。
            # 注意 mv A B 在 B 已存在时是把 A 挪进 B 里 —— 必须确认旧副本已被移走。
            if cp -a "$BK1/." "$RB_NEW/" 2>/dev/null && [ -f "$RB_NEW/bin/watchdog.sh" ]; then
                rm -rf "$RB.old" 2>/dev/null
                if [ -d "$RB" ] && ! mv "$RB" "$RB.old" 2>/dev/null; then
                    log "备份树镜像: 旧副本无法移走, 放弃本轮"
                    rm -rf "$RB_NEW" 2>/dev/null
                elif [ ! -d "$RB" ]; then
                    if mv "$RB_NEW" "$RB" 2>/dev/null; then
                        rm -rf "$RB.old" 2>/dev/null
                        log "备份树已镜像到 sda: $RB"
                    fi
                fi
            else
                rm -rf "$RB_NEW" 2>/dev/null
                log "备份树镜像到 sda 失败, 保留上一份"
            fi
        ) >/dev/null 2>&1 &
    fi

    sleep "$INTERVAL"
done
