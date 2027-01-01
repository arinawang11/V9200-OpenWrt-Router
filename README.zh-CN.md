# V9200-OpenWrt-Router

[English](README.md) | **简体中文**

我手里有台退网的中兴 ZXRAN V9200（1 号槽插的 VSWD1 主控交换板），一直拿它当机柜主力软路由和内网 NTP/PTP 授时源用。整套方案没刷机也没动原厂分区，继续跑原厂 `4.19.82-rt30` 内核（未编 `CONFIG_NETFILTER`），上面套了一个 OpenWrt 24.10.8 容器。

早期的提交记录的是 VLAN 16（`eth16.16`）实验，实测出向被芯片卡死在 27 Mbps。现在主分支上放的是真机长期服役的版本：WAN 走原厂原生 VLAN 100（`wan100` macvlan），前面板 ETH1–ETH4 四个光口做成即插即用 LAN，配合用户态 NAT、GNSS+OCXO 授时和一个自写的轻量 Web 后台。仓库里的真实私网段、口令和个人环境脚本都清干净了，冷重启验收脚本 `verify_boot.sh` 目前 65 项全绿。

## 这台机器现在跑着什么

原厂内核没编 netfilter，在 OpenWrt 里装防火墙或 NAT 插件都没用，所以整套东西按宿主和 `--network none` 容器两边分工跑。

路由和 NAT 这块：出向流量从 `br-lan` 进 `tun0`，在用户态（`scripts/host/nat-up.sh`、`nat.py`，或自编译的静态 C 版 `natd`）改完源地址和端口，再从 `wan100@eth16`（ETH5）发出去。`wan100` 必须配 `/32` 加 `rp_filter=1`，否则内核看到入向回包找不到本地 socket 会狂回 TCP RST。`nat-up.sh` 每 15 秒核对一次 `ifindex` 和 MAC，防止接口重建后 NAT 变成黑洞；入向端口转发写在 `/data/etc/nat-forward.conf`。LAN 这边（`scripts/host/panel-port.sh`、`setup-host.sh`）把 ETH1–ETH4（`eth19`、`eth18`、`eth7`、`eth100`）全放进 `br-lan`，走芯片原厂 VLAN 100。四口之间开了 ASIC 硬件 egress 直通，和 WAN（ETH5 / `lgport 50`）在硬件层面双向隔开。软桥成员口必须全部用 `ip-full` 打开 `isolated=on`。不设这个位的话，往 ETH2 一插线，软桥会把广播反射回芯片 `CPU0` 毒化 FDB，整个局域网当场断网。

平时连带一起跑的其他几块东西：

- 隔离核分流（`scripts/host/cpu-offload.py`）：原厂 CGEL 内核启动带 `isolcpus=16-23`，3900 多个基站线程全挤在 0–15 核，18–23 核基本闲着。脚本用单核绑定把 `natd` 钉在 CPU 21，授时进程钉在 CPU 22，控制面和 WebUI 钉在 CPU 23（CGEL 上给隔离核传多核掩码会被内核过滤为空，只能单核绑）。
- 离线 Stratum-1 NTP 与 PTP（`scripts/time/`、`patches/linuxptp-4.4-v9200-bridge-tai.patch`、`pkg/gnss-status/`）：这块板子压根没装 RTC 电池（冷启动时间会归零回 2021 年），开机先靠 `bootclock.sh` 抓 HTTP `Date` 头粗对时，等板载 u-blox M8 GNSS + OCXO 锁相后再由 `ptp2sys.py` 照着 `/dev/ptp0` 驯服系统时钟（偏差一般在 0.2–0.7 µs）。容器里 BusyBox `ntpd` 听 UDP 123，宿主 `ptpgm.py` 配打过补丁的 `ptp4l` 在 `br-lan` 上以只读模式对外发真 TAI IEEE 1588v2 PTPv2，不碰 `/dev/ptp0` 频偏。
- 传感器、光模块和故障守护（`pkg/hwm-power/`、`scripts/monitoring/faultd.py`、`bsp-telemetry.py`）：通过宿主 `:8068` 读市电电压、整机功耗和 CPU 温度；按 `(mtime, size)` 缓存只读解析 `/var/lib/logs/BSP/` 里的日志，在网页上看 ETH1–ETH4 光模块 DDM / SerDes 状态和最近 48 小时 OCXO 曲线；`faultd.py` 定时巡检并同步到网页顶栏、SSH 登录 Banner 和内网 Syslog。
- 无 iptables 的威胁情报拦截（`scripts/security/`）：每天拉 Spamhaus DROP / Feodo C2 等列表，用 `ip -force -batch` 一两秒灌进内核 `blackhole` 路由（9000 多条），再配 `dnsmasq` 域名黑洞和基于 `ip rule` + 独立路由表 `300+N` 的单机隔离。
- 独立 Web 管理台（`pkg/webui/`）：纯 HTML/CSS/JS 加 BusyBox CGI，不用前端构建、不引外部 CDN、也不含他厂图标。能看仪表盘、端口（含光模块/SerDes）、可选 Dell OS6 交换机状态（配 600 权限 `switch.cred` 启用）、Network/ARP 和网页改 WAN、DHCP、Time/GNSS（星空图 + PTP GM + OCXO 48h 曲线）、Services、Security 和 System。
- 冷重启自愈和护盘（`autostart.sh`、`watchdog.sh`、`startup.sh`、`verify_boot.sh`）：原厂 `start_dockerd.sh` 开机有时会清空 `/var/lib/docker`，所以整卷同步了两份到 Flash（`/mnt/flash/autotest/openwrt-backup{,-b}`）外加每天一份到 `sda`。日志改成了 copy-truncate 截断、每小时只同步有更新的文件，免得把 2 GB USB DOM 写穿。

## 怎么装

不用手工一个个拷脚本。找根网线插到前面板 **LMT 口**（`192.254.1.16`，电脑配 `192.254.1.10/16`）直接跑安装器就行，原厂 LMT 地址全程不会动，留着当救砖退路。

### 新机还没联网（先在电脑上打离线包）

在有网的电脑上（Linux / macOS / Windows Git Bash）跑一下打包脚本，它会自动拉取官方 OpenWrt `24.10.8` rootfs、`ip-full` 和 `uloop.so`，打成一个大约 6 MB 的包：

```sh
git clone https://github.com/arinawang11/V9200-OpenWrt-Router.git
cd V9200-OpenWrt-Router
sh scripts/host/prepare-bundle.sh
```

把网线插回 V9200 的 LMT 口，传上去跑 `install.sh`（也可以直接在上面那步加 `--deploy root@192.254.1.16 -- --yes` 一步推完）：

```sh
scp v9200-offline-bundle.tar.gz root@192.254.1.16:/tmp/
ssh root@192.254.1.16 'tar -xzf /tmp/v9200-offline-bundle.tar.gz -C /tmp && sh /tmp/v9200-openwrt-router/install.sh'
```

加 `--yes` 会直接按默认值装：LAN `192.168.10.1/24`、WAN `DHCP`、网页初始账密 `admin` / `v9200admin`。

### V9200 宿主已经能联网

```sh
sh install.sh
# 或者跳过交互直接用默认配置：
sh install.sh --yes --admin-pass YourStrongPass
```

### 装完以后

1. 电脑或交换机随便插前面板 `ETH1`–`ETH4` 哪个口，DHCP 会分 `192.168.10.100–200`。
2. 浏览器打开 `http://192.168.10.1`（或 HTTPS），用 `admin` 登录。
3. 上级网线插进 `ETH5`，到 **Network** 页改 DHCP 或静态 IP/DNS/MTU，再去 **System** 页把默认密码改了。
4. 断电重启后想确认有没有哪项没起来，在宿主跑一遍 `sh /var/lib/docker/volumes/openwrt-data/_data/bin/verify_boot.sh` 就能看到明细。

不同批次 VSWD1 或不同固件版本，`eth` 编号有可能不一样。动手前最好对照 [docs/hardware.md](docs/hardware.md) 看一眼本机 `dmesg`；想手工一步步折腾的话看 [docs/deployment.md](docs/deployment.md)。

## 目录里放了什么

```text
├── install.sh               # 宿主侧安装向导（支持交互和 --yes）
├── configs/                 # 配置模板（v9200.env、dnsmasq、静态 ARP、DNAT、ptp4l、switch.cred）
├── patches/                 # linuxptp 4.4 补丁（给 br-lan 软件时间戳注入真 TAI）
├── docs/                    # 中英双语文档（中文在 docs/*.md，英文在 docs/en/*.md）
│   ├── architecture.md      # 宿主/容器架构、VLAN 100 + isolated=on 防回灌、CPU 21–23 分流
│   ├── hardware.md          # VSWD1 双交换芯片 PHY/Lane 拓扑、NIC 模式局限、QAT、VGCd1
│   ├── natd-internals.md    # 为什么必须 /32 + rp_filter=1、ifindex 校验、DNAT
│   ├── subsystems.md        # GNSS+OCXO NTP/PTP/SyncE 边界、BSP 遥测、faultd、TI、Web UI
│   ├── deployment.md        # 手工部署、SPI 只读冷备、双 Flash 备份与回滚
│   ├── field-notes.md       # 历次真机验收记录（verify_boot OK=65 FAIL=0）
│   ├── troubleshooting.md   # 踩过的坑（插 ETH2 断网、CGEL 隔离核、ptp4l、ifindex、UTC 等）
│   └── en/                  # 对应英文版
├── scripts/
│   ├── host/                # autostart、watchdog、setup-host、panel-port、nat、cpu-offload、verify_boot
│   ├── container/           # startup、system-stub、arp-static、persist-root-hash
│   ├── time/                # gnss-sync、ptp2sys、ptpgm、bootclock
│   ├── monitoring/          # faultd、faultctl、bsp-telemetry、可选 Dell OS6 交换机脚本
│   └── security/            # 无 netfilter 的黑洞路由与单机隔离脚本
└── pkg/
    ├── hwm-power/           # 板级功耗采集 + LuCI 页面
    ├── gnss-status/         # GNSS 状态 LuCI 页面
    └── webui/               # 独立 Web 管理台（HTML/CSS/JS + BusyBox CGI）
```

## 仓库里没有放什么

- 没有中兴或芯片原厂的二进制、固件、内核模块、SDK 源码和原厂脚本（`HWM.EXE`、`bsp_shell` 等）。
- 没有受 NDA 约束的厂商内部文档、文档编号、寄存器手册或 PDF 摘录，文档内容全部来自公开规格和真机实测。
- 没有打包官方大文件或编译好的二进制（`openwrt-24.10.8-x86-64-rootfs.tar.gz`、`ip-full`、`uloop.so`、C 版 `natd`）；`prepare-bundle.sh` 会从 OpenWrt 官方现下，没编译 `natd` 时自带的 `scripts/host/nat.py` 也能直接跑。
- 没有个人环境的运营商/校园网认证脚本、口令、真实私网 IP、MAC 表和 TLS 密钥。

## 协议

MIT（[LICENSE](LICENSE)）。
