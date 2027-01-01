# V9200-OpenWrt-Router

[English](README.md) | **简体中文**

把一台 **中兴 ZXRAN V9200**（5G BBU 机框 + **VSWD1** Intel Atom P5962B Snow Ridge 主控交换板）改造成长期服役的软路由、离线 Stratum-1 GNSS+OCXO NTP 服务器与统一网关——全程保留原厂固件与内核（`4.19.82-rt30`，未开启 `CONFIG_NETFILTER`），不刷机、不破坏原厂分区，通过 Docker 叠加 **OpenWrt 24.10.8** 运行。

> **v2 完整重构（2027-01-01）**：取代早期 VLAN 16（`eth16.16`）实验稿，整理并全量脱敏了当前真机长期服役的通用生产套件（`verify_boot.sh` 59 项全绿）：`wan100` macvlan 用户态 NAT、前面板 **ETH1–ETH4 四口即插即用 LAN**（ASIC 硬件直通 + 软桥端口隔离防回灌）、CPU/IRQ 性能调优、离线 GNSS+OCXO 授时、板级传感器与故障守护、无 netfilter 威胁情报拦截与设备隔离、纯开源统一网关 Web 管理台，以及防 Flash 磨损的双备份持久化机制。

## 核心能力一览

| 子系统 | 对应文件 | 核心特点 |
|---|---|---|
| **用户态 NAT** | `scripts/host/nat-up.sh` + `nat.py`（或自编译 C 版 `natd`） | 绕开原厂内核无 `CONFIG_NETFILTER` 限制；WAN `/32` + `rp_filter=1` 避免内核误回 RST；自动校验 `ifindex` 与 MAC 不变量；支持 `--forward` 入向 DNAT 端口转发 |
| **四口即插即用 LAN** | `scripts/host/panel-port.sh` + `setup-host.sh` | 将 `ETH1–ETH4`（`eth19`/`eth18`/`eth7`/`eth100`）统一接入 `br-lan` 原厂 VLAN 100 平面，LAN 四口间在交换芯片开启硬件 egress 直通、与 WAN（`ETH5`/lgport 50）双向严格隔离；软桥成员全开 `isolated=on` 根治 CPU0 FDB 回灌毒化；锁定 CPU `performance` 并把 6 路 `ice_sw` 硬中断分核绑定 |
| **冷启动自愈与降磨损** | `autostart.sh` + `watchdog.sh` + `startup.sh` + `verify_boot.sh` | 应对原厂 `start_dockerd.sh` 开机清空 `/var/lib/docker`，自动从两份 Flash 备份恢复整卷并每日镜像到 `sda`；日志 copy-truncate 防 FD 断链 + 按小时脏写同步（Flash 写入量降 >99%）；开机 59 项只读验收脚本 |
| **离线 Stratum-1 授时** | `scripts/time/*` + `pkg/gnss-status/` | 板载 GNSS + OCXO 驯服系统时钟（`ptp2sys.py` + `gnss-sync.py`）+ HTTP Date 开机粗对时（`bootclock.sh`，弥补失效 CMOS RTC）；对外提供 UDP 123 Stratum-1 NTP |
| **硬件传感与故障守护** | `pkg/hwm-power/` + `scripts/monitoring/faultd.py` | 经板级接口（`:8068`）实时采集 CPU 温度、输入电压/功耗、内存与磁盘；5s 快循环 + 60s 慢循环统一输出到 Web 顶栏告警条、Dropbear SSH 登录 Banner 与局域网 Syslog 广播 |
| **无 netfilter 安全防护** | `scripts/security/*` | 不依赖 `iptables`，利用内核 `blackhole` 路由（`ip -force -batch` 1–2 秒下发近万条 Spamhaus DROP / Feodo C2 规则）+ DNS Sinkhole + 策略路由单机隔离（`ip rule` + 独立路由表 `300+N`） |
| **统一网关 Web 管理台** | `pkg/webui/` | 零框架、零第三方版权图片的纯 HTML/CSS/JS + BusyBox CGI：Dashboard、Ports、Switch、Network/ARP、DHCP、Time/GNSS、Services、Security、System 全覆盖 |
| **核心交换机联动（可选）** | `scripts/monitoring/switch_{poll,cfgd}.*` | Dell OS6 常驻 Telnet 会话只读采集（不冲爆交换机日志环）+ 写前必备份 `running-config` 的白名单配置下发器，凭据独立存放在 600 权限 `switch.cred` |

## 目录结构

```text
├── configs/                 # 配置模板（v9200.env、dnsmasq、静态 ARP、DNAT、switch.cred）
├── docs/
│   ├── architecture.md      # 宿主/容器架构、VLAN 100 + isolated=on 防回灌原理、持久化设计
│   ├── hardware.md          # VSWD1 Snow Ridge 硬件解析、ETH1–ETH5 + LMT 映射、25G/100G 与槽位说明
│   ├── natd-internals.md    # 用户态 NAT 原理（/32、rp_filter、ifindex 校验、DNAT）
│   ├── subsystems.md        # GNSS+OCXO 授时、HWM 传感、faultd、无 netfilter 威胁情报、Web UI、交换机联动
│   ├── deployment.md        # 完整冷启动部署与备份手册
│   ├── field-notes.md       # 现网真机实测与验收记录
│   └── troubleshooting.md   # 真实踩坑录（插 ETH2 断网、ifindex 漂移、/www2 丢失、日志磨损、UTC 缓存等）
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
- 任何中兴原厂闭源二进制、固件、内核模块或原厂脚本（`HWM.EXE`、`bsp_shell`、`DenvertonPwrMon` 等）；
- 第三方大型二进制包（`openwrt-24.10.8-x86-64-rootfs.tar.gz`、`iproute2`、`uloop.so`、或预编译 `natd`；官方 OpenWrt 获取方式见 [docs/deployment.md](docs/deployment.md)，仓库内置 `scripts/host/nat.py` 可直接作为 Python 回退实现）；
- 个人环境的运营商/校园网认证脚本、明文口令/哈希、真实私网拓扑、设备 MAC 表与 TLS 密钥。

## 快速开始

1. 先读 [docs/hardware.md](docs/hardware.md)，在你的实机上用 `dmesg` 核对网口编号，不同硬件批次接口号可能不同。
2. 务必做好原厂分区备份，并始终保留 LMT 管理口（`192.254.1.16`）作为最后退路。
3. 按 [docs/deployment.md](docs/deployment.md) 将 `scripts/*/*` 铺入 `/data/bin/`、`pkg/*` 铺入 `/data/pkg/`，并按 `configs/*.example` 生成你的 `/data/etc/*` 配置。
4. 冷重启后在宿主执行 `sh /data/bin/verify_boot.sh` 验证所有子系统是否完整恢复。

## 协议

本仓库全部自研脚本、Web 管理台与文档均采用 [MIT License](LICENSE) 开源。
