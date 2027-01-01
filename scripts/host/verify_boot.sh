#!/bin/sh
# 重启后的验收体检（只读）。一条命令给出"这套东西是否活下来了"的结论。
#
# 背景: 每次开机 start_dockerd.sh 会清空 /var/lib/docker, watchdog 从
# /mnt/flash/autotest/openwrt-backup 整卷恢复; CMOS RTC 停在 2021 年,
# 系统时钟固定落后约 165 s, 靠 bootclock.sh 用 HTTP Date 对表。
DATA=/var/lib/docker/volumes/openwrt-data/_data
BK1=/mnt/flash/autotest/openwrt-backup
BK2=/mnt/flash/autotest/openwrt-backup-b
OK=0
BAD=0

say() { printf '%s\n' "$*"; }
ok()  { OK=$((OK + 1));   say "  [OK]   $*"; }
bad() { BAD=$((BAD + 1)); say "  [FAIL] $*"; }

say "== 1. 开机信息 =="
say "  uptime: $(cut -d' ' -f1 /proc/uptime) s"
say "  时钟  : $(date '+%F %T %Z')"
say "  RTC   : $(hwclock -r 2>&1 | head -1)"

say "== 2. 卷恢复记录 =="
# 只匹配 watchdog 的卷恢复过程; 直接 grep '恢复' 会误命中 startup.sh 的
# "[startup] root 密码已从持久卷恢复", 与卷回滚无关。
R=$(grep -E '持久卷内容缺失|从 /mnt/flash.*恢复|导入镜像|容器不存在' \
        "$DATA/logs/watchdog.log" 2>/dev/null | tail -4)
[ -n "$R" ] && say "$R" | sed 's/^/  /' || say "  (无恢复记录)"

say "== 3. 进程 =="
ps w | grep '[g]nss-sync' >/dev/null && ok "gnss-sync 在跑" || bad "gnss-sync 未运行"
ps w | grep '[p]tp2sys\.py' >/dev/null && ok "ptp2sys 在跑"    || bad "ptp2sys 未运行"
ps w | grep '[n]atd'      >/dev/null && ok "natd 在跑"      || bad "natd 未运行"
docker exec openwrt sh -c 'ps w | grep -q "[n]tpd"' && ok "容器 ntpd 在跑" || bad "容器 ntpd 未运行"
docker exec openwrt sh -c 'ps w | grep -q "[d]nsmasq -C"' && ok "dnsmasq 在跑" || bad "dnsmasq 未运行"

say "== 4. 配置是否活下来 =="
docker exec openwrt sh -c 'grep -q "42,192.168.10.1" /data/etc/dnsmasq-lan.conf' \
    && ok "dnsmasq option 42 在" || bad "dnsmasq option 42 丢失"
for f in /www/luci-static/resources/view/gnss-status/status.js \
         /usr/share/luci/menu.d/luci-app-gnss-status.json \
         /usr/share/rpcd/acl.d/luci-app-gnss-status.json; do
    docker exec openwrt test -f "$f" && ok "LuCI: $f" || bad "LuCI 缺失: $f"
done
tail -n 50 "$DATA/logs/startup.log" 2>/dev/null | grep -q 'GNSS 页面已安装' \
    && ok "startup.sh 自行装回了 LuCI 页" || say "  (startup.log 未见安装记录, 属正常——页面可能来自镜像层)"

say "== 5. 服务可用性 =="
docker exec openwrt sh -c 'netstat -lunp 2>/dev/null | grep -q ":123 "' && ok "UDP 123 在听" || bad "UDP 123 未监听"
docker exec openwrt sh -c 'netstat -lunp 2>/dev/null | grep -q ":67 "'  && ok "UDP 67 在听"  || bad "UDP 67 未监听"
# uhttpd 的文档根已切到 /www2, LuCI 的 /luci-static/* 不再对外提供 (属预期取舍),
# 因此这里验的是新前端自己的资源。注意路径是 /static/js/app.js 与 /static/css/*,
# 写成 /static/app.js 会 404 —— 2026-11-02 曾因此误判为"前端缺文件"。
docker exec openwrt wget -q -O /dev/null http://192.168.10.1/login.html \
    && ok "新前端 login.html HTTP 200" || bad "login.html 拉取失败"
docker exec openwrt wget -q -O /dev/null http://192.168.10.1/static/js/app.js \
    && ok "前端 JS (/static/js/app.js) 可加载" || bad "前端 JS 404"
docker exec openwrt wget -q -O /dev/null http://192.168.10.1/static/css/style.css \
    && ok "前端 CSS (/static/css/style.css) 可加载" || bad "前端 CSS 404"

say "== 6. 开机对表 =="
LAST=$(grep "^$(date '+%F')" "$DATA/logs/bootclock.log" 2>/dev/null | tail -1)
if [ -n "$LAST" ]; then
    say "  $(echo "$LAST" | cut -c1-118)..."
    echo "$LAST" | grep -qo '步进 [-+][0-9.]* s' && say "  对表结果: $(echo "$LAST" | grep -o '步进 [-+][0-9.]* s')"
    echo "$LAST" | grep -q '小于阈值' && say "  对表结果: 偏差在阈值内, 未步进"
else
    say "  (今日无记录)"
fi
CPID=$(docker inspect -f '{{.State.Pid}}' openwrt 2>/dev/null)
if [ -n "$CPID" ]; then
    RES=$(nsenter --net="/proc/$CPID/ns/net" -- /usr/bin/python2 \
          "$DATA/bin/clock_probe.py" 12 2>&1 | sed -n 's/^中位 offset = \(.*\)/\1/p')
    say "  当前相对真值: $RES"
fi

say "== 7. 三份副本一致性 =="
for f in bin/gnss-sync.py bin/clock_probe.py bin/bootclock.sh bin/startup.sh bin/watchdog.sh \
         bin/panel-port.sh bin/setup-host.sh bin/arp-static.sh bin/faultd.py \
         bin/ptp2sys.py bin/ptpgm.py bin/cpu-offload.py bin/bsp-telemetry.py \
         bin/ti_boot.sh bin/tid.py \
         pkg/hwm-power/files/hwm-power \
         pkg/webui/www/index.html pkg/webui/www/api/_lib.sh pkg/webui/www/api/logout \
         pkg/webui/www/api/sensors pkg/webui/www/api/ntp pkg/webui/www/api/gnss \
         pkg/webui/www/api/ocxo pkg/webui/www/api/optical \
         pkg/webui/www/api/network pkg/webui/www/api/arp pkg/webui/www/api/ti \
         pkg/webui/www/api/switch-cfg \
         pkg/webui/www/login.html pkg/webui/www/api/system pkg/webui/www/api/ports \
         pkg/webui/www/api/neigh pkg/webui/www/api/health pkg/webui/www/static/js/app.js \
         pkg/webui/www/static/css/v9200.css \
         etc/uhttpd/uhttpd.crt etc/webui.pass \
         pkg/gnss-status/luci/htdocs/luci-static/resources/view/gnss-status/status.js; do
    A=$(md5sum "$DATA/$f" 2>/dev/null | cut -d' ' -f1)
    B=$(md5sum "$BK1/$f"  2>/dev/null | cut -d' ' -f1)
    C=$(md5sum "$BK2/$f"  2>/dev/null | cut -d' ' -f1)
    if [ -n "$A" ] && [ "$A" = "$B" ] && [ "$A" = "$C" ]; then
        ok "$f 三处一致"
    else
        bad "$f 不一致 (DATA=${A:-无} BK1=${B:-无} BK2=${C:-无})"
    fi
done

say "== 8. WAN =="
docker exec openwrt ip -4 addr show wan100 2>/dev/null | grep -q '203.0.113.10' \
    && ok "wan100 203.0.113.10/32" || bad "WAN 地址缺失"
docker exec openwrt ip route 2>/dev/null | grep -q '^default' && ok "默认路由在" || bad "默认路由丢失"

say "== 8b. LAN 面板四口 (ETH1-ETH4) =="
for _if in eth19 eth18 eth7 eth100; do
    if docker exec openwrt ip -o link show "$_if" 2>/dev/null | grep -q 'master br-lan'; then
        _iso=$(docker exec openwrt cat "/sys/class/net/$_if/brport/isolated" 2>/dev/null)
        if [ "$_iso" = "1" ]; then
            ok "$_if 已接入 br-lan 且 isolated=1"
        else
            bad "$_if isolated=${_iso:-空} (须为 1 防 CPU0 FDB 回灌)"
        fi
    else
        bad "$_if 未接入 br-lan"
    fi
done

say "== 9. 自研 webui (/www2) =="
# /www2 在容器 tmpfs 上, 容器每次重建都会丢; startup.sh 的 5c 段负责重建。
# 这一节失败 = 浏览器会退回 LuCI, 而 SSH/LAN 全都正常, 极易被误判成"网页坏了"。
if docker exec openwrt test -f /www2/login.html 2>/dev/null; then
    ok "/www2 已重建 (startup.sh 5c 段生效)"
else
    bad "/www2 缺失 -> uhttpd 会退回 LuCI /www"
fi
docker exec openwrt sh -c 'ps w | grep "[u]httpd"' 2>/dev/null | grep -q -- '-h /www2' \
    && ok "uhttpd 文档根 = /www2" || bad "uhttpd 未指向 /www2"
docker exec openwrt wget -q -O - http://192.168.10.1/api/system 2>/dev/null \
    | grep -qE 'unauthorized|hostname' \
    && ok "/api/system 应答正常 (未登录=unauthorized)" || bad "/api/system 无应答"
docker exec openwrt test -s /data/etc/webui.pass 2>/dev/null \
    && ok "webui.pass 在 (登录可校验)" || bad "webui.pass 丢失 (/api/login 必失败)"
docker exec openwrt test -f /data/etc/uhttpd/uhttpd.crt 2>/dev/null \
    && ok "HTTPS 证书在" || bad "HTTPS 证书缺失"

say ""
say "==== 结论: OK=$OK FAIL=$BAD ===="
[ "$BAD" -eq 0 ] || exit 1
