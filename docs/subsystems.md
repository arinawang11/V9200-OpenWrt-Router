# 扩展子系统指南

[English](en/subsystems.md) | **简体中文**

除核心路由与用户态 NAT 外，本仓库还包含一套在 V9200 上长期验证的通用网关子系统，全部支持独立启用或按需裁剪。

## 1. 离线 GNSS + OCXO Stratum-1 NTP & IEEE 1588v2 PTP 授时（`scripts/time/` + `pkg/gnss-status/`）

V9200 主控板原厂无 RTC 电池，断电重启后时钟会退回 2021 年，但板载 **u-blox M8 GNSS + OCXO + Si5381/AD9516 + `/dev/ptp0`** 硬件完好：
- **`ptp2sys.py`**：常驻宿主，读取已由 GNSS 驯服的 `/dev/ptp0` 硬件时钟持续修正系统内核时钟（偏差 ~0.2–0.7 µs，同时写入内核 `ADJ_TAI=37` 供 `CLOCK_TAI` 使用；完全离线，不依赖外网与 `natd`）。
- **`ptpgm.py` + `ptp4l` / `pmc`**：常驻宿主，通过 `setns()` 在 OpenWrt 容器 `br-lan`（覆盖全部 ETH1–ETH4 LAN 口）上以**只读** `free_running=1` + `serverOnly=1` + `clock_servo=nullf` 模式提供 **IEEE 1588v2 UDPv4 E2E Grandmaster**（绝对不改写 `/dev/ptp0` 频偏，避免与 `HWM.EXE` 争抢锁相环）。并按宿主 `8068 /board/clk/state` 动态调用 `pmc SET GRANDMASTER_SETTINGS_NP` 切换 `clockClass`（GNSS 锁相=`6` / OCXO Holdover=`7` / 未锁=`248`）。源码补丁见 `patches/linuxptp-4.4-v9200-bridge-tai.patch`（为 `br-lan` 软件时间戳注入真 TAI +37s 并绕过 bridge 的 `ethtool -T` 误报）。
- **`gnss-sync.py`**：优先直读宿主 `8068` BspHttpd 实时 GNSS 状态（回退 `gnsssvinfo.txt`），将星历、Fix 模式、PRN/仰角/方位角/C/N0 原子写入 `/data/run/gnss.json` 供 Web UI（含极坐标星空图与 C/N0 信号条）与 LuCI 展示。
- **`bootclock.sh` + `clock_probe.py`**：开机早期若系统年份 `<2024` 且 GNSS 尚未锁定，在容器 `netns` 内用多站点 HTTP `Date` 头做粗对时兜底。
- **对外服务与隔离专核**：容器内 `startup.sh` 拉起 BusyBox `ntpd` 监听 `UDP 123`，配合 `dnsmasq` DHCP Option 42 向全内网分发时间；宿主 `ptpgm.py` 在 `224.0.1.129:319/320`（Domain 0）向全内网提供真 TAI PTPv2 Grandmaster。上述全部授时进程由 `cpu-offload.py` 统一绑定至独占隔离核 **`CPU 22`**，零网络/业务抖动。

### 关于 NTP / PTP (IEEE 1588v2) / SyncE 支持边界

| 协议 | 硬件能力 | 当前 OpenWrt 方案可用度 | 说明 |
|---|---|---|---|
| **NTP** | 原生支持 | **开箱即用（离线 Stratum-1）** | `u-blox M8 + OCXO` 驯服 `/dev/ptp0`，`ptp2sys.py` 锁相系统时钟（偏差 ~0.2–0.7 µs），`ntpd` 对内网 `UDP 123` 提供服务；断星后 OCXO 自动 Holdover。 |
| **PTP (IEEE 1588v2)** | 原生支持（`/dev/ptp0` + 1PPS/ToD） | **已实现、全 LAN 口开箱即用（亚微秒~微秒级 GM）** | 实测 `ice_sw 0.15.0_rc5_33` 交换模式驱动的 `TX_HARDWARE` 寄存器对 Linux 用户态会卡死返回同一旧值，故采用 `br-lan` 内核驱动级 `SOF_TIMESTAMPING_TX/RX_SOFTWARE` + 37s 真 TAI 偏移（时钟已由 `ptp2sys.py` 锁至 GNSS+OCXO 0.2 µs）。实机经核心交换机锁相 Intel 硬件 PTP 网卡，稳态 `master offset` 收敛至 **~0.36 µs**、`path delay ~27.5 µs`、`PHC - UTC = +37.000 s` 精确无误；因未开启交换芯片 1588 TC 驻留修正，达不到电信 G.8275.1 Class-C `<30 ns` 指标。 |
| **SyncE (G.8261/G.8262)** | 原生支持（Si5381 DPLL + AD9516 + 平台 SyncE 通道） | **开源工具不可直接配置（切勿铲掉原系统）** | **铲掉原系统换主线内核不仅无法打开 SyncE，还会导致业务口 `8086:1896` 与交换芯片全部不可用**。SyncE 硬件（Si5381 与 PHY 恢复时钟选源）完全由原厂闭源 `HWM.EXE` 独占接管，无法用主线 Linux `synce4l` 直接配置。 |

## 2. 板级硬件监控与 BSP 只读遥测（`pkg/hwm-power/` + `scripts/monitoring/bsp-telemetry.py`）

- **`hwm-power daemon`**：运行在 OpenWrt 容器内，经控制通道 `veth` 访问宿主 `192.168.99.1:8068` 的板级 API，定时采集 CPU 温度、AC 输入电压、整机功耗（W）、内存和磁盘占用，并同时提供 LuCI 视图与统一 Web UI 传感器数据源。
- **`bsp-telemetry.py`**：由宿主 `watchdog.sh` 周期性调用，按文件 `(mtime, size)` 缓存、零写入干扰地解析宿主 `/var/lib/logs/BSP/` 下的现成板级日志并原子输出至 `/data/run/`：
  - `clockocxolog.txt` → `/data/run/ocxo.json`（UTC 自动换算本地时区，供 `/api/ocxo` 在 **Time / GNSS** 页绘制最近 48 小时 OCXO DAC 调谐值与晶振温度双轴 SVG 曲线）；
  - `OptMoni.log` + `BspMoni.log` → `/data/run/optical.json`（供 `/api/optical` 在 **Ports** 页展示 `ETH1–ETH4` 的 PHY 通道、SerDes/FEC 模式、模块在位状态、厂商/型号/序列号/介质与实时温度/光功率/偏置电流 DDM，无源 DAC 铜缆自动标注）。

## 3. 隔离核 CPU 卸载（`scripts/host/cpu-offload.py`）

- 针对 V9200 CGEL 内核的 `isolcpus=16-23` 特性，`watchdog.sh` 每轮幂等执行 `cpu-offload.py`：
  - 通过 libc `sched_setaffinity` 按 **单核亲和** 将 `natd` 钉在 `CPU 21`、授时平面钉在 `CPU 22`、控制与 WebUI 平面钉在 `CPU 23`；
  - 对 `ice_sw` 网卡 IRQ 仅做只读快照写入 `/data/run/cpu-offload.json`，不与宿主原厂 IRQ 管理进程拉锯；
  - 随时可安全停用或回退，不影响基础网络连通。

## 4. 多通道故障自检守护（`scripts/monitoring/faultd.py` + `faultctl`）

- **快循环（5s）**：检查 Docker 容器存活、`docker exec` 响应、WAN 载波与 `wan100` 状态、核心进程（`uhttpd`/`dnsmasq`/`ntpd`/`dropbear`/`natd`）、上游网关与公网连通性、`lpm_keepalive` 喂狗日志新鲜度、双 Flash 备份漂移（`backup-drift.txt`）及威胁情报近 15 分钟高危命中。
- **慢循环（60s，可选）**：若存在 `/data/etc/switch.cred`，复用单条常驻 Telnet 会话只读巡检核心交换机上行链路、STP 状态与链路震荡（无 `switch.cred` 时自动静默跳过，不报错）。
- **三路输出**：
  1. `/data/run/faults.json` → 统一 Web UI 顶部实时告警条（5s 刷新）；
  2. `/data/etc/fault-banner` → Dropbear SSH `-b` 登录欢迎横幅；
  3. LAN UDP 514 Syslog 广播（状态变化及故障持续每 5 分钟提醒）。
- **`faultctl`**：支持手工触发/清除模拟故障（`sim` / `clear`）与查看当前告警。

## 5. 无 `CONFIG_NETFILTER` 的威胁情报防御（`scripts/security/`）

在完全没有 `iptables`/`nftables` 的内核上，通过 **路由表 + DNS + 策略路由** 实现了三层防护：
1. **`ti_update.py`（每日刷新 IOC）**：拉取 Feodo C2、Spamhaus DROP、CINS 等开源情报源，结合 `/data/etc/ti-allowlist.conf` 白名单生成 `/data/ti/iocs.json` 与 `dnsmasq` 域名黑洞文件 `/data/ti/block-domains.conf`。
2. **`tiblock.py`（内核 `blackhole` 路由封禁）**：对高危 IOC IP/CIDR 使用 `ip -force -batch` 增量下发 `route add blackhole`（9,000+ 条规则仅需 1–2 秒），内置 RFC 1918 / 本机 WAN / 上游网关硬保护，以及“规则数骤降超过阈值即拒绝执行”的安全阀。
3. **`tid.py`（旁路流量检测）**：实时监测异常外联并记录到按日滚动的 `hits-YYYYMMDD.jsonl`。
4. **`tiquar.py`（策略路由单机隔离）**：对 7 天窗口内多次命中高置信 C2 的内网主机（严格跳过网关、交换机与 `/data/etc/ti-protect.conf` 保护列表），通过 `ip rule from <ip> lookup <300+N>` 切入独立路由表，仅放行 `ti-quarantine-allow.conf` 中的内网/白名单段，其余 `blackhole default`。
5. **`ti_boot.sh`**：由 `watchdog.sh` 周期调用，负责保活引擎、每日刷新 IOC 并在容器重建后自动重灌黑洞路由与隔离策略。

## 6. 自研统一网关 Web 管理台（`pkg/webui/`）

- 纯静态 HTML/CSS/JS + BusyBox Shell CGI（零前端构建步骤、零外部 CDN、零第三方版权图片），由 `startup.sh` 自动部署到容器 `/www2` 并通过 `uhttpd` 对外提供 HTTP/HTTPS 服务。
- 支持页面：**Dashboard**（系统/资源/传感器/6 口实时速率面板/ARP 邻居与静态绑定）、**Ports**（含 `ETH1–ETH4` 光模块 DDM 与 SerDes 面板）、**Switch**、**Network**（含 WAN DHCP/静态 IP 网页配置）、**DHCP**、**Time / GNSS**（极坐标星空图 + PTP GM + OCXO 48h 双轴趋势图）、**Services**、**Security (Threat Intel)**、**System**（改密、重启、健康明细）。
- 登录口令以加盐 SHA-256 保存在 `/data/etc/webui.pass`（600 权限）。

## 7. 核心交换机联动（可选，`scripts/monitoring/switch_*`）

针对 Dell OS6 系列交换机提供两套常驻工具，均从 `/data/etc/switch.cred`（2 行：`用户名` / `密码`，`chmod 600`）读取凭据，环境变量可覆盖 `SWITCH_HOST` / `SWITCH_PORT` / `SWITCH_UPLINK`：
- **`switch_poll.py`**：保持单条常驻 Telnet 会话每 60s 采集端口状态、VLAN 与 MAC 表写入 `/data/run/switch.json`（彻底避免短连接反复登录把交换机日志环冲满）。
- **`switch_cfgd.py`**：不接受任意原始 CLI，仅按白名单结构化操作（VLAN 增删、Access/Trunk 端口切换、端口描述与启停、保存配置）拼装命令；**写前强制备份完整 `running-config` 并双写到 Flash 备份卷**，上行口 `Te1/0/1` 默认禁止误关，写后自动 `show` 复核回显。
