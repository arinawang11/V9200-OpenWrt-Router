# 硬件与端口剖析（ZXRAN V9200 / VSWD1）

适配的主控交换板为 **VSWD1**，安装在 ZTE ZXRAN V9200 2U 5G BBU 机框的槽位 1。

## 1. VSWD1 核心硬件规格

| 组件 | 实测规格 | 说明 |
|---|---|---|
| CPU | Intel Atom P5962B（Snow Ridge） | 24C / 48T（部分核被原厂预留隔离，非隔离核可锁 `performance` 2.2GHz） |
| 内存 | 16 GB（可用约 15.2 GB） | 跑 OpenWrt + 守护 + Web UI + 威胁情报后仅占 ~45% |
| 存储 | 32 GB M.2 SATA SSD（`TS32GMTS400I`）+ 2 GB USB DOM Flash | `/data` 约 29.2 GB；`/mnt/flash` 位于 DOM 分区，须控制写放大 |
| 交换芯片 | **双芯片分工**：`dev=0` Atom P5962B 片上集成交换引擎（PCI `0000:ec:00.0`, `8086:1896`, `E822-X` 交换模式）+ `dev=1` Marvell `98DX8332`（`0000:01:00.0`） | `dev=0` 经 3 组 PHY（共 20 条 SerDes Lane）直连全部 6 个前面板口并与 `dev=1` 经 8×10G（80G）片间互联；`dev=1` 专司机框背板业务槽交换 |
| 加密加速 | Intel QAT `c4xxx`（`0000:f4:00.0`） | 128 个 VF，可配合 VPN / TLS 卸载 |
| 授时硬件 | 板载 u-blox M8 GNSS + OCXO + `ptp0` | 接有源 SMA 天线后可作离线 Stratum-1 NTP 源 |
| 硬件看门狗 | EPLD MMIO `0xFE0BF000` | 往 `0xC8` 交替写 0/1 喂狗，127 分钟不喂触发整机硬复位 |
| 整机功耗 | 实测约 95–100 W（单插 VSWD1 + 交流电源模块） | 220V AC 直插（槽位 5 VPM），风扇由机框自主温控 |

## 2. 前面板完整端口映射（已实机核实）

按前面板丝印从左到右排列：`ETH1(SFP28) · ETH2(SFP28) · ETH3(QSFP28) · ETH4(QSFP28) · ETH5(RJ45) · DBG/LMT(RJ45) · CLK(RJ45) · GNSS(SMA) · USB-C`

| 面板丝印 | 物理形态 | 速率 | 交换机逻辑口 (`lgport`) | 芯片 Block | Linux 接口 | 本方案角色 |
|---|---|---|---|---|---|---|
| **ETH1** | SFP28 | 25G / 10G | `10` (`ABIS1_0`) | `(0,0,19)` · PHY2 Lane 19 | `eth19` | **标准 LAN**（`br-lan`，`isolated=on`） |
| **ETH2** | SFP28 | 25G / 10G | `20` (`ABIS2_0`) | `(0,0,18)` · PHY2 Lane 18 | `eth18` | **标准 LAN**（`br-lan`，`isolated=on`） |
| **ETH3** | QSFP28 | 100G | `30` (`ABIS3_3`) | `(0,0,4..7)` · PHY0 Lane 4–7 | `eth7` | **标准 LAN**（`br-lan`，`isolated=on`） |
| **ETH4** | QSFP28 | 100G | `40` (`ABIS4_0`) | `(0,0,0..3)` · PHY0 Lane 0–3 | `eth100` | **标准 LAN**（`br-lan`，`isolated=on`） |
| **ETH5** | RJ45 | 1G | `50` (`ABIS5_0`) | `(0,0,16)` · PHY2 Lane 16 | `eth16` → `wan100` | **WAN 上行**（macvlan，与 LAN 双向隔离） |
| **DBG/LMT** | RJ45 | 1G | `0` (`DEBUG`) | `(0,0,17)` · PHY2 Lane 17 | `eth1` → `eth0`/`mv-ow` | **带外管理口**（原厂 `192.254.1.16`） |
| **GNSS** | SMA | — | — | — | `gnsssvinfo.txt` + `ptp0` | 外接有源天线授时 |
| **USB-C** | USB 3.0 | — | — | — | 纯 Host 口 | 宿主可挂载外部 U 盘/存储 |

> **跨批次提示与双芯片拓扑补充**：`eth` 编号与 MAC 尾号（IES 端口号 + `0x11`）由板载驱动按固件版本命名。在另一台设备上部署前，请务必通过 `dmesg`、`/var/lib/logs/BSP/BspMoni.log` 和 `ushell` 核实本机端口映射。片上 `dev=0` 的三组 PHY 分布为：`PHY0`（Lane 0–7）承载 `ETH4`/`ETH3` 两路 100G，`PHY1`（Lane 8–15）作为 8×10G `IC0_P0..P7` 互连至 `dev=1` Marvell `98DX8332`，`PHY2`（Lane 16–19）承载 `ETH5`/`LMT`/`ETH2`/`ETH1`。因此若将单板刷回标准 NIC 模式（仅附着单组 8-lane `PHY0`），`ETH1/ETH2/ETH5/LMT` 及背板互联物理上均无法引出——保留原厂交换面架构仍是全口可用的前提。

## 3. 25G / 100G 端口架构与性能边界

很多玩家好奇“面板上有 25G 和 100G 口，当软路由能不能跑满 25G/100G 双向 NAT？”结论分两层：
- **端口间二层硬件交换（ETH1–ETH4 之间）**：开启 ASIC 硬件 egress 矩阵后，东西向流量直接在交换芯片内线速转发，不经过 CPU，可逼近端口物理速率。
- **跨三层 / 用户态 NAT 转发（经 CPU0 → `tun0` → `natd`）**：
  - 原厂基站中，100G QSFP28 口用于前传/回传或基站间高速互联，原厂数据面通过 **DPDK / 硬件卸载** 绕过 Linux 内核协议栈。
  - 在当前无 `CONFIG_NETFILTER` 的容器架构下，三层 NAT 流量需经过 `AF_PACKET` + `tun0`：C 版 `natd` 单核处理能力可轻松跑满千兆甚至数 Gbps，但受限于单 `tun0` 队列与用户态拷贝开销，**不可能靠通用软路由路径跑满 25G/100G 线速三层 NAT**。
  - 把 `ETH1–ETH4` 做成硬件直通 LAN、千兆/万兆出口走三层 NAT，是最均衡且稳定的实用形态。

## 4. 关键硬件坑点

1. **绝不要裸 `devmem` 读写 Marvell BAR（`0000:01:00.0`, `11ab:c81f`）**：该芯片由 `HWM.EXE` 用户态独占，直接访问 BAR 会触发总线挂死导致整机硬复位；所有交换配置一律通过 `ushell_client.py` 走 `HWM.EXE` 的 FIFO 接口。
2. **EPLD 看门狗（`0xFE0BF000`）**：需保证保活进程持续运行，否则定时触发整机重启（`faultd.py` 会实时监控 `lpm_keepalive` 状态）。
3. **LMT 管理口硬件白名单**：ASIC 对 LMT 口入向做目的 IP `192.254.1.16/32` 精确放行，任何外部发往 `mv-ow`（`192.254.1.17`）的单播会被丢弃；因此 SSH 与 Web 管理请走 LAN 网关地址，LMT 仅保留宿主 `192.254.1.16` 作为应急管理口。
4. **CMOS RTC 电池普遍耗尽**：冷启动时系统时间常退回 2021 年，需依靠 `bootclock.sh`（HTTP Date 粗对时）与 `ptp2sys.py` + `gnss-sync.py`（GNSS+OCXO 精驯服）恢复正确时间。
5. **机框其余空槽位参考**：V9200 机框除槽位 1 的 VSWD1 外，其余业务槽位原厂可插 VBP 基带板或 VGC 通用计算刀片（例如早期单槽 4×Atom C3808 的老 VGC，以及双槽标准单路 LGA 4189 三代至强可扩展 + 8 通道 DDR4 + 双 25G + 独立 AST2500 BMC + PCIe x16 的 **VGCd1** NodeEngine 刀片）。若后续往主框增插大功率计算刀片，请务必先确认交流 VPM 电源模块总功率余量并在维护窗口断电安装。
