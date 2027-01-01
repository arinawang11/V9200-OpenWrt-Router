# 扩展子系统指南

除核心路由与用户态 NAT 外，本仓库还包含一套在 V9200 上长期验证的通用网关子系统，全部支持独立启用或按需裁剪。

## 1. 离线 GNSS + OCXO Stratum-1 NTP 授时（`scripts/time/` + `pkg/gnss-status/`）

V9200 主板 CMOS 电池耗尽后重启时钟会退回 2021 年，但板载 **u-blox M8 GNSS + OCXO + `/dev/ptp0`** 硬件完好：
- **`ptp2sys.py`**：常驻宿主，读取已由 GNSS 驯服的 `/dev/ptp0` 硬件时钟持续修正系统内核时钟（完全离线，不依赖外网与 `natd`）。
- **`gnss-sync.py`**：解析板级 GNSS 接收机日志 `gnsssvinfo.txt`，将星历、Fix 模式、PRN/仰角/方位角/C/N0 原子写入 `/data/run/gnss.json` 供 Web UI 与 LuCI 展示（注：接收机串口批量落盘会带来 100–300s 的数据年龄和 ~10s 报文滞后，不代表实际时钟误差；PRN 193–197 为北斗 GEO）。
- **`bootclock.sh` + `clock_probe.py`**：开机早期若系统年份 `<2024` 且 GNSS 尚未锁定，在容器 `netns` 内用多站点 HTTP `Date` 头做粗对时兜底。
- **对外服务**：容器内 `startup.sh` 拉起 BusyBox `ntpd` 监听 UDP 123，配合 `dnsmasq` DHCP Option 42 向全内网分发时间。

## 2. 板级硬件监控（`pkg/hwm-power/`）

- `hwm-power daemon` 运行在 OpenWrt 容器内，经控制通道 `veth` 访问宿主 `192.168.99.1:8068` 的板级 API，定时采集 CPU 温度、AC 输入电压、整机功耗（W）、内存和磁盘占用，并同时提供 LuCI 视图与统一 Web UI 传感器数据源。

## 3. 多通道故障自检守护（`scripts/monitoring/faultd.py` + `faultctl`）

- **快循环（5s）**：检查 Docker 容器存活、`docker exec` 响应、WAN 载波与 `wan100` 状态、核心进程（`uhttpd`/`dnsmasq`/`ntpd`/`dropbear`/`natd`）、上游网关与公网连通性、`lpm_keepalive` 喂狗日志新鲜度、双 Flash 备份漂移（`backup-drift.txt`）及威胁情报近 15 分钟高危命中。
- **慢循环（60s，可选）**：若存在 `/data/etc/switch.cred`，复用单条常驻 Telnet 会话只读巡检核心交换机上行链路、STP 状态与链路震荡（无 `switch.cred` 时自动静默跳过，不报错）。
- **三路输出**：
  1. `/data/run/faults.json` → 统一 Web UI 顶部实时告警条（5s 刷新）；
  2. `/data/etc/fault-banner` → Dropbear SSH `-b` 登录欢迎横幅；
  3. LAN UDP 514 Syslog 广播（状态变化及故障持续每 5 分钟提醒）。
- **`faultctl`**：支持手工触发/清除模拟故障（`sim` / `clear`）与查看当前告警。

## 4. 无 `CONFIG_NETFILTER` 的威胁情报防御（`scripts/security/`）

在完全没有 `iptables`/`nftables` 的内核上，通过 **路由表 + DNS + 策略路由** 实现了三层防护：
1. **`ti_update.py`（每日刷新 IOC）**：拉取 Feodo C2、Spamhaus DROP、CINS 等开源情报源，结合 `/data/etc/ti-allowlist.conf` 白名单生成 `/data/ti/iocs.json` 与 `dnsmasq` 域名黑洞文件 `/data/ti/block-domains.conf`。
2. **`tiblock.py`（内核 `blackhole` 路由封禁）**：对高危 IOC IP/CIDR 使用 `ip -force -batch` 增量下发 `route add blackhole`（9,000+ 条规则仅需 1–2 秒），内置 RFC 1918 / 本机 WAN / 上游网关硬保护，以及“规则数骤降超过阈值即拒绝执行”的安全阀。
3. **`tid.py`（旁路流量检测）**：实时监测异常外联并记录到按日滚动的 `hits-YYYYMMDD.jsonl`。
4. **`tiquar.py`（策略路由单机隔离）**：对 7 天窗口内多次命中高置信 C2 的内网主机（严格跳过网关、交换机与 `/data/etc/ti-protect.conf` 保护列表），通过 `ip rule from <ip> lookup <300+N>` 切入独立路由表，仅放行 `ti-quarantine-allow.conf` 中的内网/白名单段，其余 `blackhole default`。
5. **`ti_boot.sh`**：由 `watchdog.sh` 周期调用，负责保活引擎、每日刷新 IOC 并在容器重建后自动重灌黑洞路由与隔离策略。

## 5. 自研统一网关 Web 管理台（`pkg/webui/`）

- 纯静态 HTML/CSS/JS + BusyBox Shell CGI（零前端构建步骤、零外部 CDN、零第三方版权图片），由 `startup.sh` 自动部署到容器 `/www2` 并通过 `uhttpd` 对外提供 HTTP/HTTPS 服务。
- 支持页面：**Dashboard**（系统/资源/传感器/6 口实时速率面板/ARP 邻居与静态绑定）、**Ports**、**Switch**、**Network**、**DHCP**、**Time / GNSS**、**Services**、**Security (Threat Intel)**、**System**（改密、重启、健康明细）。
- 登录口令以加盐 SHA-256 保存在 `/data/etc/webui.pass`（600 权限）。

## 6. 核心交换机联动（可选，`scripts/monitoring/switch_*`）

针对 Dell OS6 系列交换机（如 N1548）提供两套常驻工具，均从 `/data/etc/switch.cred`（2 行：`用户名` / `密码`，`chmod 600`）读取凭据，环境变量可覆盖 `SWITCH_HOST` / `SWITCH_PORT` / `SWITCH_UPLINK`：
- **`switch_poll.py`**：保持单条常驻 Telnet 会话每 60s 采集端口状态、VLAN 与 MAC 表写入 `/data/run/switch.json`（彻底避免短连接反复登录把交换机日志环冲满）。
- **`switch_cfgd.py`**：不接受任意原始 CLI，仅按白名单结构化操作（VLAN 增删、Access/Trunk 端口切换、端口描述与启停、保存配置）拼装命令；**写前强制备份完整 `running-config` 并双写到 Flash 备份卷**，上行口 `Te1/0/1` 默认禁止误关，写后自动 `show` 复核回显。
