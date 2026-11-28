# V9200-OpenWrt-Router

[English](README.md) | **简体中文**

我用一台中兴 V9200 做了软路由。原厂系统和内核都保留，没刷机，也没改分区。OpenWrt 跑在 Docker 里。这是当时留下的笔记和实验脚本，不是一套完整的安装包。

## 这台机器现在用哪套配置

2026 年 11 月 28 日 17:43 UTC，我从 LAN 侧 SSH 进 OpenWrt 24.10.8 看了一眼：`wan100@eth16` 有链路，WAN 地址是 `/32`，默认路由走 `tun0`。容器里没有 `eth16.16`。

物理 WAN 接在 VSWD1 的 ETH5，也就是这台机器上的 `eth16`。交换侧走原厂 VLAN 100；`wan100` 是挂在 `eth16` 上的 macvlan，并不是 Linux 建的 VLAN 100 子接口。[真机记录](docs/field-notes.md)里有这次巡检的细节，也有之前的冷启动和出网记录。这次只查了容器里的状态，没另外测公网连通性。

**仓库里的脚本写于更早的 VLAN 16 实验，别用它们覆盖已经在跑 `wan100` 的设备。**

## 为什么要在用户态做 NAT

容器沿用宿主的内核，而这版原厂内核没编进 `CONFIG_NETFILTER`。OpenWrt 即使装了防火墙或 NAT 工具，也不能补上内核里没有的功能。

最后用的是 `natd`。LAN 的包从 `br-lan` 进来，内核把它转到 `tun0`，`natd` 改好源地址和端口后从 WAN 口发出去。回包由 `natd` 在 WAN 口抓取，查连接表，再经 `tun0` 交回内核送给 LAN 客户端。

一开始 WAN 配的是 `/24`。刚接上能用，过一会儿长连接就断，DNS 也时好时坏。`/24` 多出了一条 WAN 直连路由，有些回包会同时被 `natd` 和内核处理，内核找不到对应的连接就会回 TCP RST。改成 `/32`，让反向路由查到 `tun0`，再在 WAN 口设 `rp_filter=1`，内核就会丢掉自己收到的那一份；`natd` 仍能通过 `AF_PACKET` 抓到包。

还有两个容易误判的地方：手动加上 WAN 地址，不等于 `natd` 也用了静态地址；换设备时，能发包但没回包，也可能是上游还缓存着旧的 MAC。参数和切换时的 ARP 处理写在 [natd 笔记](docs/natd-internals.md)里。

## 硬件和测试环境

我用的是 V9200 机框槽位 1 的 VSWD1 交换板，Intel Atom P5962B，16 GB 内存和 32 GB SSD。ETH1、ETH2 的光口测过 10G；ETH5 是这套配置的千兆 WAN。面板上另外两个 QSFP 口还没有逐一确认，不在这里把它们算作可用端口。

测试时的原厂内核是 `4.19.82-rt30-CGELV7.01.80B2-intel-axxia-standard`，驱动是 `ice_sw 0.15.0_rc5_33`。换了板卡或固件，先看 `dmesg` 里的接口重命名记录，不要照抄这里的 `eth` 编号。[硬件笔记](docs/hardware.md)里还记了电源、指示灯、串口和看门狗。

## 仓库里有什么

- [真机记录](docs/field-notes.md)：VLAN 100 配置、历史验收和只读检查命令。
- [架构说明](docs/architecture.md)：容器和宿主怎么分工，包从哪里进出。
- [natd 笔记](docs/natd-internals.md)：`/32`、静态参数和 ARP 的细节。
- [VLAN 16 部署](docs/deployment.md)和[排障](docs/troubleshooting.md)：只供复现早期 `eth16.16` 实验。

实验脚本需要已有 OpenWrt 容器、LAN 网桥和兼容的 NAT 程序。仓库不含 `natd`、`nat.py`、厂商固件，也不含现网的自启和交换机配置。要在另一台机器上试，先备份原厂分区，再按实际接线和网络改示例配置。

文档和脚本采用 [MIT 许可证](LICENSE)。
