# V9200-OpenWrt-Router

[English](README.md) | **简体中文**

把一台 **中兴 ZXRAN V9200**（5G BBU 机框 + **VSWD1** Intel Atom P5962B Snow Ridge 主控交换板）改造成长期服役的软路由、离线 Stratum-1 GNSS+OCXO NTP 服务器与统一网关——全程保留原厂固件与内核（`4.19.82-rt30`，未开启 `CONFIG_NETFILTER`），不刷机、不破坏原厂分区，通过 Docker 叠加 **OpenWrt 24.10.8** 运行。

> **v2 生产套件（2027-01-01）**：整理并全量脱敏的真机长期服役通用生产套件（`verify_boot.sh` 65 项全绿）：`wan100` macvlan 用户态 NAT、前面板 **ETH1–ETH4 四口即插即用 LAN**（ASIC 硬件直通 + 软桥端口隔离防回灌）、CGEL 隔离核进程卸载（`CPU 21–23`）、离线 GNSS+OCXO Stratum-1 NTP 与 IEEE 1588v2 PTP Grandmaster、光模块 DDM/SerDes 与 OCXO 48h 曲线遥测、板级传感器与故障守护、无 netfilter 威胁情报拦截与设备隔离、纯开源统一网关 Web 管理台，以及防 Flash 磨损的双备份持久化机制。

## 核心能力一览

| 子系统 | 对应文件 | 核心特点 |
|---|---|---|
| **用户态 NAT** | `scripts/host/nat-up.sh` + `nat.py`（或自编译 C 版 `natd`） | 绕开原厂内核无 `CONFIG_NETFILTER` 限制；WAN `/32` + `rp_filter=1` 避免内核误回 RST；自动校验 `ifindex` 与 MAC 不变量；支持 `--forward` 入向 DNAT 端口转发 |
| **四口即插即用 LAN 与隔离核卸载** | `scripts/host/{panel-port,setup-host}.sh` + `cpu-offload.py` | 将 `ETH1–ETH4`（`eth19`/`eth18`/`eth7`/`eth100`）统一接入 `br-lan` 原厂 VLAN 100 平面，LAN 四口间在交换芯片开启硬件 egress 直通、与 WAN（`ETH5`/lgport 50）双向严格隔离；软桥成员全开 `isolated=on` 根治 CPU0 FDB 回灌毒化；锁定 CPU `performance` 并将 `natd`（`CPU 21`）、授时进程（`CPU 22`）、控制面（`CPU 23`）绑定至 CGEL 零干扰隔离核 |
| **冷启动自愈与降磨损** | `autostart.sh` + `watchdog.sh` + `startup.sh` + `verify_boot.sh` | 应对原厂 `start_dockerd.sh` 开机清空 `/var/lib/docker`，自动从两份 Flash 备份恢复整卷并每日镜像到 `sda`；日志 copy-truncate 防 FD 断链 + 按小时脏写同步（Flash 写入量降 >99%）；开机 65 项只读验收脚本 |
| **离线 Stratum-1 NTP & PTP GM** | `scripts/time/*` + `patches/linuxptp-*` + `pkg/gnss-status/` | 板载 u-blox M8 GNSS + OCXO 驯服系统时钟（`ptp2sys.py` + `gnss-sync.py`）、`br-lan` 只读真 TAI IEEE 1588v2 UDPv4 E2E Grandmaster（`ptpgm.py` + `ptp4l`）+ HTTP Date 开机粗对时（`bootclock.sh`）；对外提供 UDP 123 NTP 与全 LAN 口 PTPv2 授时 |
| **硬件传感、光模块/OCXO 遥测与故障守护** | `pkg/hwm-power/` + `scripts/monitoring/{faultd,bsp-telemetry}.py` | 经板级接口（`:8068`）实时采集 CPU 温度、输入电压/功耗、内存与磁盘；按 mtime 缓存的 BSP 只读解析器导出 `ETH1–ETH4` 光模块 DDM/SerDes（`/api/optical`）与 48h OCXO DAC/温度趋势（`/api/ocxo`）；5s/60s 故障守护统一输出至 Web 顶栏、SSH Banner 与局域网 Syslog |
| **无 netfilter 安全防护** | `scripts/security/*` | 不依赖 `iptables`，利用内核 `blackhole` 路由（`ip -force -batch` 1–2 秒下发近万条 Spamhaus DROP / Feodo C2 规则）+ DNS Sinkhole + 策略路由单机隔离（`ip rule` + 独立路由表 `300+N`） |
| **统一网关 Web 管理台** | `pkg/webui/` | 零框架、零第三方版权图片的纯 HTML/CSS/JS + BusyBox CGI：Dashboard、Ports（含光模块 DDM/SerDes）、Switch、Network/ARP/WAN 配置、DHCP、Time/GNSS（极坐标星空图 + PTP GM + OCXO 48h 双轴 SVG 曲线）、Services、Security、System 全覆盖 |
| **核心交换机联动（可选）** | `scripts/monitoring/switch_{poll,cfgd}.*` | Dell OS6 常驻 Telnet 会话只读采集（不冲爆交换机日志环）+ 写前必备份 `running-config` 的白名单配置下发器，凭据独立存放在 600 权限 `switch.cred` |

## 目录结构

```text
├── configs/                 # 配置模板（v9200.env、dnsmasq、静态 ARP、DNAT、switch.cred）
├── docs/                    # 全套中英双语文档（中文 docs/*.md，英文 docs/en/*.md）
│   ├── architecture.md      # 宿主/容器架构、VLAN 100 + isolated=on 防回灌、隔离核卸载与持久化
│   ├── hardware.md          # VSWD1 Snow Ridge 双芯片 PHY/Lane 拓扑、NIC 模式边界、QAT 与 VGCd1
│   ├── natd-internals.md    # 用户态 NAT 原理（/32、rp_filter、ifindex 校验、DNAT）
│   ├── subsystems.md        # GNSS+OCXO NTP/PTP/SyncE、BSP 光模块/OCXO 遥测、faultd、TI、Web UI
│   ├── deployment.md        # 完整冷启动部署、SPI 只读冷备与双 Flash 备份手册
│   ├── field-notes.md       # 现网真机实测与验收记录（verify_boot OK=65 FAIL=0）
│   ├── troubleshooting.md   # 真实踩坑录（插 ETH2 断网、CGEL 隔离核、ptp4l、ifindex、UTC 等）
│   └── en/                  # 对应全套英文文档 (English counterparts)
├── scripts/
│   ├── host/                # V9200 宿主侧脚本（autostart、watchdog、setup-host、panel-port、nat）
│   ├── container/           # OpenWrt 容器侧脚本（startup、system-stub、arp-static）
│   ├── time/                # GNSS + OCXO 授时与开机对时
│   ├── monitoring/          # faultd、faultctl、可选 Dell OS6 交换机采集/配置守护
│   └── security/            # 无 netfilter 威胁情报引擎、黑洞路由封禁与设备隔离
└── pkg/
    ├── hwm-power/           # 板级功耗/传感器采集包 + LuCI 插件
    ├── gnss-status/         # GNSS 卫星状态 LuCI 插件
    └── webui/               # 独立统一网关 Web 管理台（纯 CSS/JS/CGI）
```

## 刻意不包含的内容

为了保证仓库合法、安全、可复用，本仓库**绝不包含**：
- 任何中兴或芯片原厂闭源二进制、固件、内核模块、SDK 源码或原厂脚本（`HWM.EXE`、`bsp_shell`、`DenvertonPwrMon` 等）；
- 任何受 NDA / 保密协议约束的厂商内部文档、机密文档编号、寄存器手册或受版权保护的 PDF 内容（本仓库全部文档均严格基于公开资料与真机实测观察编写）；
- 第三方大型二进制包（`openwrt-24.10.8-x86-64-rootfs.tar.gz`、`iproute2`、`uloop.so`、或预编译 `natd`；官方 OpenWrt 获取方式见 [docs/deployment.md](docs/deployment.md)，仓库内置 `scripts/host/nat.py` 可直接作为 Python 回退实现）；
- 个人环境的运营商/校园网认证脚本、明文口令/哈希、真实私网拓扑、设备 MAC 表与 TLS 密钥。

## 快速开始（接 LMT 一键部署 → 插 LAN 口像路由器一样网页配置）

不需要手动拷贝几十个脚本或逐条敲 Docker 命令。只需要用网线直连 V9200 前面板 **LMT 管理口（`192.254.1.16`）** 跑完一站式安装，之后就能把网线插到前面板任意 LAN 口，打开浏览器像普通路由器一样设置上网。

### 方式一：全离线一键打包 + LMT 推送（推荐，适合新机还没联网）

1. **先在有网的电脑上**克隆仓库并运行打包脚本（自动拉取官方 OpenWrt `24.10.8` rootfs + `ip-full` + `uloop.so`，生成约 6 MB 的单文件离线包）：
   ```sh
   git clone https://github.com/arinawang11/V9200-OpenWrt-Router.git
   cd V9200-OpenWrt-Router
   sh scripts/host/prepare-bundle.sh
   ```
2. **把电脑网线接到 V9200 的 LMT 口**（电脑 IP 设为 `192.254.1.10/16`），上传并一键部署：
   ```sh
   scp v9200-offline-bundle.tar.gz root@192.254.1.16:/tmp/
   ssh root@192.254.1.16 'tar -xzf /tmp/v9200-offline-bundle.tar.gz -C /tmp && sh /tmp/v9200-openwrt-router/install.sh'
   ```
   > 也可以直接在电脑上一步推装：`sh scripts/host/prepare-bundle.sh --deploy root@192.254.1.16 -- --yes`（全自动默认值：LAN `192.168.10.1/24`、WAN `DHCP`、管理台初始账密 `admin` / `v9200admin`；全程绝不改动原厂 LMT `192.254.1.16` 退路）。

### 方式二：已在 V9200 宿主上（已联网或已有本地 rootfs）

```sh
sh install.sh          # 交互向导（一路回车即用开箱默认值）
# 或零交互一键装：sh install.sh --yes --admin-pass YourStrongPass
```

### 装完后，像买来的路由器一样直接用

1. **将电脑或交换机插到前面板任意 LAN 口（`ETH1` / `ETH2` / `ETH3` / `ETH4`）**，自动通过 DHCP 获取 `192.168.10.100–200` 地址；
2. **浏览器打开 `http://192.168.10.1`（或 `https://192.168.10.1`）**，用 `admin` 和初始密码登录；
3. **将光猫/上级网线插入 `ETH5`（WAN）**，直接在网页 **Network → WAN 上网设置** 里切换 **DHCP / 静态 IP + DNS + MTU**（保存后 15 秒内自动重载 NAT 并同步双 Flash 备份），在 **System** 页修改登录密码，在 **DHCP / Dashboard / Time / Security** 页管理租约、静态 ARP、GNSS 授时和威胁情报防护；
4. 冷重启后在宿主执行 `sh /var/lib/docker/volumes/openwrt-data/_data/bin/verify_boot.sh` 即可一键复核全套状态。

> 首次折腾不同批次 VSWD1 单板前，建议先扫一眼 [docs/hardware.md](docs/hardware.md) 核对网口编号；详细手工部署与定制说明见 [docs/deployment.md](docs/deployment.md)。

## 协议

本仓库全部自研脚本、Web 管理台与文档均采用 [MIT License](LICENSE) 开源。
