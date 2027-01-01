# 完整部署手册（v2 生产版 · VLAN 100 + 四口 LAN）

[English](en/deployment.md) | **简体中文**

本指南适用于在 **V9200 原厂宿主** 上从零部署或升级整套 OpenWrt 24.10.8 软路由与网关套件。操作前请务必保持 LMT 管理口（`192.254.1.16`）直连可达；建议顺手只读冷备一份原厂 32 MiB SPI Flash 镜像到本地留档（绝不写入）：

```sh
# 可选安全预备：在宿主只读流式导出原始 32 MiB SPI Flash 到你的电脑
ssh root@192.254.1.16 'dd if=/dev/mtd0ro bs=65536 2>/dev/null' > v9200_vswd1_spi_32mb.bin
```

## 0. 一站式自动部署（推荐，接 LMT 一步到位）

如果你希望**几分钟内把一台空白 V9200 直接变成“插 LAN 口就能网页设置”的路由器**，直接使用仓库根目录的 `install.sh` + `scripts/host/prepare-bundle.sh`：

```sh
# 1) 在有网的电脑上拉取官方 OpenWrt 24.10.8 rootfs + ip-full + uloop.so 并打成单文件离线包 (~6 MB)
sh scripts/host/prepare-bundle.sh

# 2) 将电脑直连 V9200 LMT 口 (192.254.1.16，电脑设 192.254.1.10/16)，上传并运行一站式安装
scp v9200-offline-bundle.tar.gz root@192.254.1.16:/tmp/
ssh root@192.254.1.16 'tar -xzf /tmp/v9200-offline-bundle.tar.gz -C /tmp && sh /tmp/v9200-openwrt-router/install.sh'
```

`install.sh` 会自动完成：
- 创建持久卷 `openwrt-data`、导入 `openwrt:base` 镜像、创建并启动 `--network none` 容器；
- 铺设全部宿主/容器/授时/监控/安全脚本（含 `cpu-offload.py` 隔离核卸载、`bsp-telemetry.py` 光模块与 OCXO 遥测、`ptpgm.py` PTP GM 守护）及自研 Web UI（含 `/api/optical`、`/api/ocxo`、WAN 网页配置），自动生成 `v9200.env`、`dnsmasq-lan.conf` 和加盐 SHA-256 `webui.pass`；
- 拉起 `setup-host.sh` → `startup.sh` → `panel-port.sh`（ETH1–ETH4 四口即插即用 LAN + `isolated=on`）→ `nat-up.sh`（默认自带 `nat.py` 开箱即通；如你自行编译了 C 版 `natd` 放进 `/data/bin/natd` 会自动切换）；
- 同步双 Flash 备份（`/mnt/flash/autotest/openwrt-backup{,-b}`）、安装开机自启 `/mnt/flash/autotest/autostart.sh` 并拉起 `watchdog.sh`。

部署完毕后直接把网线插到前面板 **ETH1–ETH4** 任意口，浏览器打开 `http://192.168.10.1` 登录，在 **Network → WAN 上网设置** 里配置 ETH5 上网（DHCP 或静态 IPv4 + DNS + MTU）即可，无需再登宿主改配置文件。

*(如要完全手工分步部署，可继续参考下文第 1–6 节。)*

## 1. 手工准备依赖文件（本仓库不含二进制）

1. **OpenWrt x86/64 rootfs**：从 OpenWrt 官方下载 `openwrt-24.10.8-x86-64-rootfs.tar.gz`（约 4.6 MB）放到持久卷根目录 `/data/`。
2. **`iproute2`（`ip-full`）**：容器内 BusyBox `ip` 不支持 `bridge_slave isolated on`。从官方 OpenWrt 24.10.8 `ip-full` + `libbpf` + `libelf` 包解出二进制与 `.so` 放到 `/data/pkg/iproute2/`（见 `scripts/container/startup.sh` 与 `scripts/host/panel-port.sh`）。
3. **`ucode-mod-uloop`（可选，供 LuCI `system-stub.uc` 用）**：从官方 OpenWrt 24.10.8 包解出 `uloop.so` 放到 `/data/pkg/ucode-mod-uloop/uloop.so`。
4. **用户态 NAT 二进制**：
   - 推荐将自行编译的静态 C 版 `natd` 放到 `/data/bin/natd`（`chmod +x`）；
   - 如暂不编译 C 版，直接把环境变量 `NAT_IMPL=py`（使用本仓库内置的 `scripts/host/nat.py`，可跑 ~455 Mbps）。
5. **IEEE 1588v2 PTP Grandmaster 二进制（可选）**：如需开启全 LAN 口 PTPv2 GM，请对上游 `linuxptp 4.4` 打上 `patches/linuxptp-4.4-v9200-bridge-tai.patch` 静态编译 `ptp4l` 与 `pmc` 放到 `/data/bin/`，并从 `configs/ptp4l.conf.example` 复制到 `/data/etc/ptp4l.conf`，`watchdog.sh` 会自动拉起 `ptpgm.py`。

## 2. 铺设脚本、包与配置

在 V9200 宿主执行：

```sh
DATA=/var/lib/docker/volumes/openwrt-data/_data
docker volume create openwrt-data >/dev/null 2>&1 || true
mkdir -p "$DATA/bin" "$DATA/etc" "$DATA/pkg" "$DATA/logs" "$DATA/run" "$DATA/ti"

# 1) 铺设脚本（按现网约定平铺到 $DATA/bin/）
cp scripts/host/* scripts/container/* scripts/time/* scripts/monitoring/* scripts/security/* "$DATA/bin/"
chmod +x "$DATA/bin/"*.sh "$DATA/bin/"*.py "$DATA/bin/faultctl"

# 2) 铺设包与 Web UI
cp -a pkg/hwm-power pkg/gnss-status pkg/webui "$DATA/pkg/"
chmod 755 "$DATA/pkg/webui/www/api/"*

# 3) 生成你的实际配置（按需编辑 IP/网段/凭据）
cp configs/v9200.env.example        "$DATA/etc/v9200.env"
cp configs/dnsmasq.conf.example     "$DATA/etc/dnsmasq-lan.conf"
cp configs/arp-static.conf.example  "$DATA/etc/arp-static.conf"
cp configs/nat-forward.conf.example "$DATA/etc/nat-forward.conf"
cp configs/network.uci.example      "$DATA/network"
# 可选 PTP GM 配置:
# cp configs/ptp4l.conf.example     "$DATA/etc/ptp4l.conf"

# 可选：启用核心交换机只读巡检/配置联动时再创建（chmod 600）
# cp configs/switch.cred.example "$DATA/etc/switch.cred" && chmod 600 "$DATA/etc/switch.cred"
```

> **重要**：所有脚本里的默认占位网段是 `192.168.10.0/24`（网关 `.1`、交换机 `.2`）和 `203.0.113.10`（WAN）。如果你的内网/WAN 网段不同，请先按你的实际网段检查并调整 `v9200.env`、`dnsmasq-lan.conf`、`setup-host.sh`、`startup.sh`、`nat-up.sh`、`faultd.py` 及 `pkg/webui` 中对应的网段白名单。

## 3. 初始化密码与 SSH 公钥

- **Web UI 登录密码**：生成加盐 SHA-256 存入 `$DATA/etc/webui.pass`（`chmod 600`），格式见 `pkg/webui/www/api/_lib.sh`。
- **SSH 免密公钥**：把你的公钥写入 `$DATA/etc/authorized_keys`（`chmod 600`），开机后 `autostart.sh` 与 `startup.sh` 会自动分别铺到宿主与容器 Dropbear。
- **容器 root 密码持久化**：在容器内用 `passwd` 改好密码后执行一次 `sh /data/bin/persist-root-hash.sh`，即可写入 `/data/etc/root.hash` 跨重启保留。
- **时区预置**：将 `/usr/share/zoneinfo/Asia/Shanghai`（或你的本地时区文件）复制一份到 `$DATA/etc/defaultzone.cst`，防止开机早期 `natd` 锁死 UTC。

## 4. 建立双 Flash 备份与开机入口

原厂 `start_dockerd.sh` 开机可能会重置 `/var/lib/docker`，因此必须将 `$DATA` 镜像到两份持久化 Flash 备份，并安装 `autostart.sh`：

```sh
BK1=/mnt/flash/autotest/openwrt-backup
BK2=/mnt/flash/autotest/openwrt-backup-b
mkdir -p "$BK1" "$BK2"
cp -a "$DATA/." "$BK1/"
cp -a "$DATA/." "$BK2/"

cp "$DATA/bin/autostart.sh" /mnt/flash/autotest/autostart.sh
chmod +x /mnt/flash/autotest/autostart.sh
```

## 5. 首次启动与验证

```sh
# 1) 启动守护（自动导入镜像 -> 创建容器 -> setup-host -> startup -> panel-port -> nat-up）
sh /mnt/flash/autotest/autostart.sh

# 2) 等待约 60-90 秒待 HWM/容器/NAT 收敛后，执行全量只读体检
sh "$DATA/bin/verify_boot.sh"
```

期望看到所有核心项返回 `[OK]` 且 `FAIL=0`。如果刚刚用相同 WAN IP 顶替了旧路由器，建议从容器网络命名空间发 3 个 GARP 刷新上游网关 ARP 缓存：

```sh
CPID=$(docker inspect -f '{{.State.Pid}}' openwrt)
nsenter --net="/proc/$CPID/ns/net" -- \
    arping -U -c 3 -I wan100 -s "$WAN_IP" "$WAN_IP"
```

## 6. 应急回滚

1. 停掉 `autostart.sh` 守护循环与 `watchdog.sh`，杀掉 `natd`/`nat.py`；
2. 如需彻底退出软路由接管，直接 `docker stop openwrt` 并移除 `/mnt/flash/autotest/autostart.sh`，重启设备即可完全回到 V9200 原厂状态（原厂分区与 LMT `192.254.1.16` 始终完好）。
