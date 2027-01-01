# 故障排查与真实踩坑录

[English](en/troubleshooting.md) | **简体中文**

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

- 属预期现象：容器内是 BusyBox `ip` 且 `/proc/sys`、`/sys` 为只读挂载。所有接口创建（`macvlan`）与 `sysctl` 必须从 **V9200 宿主** 通过 `nsenter --net=/proc/<CPID>/ns/net` 执行。

## 10. 给隔离核（`CPU 16–23`）绑多核亲和掩码后进程仍跑在 0–15 核

- **根因**：原厂 CGEL 内核对 `isolcpus=16-23` 有特殊调度行为——当给进程设置跨多颗隔离核的掩码（如 `20-21`）时，`/proc/<pid>/status` 中 `Cpus_allowed_list` 的 `(actual)` 集合会被过滤为空，绑定不生效。
- **修复**：使用**单核绑定**（如 `cpu-offload.py` 中 `natd→21`、授时→`22`、控制面→`23`），绑定后核对 `Cpus_allowed_list` 应显示 `21(actual)`、`PSR=21`。

## 11. 修改 `ice_sw` 网卡 IRQ 亲和后很快又弹回 `CPU 1–5`

- **根因**：宿主原厂平台守护会周期性维持 `ice_sw` 各面板口硬中断在 `CPU 1–5`（`eth19=1, eth16=2, eth18=3, eth7=4, eth100=5`）。脚本如果反复强写 `/proc/irq/*/smp_affinity_list` 只会与原厂进程拉锯造成抖动。
- **修复**：不再写 IRQ 亲和（`cpu-offload.py` 仅做只读快照），把精力集中在将用户态路由/授时/控制面进程迁到 `CPU 21–23` 零干扰隔离核。

## 12. 在 `ice_sw` 上运行标准 `ptp4l` 硬件时间戳报错或无法绑定 `br-lan`

- **根因**：实测 `ice_sw 0.15.0_rc5_33` 交换模式驱动对用户态暴露的 `TX_HARDWARE` 时间戳会卡死返回同一旧值；同时标准 `linuxptp` 遇到 Linux bridge（`br-lan`）会因 `ethtool -T` 探测失败退出且软件模式默认发送 UTC 而不是 TAI。
- **修复**：使用 `patches/linuxptp-4.4-v9200-bridge-tai.patch` 编译 `ptp4l`/`pmc`，配合 `scripts/time/ptpgm.py` 以 `free_running=1` + `serverOnly=1` + `clock_servo=nullf` 只读模式运行在 `br-lan` 上（绝不改写 `/dev/ptp0`）。

## 13. 尝试更换主线 Linux 内核或切标准 NIC 模式后网口全失联

- **根因**：主线内核 `ice` 不支持 `8086:1896` 交换模式；且 VSWD1 前面板 `ETH1/ETH2/ETH5/LMT` 挂在 `dev=0` 的 `PHY2`、背板挂在 `PHY1`，标准 NIC 模式仅能附着单组 `PHY0`，硬件上无法引出其余网口，同时 SyncE 锁相芯片（Si5381）亦由原厂 `HWM.EXE` 独占。详见 [hardware.md](hardware.md) 与 [subsystems.md](subsystems.md)。
