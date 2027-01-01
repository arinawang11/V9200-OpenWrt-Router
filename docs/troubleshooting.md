# 故障排查与真实踩坑录

以下全部来自 V9200 长期服役中实际遇到并定位根因的故障案例，按“现象 → 根因 → 排查/修法”整理。

## 1. 往 ETH2（或 ETH3/ETH4）一插线，全网瞬间断网

- **根因**：ETH1–ETH4 在交换芯片侧共用单一 `CPU0(800)` 上联口。如果 `br-lan` 成员口没有开启 `isolated=on`，Linux 软桥会把 ETH1 学到的广播/未知单播从 ETH2 打回芯片的 `CPU0(800)`，导致交换芯片把全网主机 MAC 错学在 `CPU0` 上，触发水平分割全量丢包。
- **验证与修复**：
  ```sh
  for i in eth19 eth18 eth7 eth100; do
      echo "$i isolated=$(cat /sys/class/net/$i/brport/isolated 2>/dev/null)"
  done
  ```
  必须全部为 `1`。由 `panel-port.sh` 与 `startup.sh` 借助 `/data/pkg/iproute2/ip-full link set dev <if> type bridge_slave isolated on` 自动保证；口间二层直通由交换芯片硬件 egress 矩阵完成。

## 2. LAN 刚通几分钟，随后所有长连接全部超时 / RST

- **根因**：`wan100` 配成了 `/24` 而不是 `/32`。`/24` 会生成 connected 路由，导致内核 `rp_filter` 放行入向回包，内核找不到本地 socket 便狂回 TCP RST。
- **修复**：确保 `wan100` 为 `<WAN_IP>/32`，且宿主经 `nsenter` 写入 `rp_filter=1`、`arp_ignore=1`、`proxy_arp=0`。

## 3. `natd` 进程活着，但 WAN 彻底黑洞（发包无回包）

- **根因 A（`ifindex` 漂移）**：`wan100` 被外部重建后 `ifindex` 变更，而 `natd` 的 `AF_PACKET` 仍绑在旧 `ifindex` 上。`nat-up.sh` v2 已内置 `/proc/<pid>/net/packet` vs `/proc/<CPID>/root/sys/class/net/wan100/ifindex` 比对并自动重启。
- **根因 B（子父口同 MAC）**：`wan100` 若设成与父口 `eth16` 相同的 MAC，内核静默拒绝并保留随机 MAC，导致重启后上游 ARP 失效。请保持 `eth16=02:00:00:00:21:10`、`wan100=02:00:00:00:21:11`。
- **根因 C（旧 `natd` 滞留在废弃 netns）**：`docker restart openwrt` 后若旧 `natd` 未杀，它会把物理口锁死在已废弃的 netns 里。`nat-up.sh` 顶部会在创建 VIF 前优先清理非当前 netns 的旧 `natd`。

## 4. 浏览器打开管理页突然退回 LuCI（自研 Web UI 消失）

- **根因**：容器内 `/www2` 位于 tmpfs，容器重建即丢失。如果 `startup.sh` 未能把 `/data/pkg/webui/www` 拷贝回 `/www2`，`uhttpd` 会回退到 `/www`（LuCI）。
- **检查**：
  ```sh
  docker exec openwrt ls -la /www2/login.html
  docker exec openwrt ps w | grep '[u]httpd'   # 期望看到 -h /www2
  ```

## 5. `nat.log` 或容器日志时间总是慢 8 小时（UTC）

- **根因**：静态链接的 `natd` 启动时调一次 `localtime_r()` 就永久缓存时区，而原厂平台在开机约 6 分钟后才生成 `/zone/usr/share/zoneinfo/defaultzone`。
- **修复**：在 `$DATA/etc/defaultzone.cst` 预置时区文件，`autostart.sh` 抢在服务之前补齐，且 `nat-up.sh` 启动 `natd` 时显式传入 `TZ=CST-8`。

## 6. 传感器数值长期不刷新 / `hwm-power` 报错

- 检查控制通道 `veth-ow` ↔ `veth-ow-c`（`192.168.99.1` ↔ `192.168.99.2`）是否畅通，以及容器内 `hwm-power daemon` 是否在运行、`/etc/config/hwm-power` 中 `host` 是否指向 `192.168.99.1`。

## 7. 日志截断后磁盘不释放或日志停更

- **根因**：用 `mv`/`rm` 轮转日志会导致持续持有打开文件描述符（FD）的守护进程继续写入已删除的 inode。
- **修复**：`watchdog.sh` 已统一采用 **copy-truncate**（`tail -c 524288 log > log.cut && cat log.cut > log && rm log.cut`）保住原 inode。

## 8. 交换机日志环被大量登录审计刷满 / 删除 VLAN 静默失败

- **日志冲满**：不要每次巡检新建 Telnet 短连接，`switch_poll.py` 与 `faultd.py` 均改为复用单条常驻会话。
- **命令错位**：Dell OS6 必须下发 `terminal length 0` 关分页，并在每条命令前排空迟到回显、以缓冲区末尾提示符为结束判据（见 `scripts/monitoring/switch_cfgd.py`）。

## 9. 容器内执行 `ip link add` 或写 `/proc/sys` 报错

- 属预期现象：容器内是 BusyBox `ip` 且 `/proc/sys` 为只读挂载。所有接口创建（`macvlan`）与 `sysctl` 必须从 **V9200 宿主** 通过 `nsenter --net=/proc/<CPID>/ns/net` 执行。
