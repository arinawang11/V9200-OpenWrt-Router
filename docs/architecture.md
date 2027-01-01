# 架构设计（v2 生产版）

[English](en/architecture.md) | **简体中文**

本文描述当前在 ZTE V9200（VSWD1）上长期服役的 **VLAN 100 + 四口即插即用 LAN + 隔离核卸载 + 用户态 NAT** 完整架构。早期 VLAN 16 (`eth16.16`) 实验记录已归档在 [natd-internals.md](natd-internals.md) 与 [field-notes.md](field-notes.md) 中供对照。

## 1. 总体分层：宿主与 `--network none` 容器

原厂操作系统（CGEL `4.19.82-rt30`）根文件系统为只读/tmpfs，内核未编译 `CONFIG_NETFILTER`。OpenWrt 24.10.8 以 `--network none` 的 Docker 容器形态叠加运行，避免与厂商原厂网络栈及 LMT 管理面冲突：

```text
┌───────────────────────────────────────────────────────────────────────────┐
│ V9200 原厂宿主 (CGEL 4.19.82-rt30, 无 CONFIG_NETFILTER, isolcpus=16-23)     │
│   ├── HWM.EXE (板级监控 :8068 + 交换芯片 ushell 控制面 + GNSS/OCXO 锁相)    │
│   ├── ice_sw (片上交换引擎驱动, 暴露面板业务口与 LMT)                       │
│   ├── autostart.sh -> watchdog.sh (15s 收敛循环 + 双 Flash 备份自愈)         │
│   ├── panel-port.sh (ASIC VLAN 100 + 硬件 LAN egress 矩阵 + 60s 自愈)        │
│   ├── nat-up.sh -> natd / nat.py (通过 nsenter 注入容器 netns, 绑 CPU 21)    │
│   ├── gnss-sync.py + ptp2sys.py + ptpgm.py (授时守护, 绑 CPU 22)             │
│   ├── cpu-offload.py (隔离核 CPU 21-23 幂等分流 + IRQ 只读快照)              │
│   ├── bsp-telemetry.py (只读解析 /var/lib/logs/BSP -> ocxo/optical JSON)     │
│   ├── faultd.py (5s/60s 多源巡检 -> JSON + SSH Banner + Syslog, 绑 CPU 23)   │
│   └── ti_boot.sh / tid.py / tiblock.py / tiquar.py (无 netfilter 安全引擎)   │
│                                                                           │
│   veth-ow (192.168.99.1/30) ◄──────────► veth-ow-c (192.168.99.2/30)      │
│                                                                           │
│  ┌─────────────────────────────────────────────────────────────────────┐  │
│  │ Docker 容器: openwrt (--network none, --cap-add NET_ADMIN/NET_RAW)  │  │
│  │   ├── br-lan (192.168.10.1/24)                                      │  │
│  │   │     ├── eth19  (ETH1, 25G/10G SFP28, isolated=on)               │  │
│  │   │     ├── eth18  (ETH2, 25G/10G SFP28, isolated=on)               │  │
│  │   │     ├── eth7   (ETH3, 100G QSFP28,  isolated=on)                │  │
│  │   │     └── eth100 (ETH4, 100G QSFP28,  isolated=on)                │  │
│  │   ├── wan100@eth16 (ETH5, 1G RJ45, macvlan, /32 + rp_filter=1)      │  │
│  │   ├── mv-ow@eth1   (LMT 复用 macvlan, 192.254.1.17/16)              │  │
│  │   ├── tun0         (169.254.255.1/30, 默认路由出口 -> natd/nat.py)   │  │
│  │   └── 服务: ubusd / rpcd / system-stub / uhttpd(/www2) /            │  │
│  │             dnsmasq / ntpd / dropbear / hwm-power                   │  │
│  └─────────────────────────────────────────────────────────────────────┘  │
└───────────────────────────────────────────────────────────────────────────┘
```

关键设计决策：
- **容器内无 `procd`**：OpenWrt 裸 rootfs 容器不跑 `procd`，所有服务由 `scripts/container/startup.sh` 幂等裸拉起，`system-stub.uc` 向 `ubus` 补齐 `system.board` / `system.info`。
- **宿主 `nsenter` 负责跨命名空间操作**：容器内 BusyBox `ip` 不支持 `type macvlan` / `bridge_slave`，且容器内 `/proc/sys` 与 `/sys` 均为只读挂载，因此 WAN macvlan 创建、sysctl（`rp_filter`/`arp_ignore`）、NAT 启动、PTP GM 绑定 `br-lan` 及安全路由批量下发统一由宿主经 `nsenter --net=/proc/<CPID>/ns/net` 完成。

## 2. 二层架构：ETH1–ETH4 即插即用 LAN 与防回灌设计

早期版本中，往 ETH2 插网线会导致全网瞬间瘫痪，ETH3/ETH4 也处于不可用状态。排查确认的根因如下：

1. **VLAN 100 原生学习域**：V9200 交换芯片上只有原厂 **VLAN 100** 具备完整 `is_learning=1` FDB 学习域。`panel-port.sh` 将前面板 5 个业务口（`lgport 10/20/30/40/50`）全部设为 `pvid=100`、`[100:untag]`。
2. **ASIC 硬件 Egress 矩阵隔离 LAN 与 WAN**：
   - LAN 四口 `{10, 20, 30, 40}` 两两开启硬件 egress（`esw_port_egress_set p,3,peer`），四口间东西向流量直接在交换芯片内线速转发，不经过 CPU。
   - WAN 口 `50` 与 LAN 四口双向移除 egress（`esw_port_egress_set p,4,50` 与 `50,4,p`），同在 VLAN 100 下物理隔离，绝不二层串网。
3. **根治插 ETH2 全网瘫痪的关键：`bridge_slave isolated on`**：
   - ETH1–ETH4 在交换芯片侧共用同一个 CPU 上联逻辑口 `CPU0 (800)`。
   - 如果 Linux 软桥 `br-lan` 允许成员口之间互相转发，当第二口插上线后，软桥会把第一口学到的广播/未知单播从第二口反射回芯片的 `CPU0 (800)`，芯片 FDB 会瞬间把全网主机的 MAC 错学到 `CPU0`，随后因水平分割将所有报文丢弃。
   - **解法**：利用带 `bridge_slave isolated` 支持的 `iproute2`，对 `br-lan` 下所有成员口（`eth19`/`eth18`/`eth7`/`eth100`）全部强制开启 **`isolated=on`**。这样：
     - **客户端 ↔ 网关（`br-lan` 本机协议栈 / NAT / DHCP / NTP / PTP）**：正常通信；
     - **客户端 ↔ 客户端（跨前面板口）**：在交换芯片内直接硬件交换，绝不经过软桥反射回 `CPU0`。

## 3. 数据面（LAN ↔ WAN）与隔离核性能卸载

### 出向（LAN → WAN）
```text
LAN 客户端 -> ETH1..ETH4 -> br-lan (192.168.10.1/24)
  -> 内核路由查找 (含 TI blackhole 路由与隔离策略路由)
  -> default dev tun0 (169.254.255.1/30)
  -> natd / nat.py (AF_PACKET 读 tun0 -> 改写源 IP/端口 + 校验和, 独占 CPU 21)
  -> wan100@eth16 (AF_PACKET 注入, 固定独立 MAC) -> 上游网关
```

### 入向（WAN → LAN）
```text
上游网关 -> ETH5 (eth16) -> wan100 (macvlan, IP/32)
  ├── AF_PACKET 旁路副本 -> natd / nat.py 查表还原目的地址 -> 注入 tun0 -> br-lan -> LAN
  └── 内核协议栈副本 -> /32 无 connected 路由 + rp_filter=1 -> 静默丢弃（不回 TCP RST）
```

### 宿主性能调优与 CGEL 隔离核卸载（`setup-host.sh` + `cpu-offload.py`）
- **主频锁定**：`setup-host.sh` 锁定所有非隔离 CPU 核为 `performance`（2.2 GHz）。
- **网卡硬中断（IRQ）处理原则**：实测宿主原厂平台守护会周期性维持 `ice_sw` 面板网卡硬中断在 `CPU 1–5`（`eth19→1, eth16→2, eth18→3, eth7→4, eth100→5`）。为避免与原厂守护反复拉锯造成中断抖动，`cpu-offload.py` 仅对 IRQ 亲和状态做只读快照；同时容器内 `/sys` 只读挂载（`rps=000000`），与单口独核硬中断搭配无跨核缓存抖动。
- **隔离核分流（`isolcpus=16-23`）**：原厂 3,900+ 个基站线程全挤在 `CPU 0–15`，`CPU 18–23` 完全空闲。实测 CGEL 内核对隔离核存在特殊限制——**若传入多核掩码（如 `20-21`），CGEL 会将 `Cpus_allowed_list` 的 `(actual)` 集合过滤为空；必须使用单核绑定**。`watchdog.sh` 每轮幂等调用 `cpu-offload.py` 将关键用户态进程稳定钉在三颗零干扰物理核上：
  - **`CPU 21`**：`natd` 用户态 NAT 引擎（独占核心，零基站线程竞争）；
  - **`CPU 22`**：实时授时专核（`ptpgm.py` / `ptp4l` / `ptp2sys.py` / `ntpd`，与数据面和 WebUI 彻底隔离）；
  - **`CPU 23`**：控制面与监控（`uhttpd` / `dnsmasq` / `faultd.py` / `gnss-sync.py` / `tid.py` / `switch_poll.py`）。

## 4. 持久化、双备份与 Flash 降磨损机制

V9200 宿主开机脚本 `start_dockerd.sh` 在特定条件下会清空 `/var/lib/docker/*`，且容器根文件系统为 tmpfs。因此持久化链路分三层设计：

1. **开机入口（`/mnt/flash` 持久 ext4）**：`autostart.sh` 在 `rcS` 早期先补齐时区文件 `defaultzone`（避免静态链接的 `natd` 永久缓存 UTC）、恢复 SSH `authorized_keys`，再启动外层死循环守护拉起 `watchdog.sh` 与 `panel-port.sh`。
2. **三副本防漂移**：
   - 运行卷：`/var/lib/docker/volumes/openwrt-data/_data`（容器内 `/data`）
   - 双 Flash 备份：`/mnt/flash/autotest/openwrt-backup` 与 `openwrt-backup-b`（每天对比 diff 写入 `backup-drift.txt`，有漂移则由 `faultd` 告警）
   - 异盘备份：每天镜像一份到 `sda`（`/var/lib/router-backup`），防止 `/dev/sdb6` Flash 单点故障。
3. **日志降磨损**：
   - `watchdog.sh` 采用 **copy-truncate**（`tail > .cut && cat .cut > log`）截断超 1MB 日志，保住常驻进程已打开的 inode FD；
   - Flash 日志镜像改为每小时一次、仅在源文件较新（`-nt`）时同步且单文件封顶 256KB，将原本 ~2.5 GB/天的无效 Flash 擦写压降 >99%。
