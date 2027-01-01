# 硬件与端口剖析（ZXRAN V9200 / VSWD1）

[English](en/hardware.md) | **简体中文**

适配的主控交换板为 **VSWD1**，安装在 ZTE ZXRAN V9200 2U 5G BBU 机框的槽位 1。本文基于真机 `lspci`、`dmesg`、`/proc/cmdline`、`/var/lib/logs/BSP/*` 等实测输出与公开硬件规格整理。

## 1. VSWD1 核心硬件规格

| 组件 | 实测规格 | 说明 |
|---|---|---|
| CPU | Intel Atom P5962B（Snow Ridge） | **24 物理核 / 24 线程**（Tremont 架构无超线程）；内核参数设 `isolcpus=16-23`，`CPU 0–15` 运行原厂线程，`CPU 18–23` 完全空闲可供 `cpu-offload.py` 卸载路由/授时/控制面 |
| 内存 | 16 GB DDR4（可用约 15.2 GB） | 运行 OpenWrt + 全部守护 + Web UI + 威胁情报后仅占 ~45% |
| 存储 | 32 GB M.2 SATA SSD（`TS32GMTS400I`）+ 2 GB USB DOM Flash | `/data` 位于 SSD（~29.2 GB）；`/mnt/flash` 位于 DOM 分区，须控制写放大 |
| SPI Flash | 32 MiB（`/dev/mtd0ro`） | 深度折腾前建议只读 `dd` 异机冷备一份原始镜像并核对 SHA-256；**现网核心网关严禁写 SPI Flash** |
| 交换芯片 | **双芯片分工**：`dev=0` 片上集成 100G 交换引擎（`0000:ec:00.0`, `8086:1896`, `E822-X` 交换模式）+ `dev=1` Marvell `98DX8332`（`0000:01:00.0`, `11ab:c81f`） | `ice_sw 0.15.0_rc5_33` 驱动 + `HWM.EXE` 经 ushell 管辖；`dev=0` 直连全部 6 个前面板口，`dev=1` 专司机框背板业务槽 |
| 加密加速 | Intel QAT `c4xxx`（`0000:f4:00.0`） | 32 个加速引擎（800 MHz，`up`）、128 个 VF；默认网关负载下 100% 空闲（`fw_counters` 全零），可用于后续 IPsec/TLS 卸载 |
| 授时硬件 | 板载 u-blox M8 GNSS + OCXO + Si5381/AD9516 + `/dev/ptp0` | 外接有源 SMA 天线后可作离线 Stratum-1 NTP 与 IEEE 1588v2 PTP Grandmaster |
| 硬件看门狗 | EPLD MMIO `0xFE0BF000` | 需保持原厂保活进程运行，超时未喂狗会触发整机硬复位（`faultd.py` 监控 `lpm_keepalive`） |
| 整机功耗 | 实测约 95–100 W（单插 VSWD1 + 交流电源模块） | 220V AC 直插（槽位 5 VPM），风扇由机框自主温控 |

## 2. 双交换芯片拓扑与前面板端口映射（实机核实）

从宿主 `/var/lib/logs/BSP/BspMoni.log` 实测可知，VSWD1 的两颗交换芯片分工明确：

- **`dev=0`（Atom P5962B 片上集成交换引擎，`0000:ec:00.0`）**：管理 **3 组 PHY 共 20 条外部 SerDes Lane** 及 3 条片内高速通道：
  - **`PHY0`（Lane 0–7）**：`ETH4` 100G QSFP28（Lane 0–3）与 `ETH3` 100G QSFP28（Lane 4–7）
  - **`PHY1`（Lane 8–15）**：8×10G（80G 聚合，`IC0_P0..P7`）片间互联至 `dev=1` Marvell 交换芯片
  - **`PHY2`（Lane 16–19）**：`ETH5` 1G（Lane 16）、`DBG/LMT` 1G（Lane 17）、`ETH2` 25G/10G（Lane 18）、`ETH1` 25G/10G（Lane 19）
  - **片内通道**：Port `20` 为 `CPU0`（100G 宿主上联），Port `21`/`22` 为 `QAT1`/`QAT2` 在线加解密通道
- **`dev=1`（Marvell `98DX8332`，`0000:01:00.0`）**：纯机框背板交换机，承接 `IC1_P0..P7`（8×10G 上行至 `dev=0`）、`MS_P0..P3` 以及 5 个业务槽位（`SLOT3/4/6/7/8` × 4 SerDes Lane）与 `SLOT13_P0`。

按前面板丝印从左到右排列：`ETH1(SFP28) · ETH2(SFP28) · ETH3(QSFP28) · ETH4(QSFP28) · ETH5(RJ45) · DBG/LMT(RJ45) · CLK(RJ45) · GNSS(SMA) · USB-C`

| 面板丝印 | 物理形态 | 速率 | 交换机逻辑口 (`lgport`) | `dev=0` PHY / Lane | Linux 接口 | 本方案角色 |
|---|---|---|---|---|---|---|
| **ETH1** | SFP28 | 25G / 10G | `10` (`ABIS1_0`) | `(0,0,19)` · PHY2 Lane 19 | `eth19` | **标准 LAN**（`br-lan`，`isolated=on`） |
| **ETH2** | SFP28 | 25G / 10G | `20` (`ABIS2_0`) | `(0,0,18)` · PHY2 Lane 18 | `eth18` | **标准 LAN**（`br-lan`，`isolated=on`） |
| **ETH3** | QSFP28 | 100G | `30` (`ABIS3_3`) | `(0,0,4..7)` · PHY0 Lane 4–7 | `eth7` | **标准 LAN**（`br-lan`，`isolated=on`） |
| **ETH4** | QSFP28 | 100G | `40` (`ABIS4_0`) | `(0,0,0..3)` · PHY0 Lane 0–3 | `eth100` | **标准 LAN**（`br-lan`，`isolated=on`） |
| **ETH5** | RJ45 | 1G | `50` (`ABIS5_0`) | `(0,0,16)` · PHY2 Lane 16 | `eth16` → `wan100` | **WAN 上行**（macvlan，与 LAN 双向隔离） |
| **DBG/LMT** | RJ45 | 1G | `0` (`DEBUG`) | `(0,0,17)` · PHY2 Lane 17 | `eth1` → `eth0`/`mv-ow` | **带外管理口**（原厂 `192.254.1.16`） |
| **GNSS** | SMA | — | — | — | `8068` + `gnsssvinfo.txt` + `ptp0` | 外接有源天线授时 |
| **USB-C** | USB 3.0 | — | — | — | 纯 Host 口 | 宿主可挂载外部 U 盘/存储 |

> **跨批次提示**：`eth` 编号与 MAC 尾号（端口号 + `0x11`）由驱动按固件版本命名。在另一台设备上部署前，请务必通过 `dmesg`、`/var/lib/logs/BSP/BspMoni.log` 和 `ushell` 核实本机端口映射。

## 3. 为什么不能铲掉原厂系统或刷成标准 NIC 模式？

不少玩家考虑“能否直接刷标准 Linux / OpenWrt 裸机内核，或把 `8086:1896` 切成标准 `E822-C` NIC 模式”——结合双芯片拓扑与驱动现状，答案很明确：

1. **主线 Linux `ice` 驱动不支持 `8086:1896` 交换模式**：离开原厂 CGEL 宿主与 `ice_sw` + `HWM.EXE`，全部前面板业务口与背板交换机都会失联。
2. **标准 NIC 模式存在硬物理通道局限**：标准 NIC 形态只附着单组 8-Lane 100G PHY（`PHY0`）。即使在备用单板上强行切回 NIC 模式，最多也只能触达 `ETH3`/`ETH4`，而位于 `PHY2` 的 **`ETH1`/`ETH2`/`ETH5`/`LMT`** 以及 `PHY1` 通往 Marvell 背板的 80G 链路在硬件拓扑上全部不可达。
3. **结论**：保留原厂宿主负责底层交换面/时钟/电源，并在上层以 Docker 叠加 OpenWrt 软路由，是目前唯一能同时保住**全 6 个前面板口 + 硬件二层线速交换 + GNSS/OCXO 授时 + 机框热管理**的实用方案。

## 4. 25G / 100G 端口性能边界

- **端口间二层硬件交换（ETH1–ETH4 之间）**：开启 ASIC 硬件 egress 矩阵后，东西向流量直接在 `dev=0` 交换芯片内线速转发，不经过 CPU，可逼近端口物理速率。
- **跨三层 / 用户态 NAT 转发（经 `CPU0` → `tun0` → `natd`）**：
  - 原厂基站数据面通过 DPDK / 硬件卸载绕过 Linux 协议栈；而在无 `CONFIG_NETFILTER` 的容器软路由路径下，三层 NAT 流量需经 `AF_PACKET` + `tun0`。
  - 经 `cpu-offload.py` 为 C 版 `natd` 独占隔离核 `CPU 21` 后，千兆乃至数 Gbps NAT 稳定无抖动，但受限于单 `tun0` 队列与用户态拷贝，**无法靠通用软路由路径跑满 25G/100G 线速三层 NAT**。
  - 最均衡的用法：**`ETH1–ETH4` 作为硬件直通高速 LAN，`ETH5`（或高带宽上联）走三层 NAT**。

## 5. 关键硬件坑点与机框扩展槽位

1. **绝不要裸 `devmem` 读写 Marvell BAR（`0000:01:00.0`, `11ab:c81f`）**：该芯片由 `HWM.EXE` 用户态独占，直接访问 BAR 会触发总线挂死导致整机硬复位；所有交换配置一律通过 `ushell_client.py` 经 `HWM.EXE` 接口操作。
2. **EPLD 看门狗（`0xFE0BF000`）**：需保证原厂保活进程持续运行，否则定时触发整机硬复位（`faultd.py` 实时监控 `lpm_keepalive` 状态）。
3. **LMT 管理口硬件白名单**：交换芯片对 LMT 口入向做目的 IP `192.254.1.16/32` 精确放行，外部发往 `mv-ow`（`192.254.1.17`）的单播会被丢弃；日常 SSH/Web 管理请走 LAN 网关地址，LMT 保留原厂 `192.254.1.16` 作应急退路。
4. **板载无 RTC 电池**：VSWD1 原厂未配备 CMOS/RTC 电池，冷启动时系统时间会退回 2021 年，需依靠 `bootclock.sh`（HTTP Date 粗对时）与 `ptp2sys.py` + `gnss-sync.py`（GNSS+OCXO 精驯服）恢复正确时间。
5. **机框其余业务槽位参考**：除槽位 1 的 VSWD1 外，V9200 机框业务槽原厂可插 VBP 基带板或 VGC 通用计算刀片，例如：
   - 早期单槽 **VGC**：4 节点 Intel Atom C3808（单节点 8 GB 内存 + 32 GB 存储 + 板载交换芯片）；
   - 双槽 **VGCd1**（NodeEngine 计算刀片）：单路 **LGA 4189**（三代至强可扩展 Ice Lake-SP）、8 通道蓝色 DDR4 内存槽、板载 AST2500 BMC（前面板 `DBG` 口独立管理，界面与标准服务器一致）、双 25G SFP28（`ETH1`/`ETH2`）、双 M.2 2242 槽、板载水平 PCIe x16 内部扩展槽与 ZTE `ZXDB650` 48V→12V 650W 电源砖。增插大功率计算刀片前务必核实机框 VPM 交流电源模块总功率余量，并检查原厂导风上盖与散热器四颗 T30 锁紧件是否完整。
