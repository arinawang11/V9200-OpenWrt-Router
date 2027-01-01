# 真机实测与验收记录

[English](en/field-notes.md) | **简体中文**

以下记录来自 V9200（VSWD1，Intel Atom P5962B 24C，CGEL `4.19.82-rt30`，OpenWrt 24.10.8 容器）的历次实机验收。所有真实私网 IP、硬件序列号与设备信息已脱敏。

## 2027-01-01（晚）：隔离核卸载 + BSP 遥测 Web UI + PTP GM 全量验收

| 验收维度 | 实测结果 |
|---|---|
| **隔离核 CPU 卸载（`CPU 21–23`）** | 实测 `PSR` 与 `Cpus_allowed_list`：`natd` 稳定运行在 **`CPU 21`** (`21(actual)`)，授时平面（`ptpgm.py` / `ptp4l` / `ptp2sys.py` / `ntpd`）稳定在 **`CPU 22`** (`22(actual)`)，控制/WebUI 平面（`uhttpd` / `dnsmasq` / `faultd.py` / `gnss-sync.py` / `tid.py` / `switch_poll.py`）稳定在 **`CPU 23`** (`23(actual)`)；二次运行 `cpu-offload.py` 返回 `offload ok (no changes)`，WAN 0% 丢包 |
| **IEEE 1588v2 PTP Grandmaster** | `br-lan` 全 LAN 口真 TAI UDPv4 E2E GM（Domain 0, `clockClass=6`）；实机经核心交换机锁相下联 Intel 硬件 PTP 网卡，稳态 `master offset` 收敛至 **~0.36 µs**、`path delay ~27.5 µs`、`PHC - UTC = +37.000 s` |
| **光模块 / SerDes & OCXO 48h 遥测** | `bsp-telemetry.py` 只读导出 `/api/optical`（实测识别 `ETH1` `SFI 10G` 2 m DAC 无源铜缆、`ETH2` `AUI`、`ETH3/ETH4` `CAUI4/CL91`）与 `/api/ocxo`（48 小时 OCXO DAC 5.21–5.57、晶振温度 32.6–37.7 °C 双轴 SVG 曲线） |
| **只读 SPI Flash 备份** | 通过 `/dev/mtd0ro` 只读流式冷备完整 32 MiB SPI Flash 镜像并完成 SHA-256 逐字节校验（零写入） |
| **开机全量体检** | `verify_boot.sh` **`OK=65, FAIL=0`**，双 Flash 备份（`BK1`/`BK2`）全量一致 |

## 2027-01-01（早）：v2 四口即插即用 LAN + 性能调优 + 降磨损验收

| 验收维度 | 实测结果 |
|---|---|
| **四口标准 LAN** | `ETH1(eth19)`、`ETH2(eth18)`、`ETH3(eth7)`、`ETH4(eth100)` 全部并入 `br-lan` 且 `brport/isolated = 1`；交换芯片侧 `lgport 10/20/30/40` 处于原生 VLAN 100 且两两开启硬件 egress，与 `ETH5(lgport 50 / WAN)` 双向隔离 |
| **插 ETH2 断网根治** | 开启 `bridge_slave isolated on` 后，接入第二口不再发生广播反射毒化 ASIC `CPU0(800)` FDB 的现象，全网不断流 |
| **GNSS + OCXO 授时** | 13–14 颗可见星（GPS + QZSS/北斗，参与解算 7 颗），Fix 5（仅授时模式），`8068` 实时采集（0 s 滞后），`ptp2sys` 偏差 ~0.2 µs |
| **Flash 降磨损** | 日志改为 copy-truncate（保住常驻进程 FD）+ 按小时脏写镜像（单文件封顶 256 KB），DOM 每日擦写量下降 >99% |
| **长期稳定性** | 连续运行 16+ 天零故障，整机功耗 ~97.9 W，CPU 温度 `26.8°C`，内存占用 `45%` |

## 2026-11-28：LAN SSH 只读复核

- 确认 OpenWrt 24.10.8 容器共享原厂 `4.19.82-rt30` 内核，`CONFIG_NETFILTER` 未编译，IPv4 转发开启。
- `wan100@eth16` 为 `UP,LOWER_UP`、MTU 1500、IPv4 `/32`、`rp_filter=1`，默认路由指向 `tun0`。
- `natd` 的两个 `AF_PACKET` 套接字（IPv4 + ARP）正确绑定在 `wan100` 当前 `ifindex` 上。

## 2026-11-17：容器精简验收

- 运行中 Docker 容器由原厂 162 个精简至核心容器运行态，当时 35 项软路由基础检查全部通过。

## 2026-11-04：WAN 从 VLAN 16 迁移至原厂 VLAN 100

- 对比定速实测：自建 VLAN 16 (`eth16.16`) 出向硬顶 **26.9 Mbps**；改用原厂 VLAN 100 平面 + macvlan `wan100@eth16` 后恢复双向千兆线速（**出 920 Mbps / 入 898 Mbps**）。
- 完成两次冷启动复验，确认 `wan100`、`tun0`、默认路由及 LAN/WAN 连通性自动恢复。

## 常用只读巡检命令

在 V9200 宿主一键复核：

```sh
sh /var/lib/docker/volumes/openwrt-data/_data/bin/verify_boot.sh
cat /var/lib/docker/volumes/openwrt-data/_data/run/cpu-offload.json
```

在 OpenWrt 容器内快速查链路与隔离位：

```sh
ip -d link show dev wan100
ip -4 addr show dev wan100
ip -4 route show default
cat /proc/sys/net/ipv4/conf/wan100/rp_filter
for i in eth19 eth18 eth7 eth100; do
    echo "$i isolated=$(cat /sys/class/net/$i/brport/isolated 2>/dev/null)"
done
```
