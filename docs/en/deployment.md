# Full Deployment Guide (v2 Production · VLAN 100 + 4-Port LAN)

**English** | [简体中文](../deployment.md)

This guide covers greenfield deployment and upgrades of the OpenWrt 24.10.8 router suite on a **stock ZTE V9200 host**. Keep the out-of-band **LMT** port (`192.254.1.16`) directly reachable throughout setup, and optionally take an off-box read-only backup of the stock 32 MiB SPI Flash first (never write to it):

```sh
# Optional read-only safety backup of the stock 32 MiB SPI Flash to your PC
ssh root@192.254.1.16 'dd if=/dev/mtd0ro bs=65536 2>/dev/null' > v9200_vswd1_spi_32mb.bin
```

## 0. One-Stop Automatic Deployment (Recommended via LMT)

To turn a fresh V9200 into a plug-and-play router in minutes, use `install.sh` + `scripts/host/prepare-bundle.sh`:

```sh
# 1) On an Internet-connected PC, build a ~6 MB offline bundle (official OpenWrt 24.10.8 rootfs + ip-full + uloop.so)
sh scripts/host/prepare-bundle.sh

# 2) Plug into V9200 LMT (192.254.1.16; set PC IP to 192.254.1.10/16), upload, and run installer
scp v9200-offline-bundle.tar.gz root@192.254.1.16:/tmp/
ssh root@192.254.1.16 'tar -xzf /tmp/v9200-offline-bundle.tar.gz -C /tmp && sh /tmp/v9200-openwrt-router/install.sh'
```

`install.sh` automatically:
- Creates the persistent Docker volume `openwrt-data`, imports `openwrt:base`, and launches the `--network none` container;
- Installs all host/container/time/monitoring/security scripts (including `cpu-offload.py`, `bsp-telemetry.py`, `ptpgm.py`) and the Web UI (including `/api/optical`, `/api/ocxo`, and browser WAN setup), generating `v9200.env`, `dnsmasq-lan.conf`, and salted SHA-256 `webui.pass`;
- Runs `setup-host.sh` → `startup.sh` → `panel-port.sh` (`ETH1–ETH4` plug-and-play LAN + `isolated=on`) → `nat-up.sh` (uses bundled `nat.py` out of the box, or switches automatically to a self-compiled C `/data/bin/natd` if present);
- Mirrors everything to dual Flash backups (`/mnt/flash/autotest/openwrt-backup{,-b}`), installs `/mnt/flash/autotest/autostart.sh`, and starts `watchdog.sh`.

Afterwards, plug any PC/switch into **ETH1–ETH4**, open `http://192.168.10.1`, and configure **ETH5 (WAN)** under **Network** (DHCP or static IPv4 + DNS + MTU) directly in the browser.

*(For manual step-by-step installation, follow Sections 1–6 below.)*

## 1. Prepare External Dependencies (No Binaries Shipped in Repo)

1. **OpenWrt x86/64 rootfs**: download official `openwrt-24.10.8-x86-64-rootfs.tar.gz` (~4.6 MB) into `/data/`.
2. **`iproute2` (`ip-full`)**: container BusyBox `ip` does not support `bridge_slave isolated on`. Extract `ip-full` + `libbpf` + `libelf` shared libraries from official OpenWrt 24.10.8 packages into `/data/pkg/iproute2/` (referenced by `startup.sh` and `panel-port.sh`).
3. **`ucode-mod-uloop` (optional, for LuCI `system-stub.uc`)**: extract `uloop.so` into `/data/pkg/ucode-mod-uloop/uloop.so`.
4. **Userspace NAT binary**:
   - Recommended: place your self-compiled static C `natd` binary at `/data/bin/natd` (`chmod +x`);
   - Fallback: set `NAT_IMPL=py` to use bundled `scripts/host/nat.py` (~455 Mbps).
5. **IEEE 1588v2 PTP Grandmaster binaries (optional)**: apply `patches/linuxptp-4.4-v9200-bridge-tai.patch` to upstream `linuxptp 4.4`, statically compile `ptp4l` and `pmc` into `/data/bin/`, and copy `configs/ptp4l.conf.example` to `/data/etc/ptp4l.conf` — `watchdog.sh` will automatically launch `ptpgm.py`.

## 2. Install Scripts, Packages & Configs

Run on the V9200 host:

```sh
DATA=/var/lib/docker/volumes/openwrt-data/_data
docker volume create openwrt-data >/dev/null 2>&1 || true
mkdir -p "$DATA/bin" "$DATA/etc" "$DATA/pkg" "$DATA/logs" "$DATA/run" "$DATA/ti"

# 1) Flatten scripts into $DATA/bin/
cp scripts/host/* scripts/container/* scripts/time/* scripts/monitoring/* scripts/security/* "$DATA/bin/"
chmod +x "$DATA/bin/"*.sh "$DATA/bin/"*.py "$DATA/bin/faultctl"

# 2) Install packages and Web UI
cp -a pkg/hwm-power pkg/gnss-status pkg/webui "$DATA/pkg/"
chmod 755 "$DATA/pkg/webui/www/api/"*

# 3) Copy example configs and edit for your subnet
cp configs/v9200.env.example        "$DATA/etc/v9200.env"
cp configs/dnsmasq.conf.example     "$DATA/etc/dnsmasq-lan.conf"
cp configs/arp-static.conf.example  "$DATA/etc/arp-static.conf"
cp configs/nat-forward.conf.example "$DATA/etc/nat-forward.conf"
cp configs/network.uci.example      "$DATA/network"
# Optional PTP GM config:
# cp configs/ptp4l.conf.example     "$DATA/etc/ptp4l.conf"

# Optional core-switch integration (mode 600):
# cp configs/switch.cred.example "$DATA/etc/switch.cred" && chmod 600 "$DATA/etc/switch.cred"
```

> **Important**: default placeholders use `192.168.10.0/24` (`.1` gateway, `.2` switch) and `203.0.113.10` (WAN). If your subnets differ, update `v9200.env`, `dnsmasq-lan.conf`, and any subnet validators across `setup-host.sh`, `startup.sh`, `nat-up.sh`, `faultd.py`, and `pkg/webui`.

## 3. Passwords, SSH Keys & Timezone

- **Web UI password**: write salted SHA-256 hash to `$DATA/etc/webui.pass` (`chmod 600`; format in `pkg/webui/www/api/_lib.sh`).
- **SSH public key**: place your key in `$DATA/etc/authorized_keys` (`chmod 600`); `autostart.sh` and `startup.sh` automatically provision both host and container Dropbear.
- **Persistent container root password**: run `passwd` inside the container, then `sh /data/bin/persist-root-hash.sh` to save `/data/etc/root.hash`.
- **Early-boot timezone**: copy `/usr/share/zoneinfo/Asia/Shanghai` (or your local zoneinfo) to `$DATA/etc/defaultzone.cst` so static `natd` does not lock into UTC on boot.

## 4. Dual Flash Backups & Cold-Boot Entry

Because stock `start_dockerd.sh` may reset `/var/lib/docker` on cold boot, mirror `$DATA` to both persistent Flash trees and install `autostart.sh`:

```sh
BK1=/mnt/flash/autotest/openwrt-backup
BK2=/mnt/flash/autotest/openwrt-backup-b
mkdir -p "$BK1" "$BK2"
cp -a "$DATA/." "$BK1/"
cp -a "$DATA/." "$BK2/"

cp "$DATA/bin/autostart.sh" /mnt/flash/autotest/autostart.sh
chmod +x /mnt/flash/autotest/autostart.sh
```

## 5. First Launch & Verification

```sh
# 1) Start supervision chain (image import -> container -> setup-host -> startup -> panel-port -> nat-up)
sh /mnt/flash/autotest/autostart.sh

# 2) Wait ~60-90 seconds for HWM/container/NAT convergence, then run read-only verifier
sh "$DATA/bin/verify_boot.sh"
```

All checks should report `[OK]` with `FAIL=0`. If replacing an old router using the same WAN IP, send 3 gratuitous ARPs from inside the container netns to flush the upstream gateway's ARP cache:

```sh
CPID=$(docker inspect -f '{{.State.Pid}}' openwrt)
nsenter --net="/proc/$CPID/ns/net" -- \
    arping -U -c 3 -I wan100 -s "$WAN_IP" "$WAN_IP"
```

## 6. Clean Rollback

1. Stop the `autostart.sh` loop, `watchdog.sh`, and `natd`/`nat.py`;
2. Run `docker stop openwrt`, remove `/mnt/flash/autotest/autostart.sh`, and reboot to return cleanly to stock V9200 behavior (stock partitions and LMT `192.254.1.16` are never altered).
