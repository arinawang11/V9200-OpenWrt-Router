# Architecture Design (v2 Production)

**English** | [简体中文](../architecture.md)

This document describes the production **VLAN 100 + 4-Port Plug-and-Play LAN + Isolated-Core CPU Offload + Userspace NAT** architecture running on the ZTE V9200 (VSWD1). Legacy VLAN 16 (`eth16.16`) experiment notes remain archived in [natd-internals.md](natd-internals.md) and [field-notes.md](field-notes.md).

## 1. Host vs. `--network none` Container Topology

The vendor OS (CGEL `4.19.82-rt30`) runs on a read-only/tmpfs rootfs without `CONFIG_NETFILTER`. OpenWrt 24.10.8 runs overlaid inside a `--network none` Docker container so it never collides with the stock network stack or LMT out-of-band management:

```text
┌───────────────────────────────────────────────────────────────────────────┐
│ V9200 Stock Host (CGEL 4.19.82-rt30, no CONFIG_NETFILTER, isolcpus=16-23) │
│   ├── HWM.EXE (Board API :8068 + switch ushell control + GNSS/OCXO PLL)   │
│   ├── ice_sw (Integrated switch driver exposing front-panel & LMT ports)  │
│   ├── autostart.sh -> watchdog.sh (15s loop + dual-Flash self-healing)    │
│   ├── panel-port.sh (ASIC VLAN 100 + hardware LAN egress + 60s healing)   │
│   ├── nat-up.sh -> natd / nat.py (injected via nsenter, pinned CPU 21)    │
│   ├── gnss-sync.py + ptp2sys.py + ptpgm.py (timing daemons, CPU 22)       │
│   ├── cpu-offload.py (CPU 21-23 idempotent offload + read-only IRQ snap)  │
│   ├── bsp-telemetry.py (read-only /var/lib/logs/BSP -> ocxo/optical JSON) │
│   ├── faultd.py (5s/60s checks -> JSON + SSH Banner + Syslog, CPU 23)     │
│   └── ti_boot.sh / tid.py / tiblock.py / tiquar.py (netfilter-free TI)    │
│                                                                           │
│   veth-ow (192.168.99.1/30) ◄──────────► veth-ow-c (192.168.99.2/30)      │
│                                                                           │
│  ┌─────────────────────────────────────────────────────────────────────┐  │
│  │ Docker Container: openwrt (--network none, NET_ADMIN + NET_RAW)     │  │
│  │   ├── br-lan (192.168.10.1/24)                                      │  │
│  │   │     ├── eth19  (ETH1, 25G/10G SFP28, isolated=on)               │  │
│  │   │     ├── eth18  (ETH2, 25G/10G SFP28, isolated=on)               │  │
│  │   │     ├── eth7   (ETH3, 100G QSFP28,  isolated=on)                │  │
│  │   │     └── eth100 (ETH4, 100G QSFP28,  isolated=on)                │  │
│  │   ├── wan100@eth16 (ETH5, 1G RJ45, macvlan, /32 + rp_filter=1)      │  │
│  │   ├── mv-ow@eth1   (LMT shared macvlan, 192.254.1.17/16)            │  │
│  │   ├── tun0         (169.254.255.1/30, default route -> natd/nat.py) │  │
│  │   └── Services: ubusd / rpcd / system-stub / uhttpd(/www2) /        │  │
│  │                 dnsmasq / ntpd / dropbear / hwm-power               │  │
│  └─────────────────────────────────────────────────────────────────────┘  │
└───────────────────────────────────────────────────────────────────────────┘
```

Key design choices:
- **No `procd` inside the container**: a bare OpenWrt rootfs container does not run `procd`; `scripts/container/startup.sh` idempotently starts every service directly, and `system-stub.uc` provides `system.board` / `system.info` on `ubus`.
- **Host-side `nsenter` for netns operations**: container BusyBox `ip` lacks `type macvlan` / `bridge_slave`, and `/proc/sys` + `/sys` are mounted read-only inside the container. Therefore WAN macvlan creation, sysctls (`rp_filter`/`arp_ignore`), NAT launch, `br-lan` PTP GM binding, and batch threat-intel route updates all run from the host via `nsenter --net=/proc/<CPID>/ns/net`.

## 2. Layer-2 Design: Plug-and-Play `ETH1–ETH4` & Preventing FDB Poisoning

Historically, plugging a second cable into `ETH2` immediately broke connectivity across the entire LAN, and `ETH3`/`ETH4` were unusable. Root-cause analysis identified three requirements:

1. **Vendor Native VLAN 100 Learning Domain**: only the stock **VLAN 100** domain on the switch ASIC has full `is_learning=1` FDB learning enabled. `panel-port.sh` assigns all five front-panel business ports (`lgport 10/20/30/40/50`) to `pvid=100`, `[100:untag]`.
2. **ASIC Hardware Egress Matrix Separating LAN and WAN**:
   - All four LAN ports `{10, 20, 30, 40}` enable pairwise hardware egress (`esw_port_egress_set p,3,peer`) so inter-LAN traffic switches at wire speed inside the ASIC without hitting the CPU.
   - WAN port `50` has egress bidirectionally removed from every LAN port (`esw_port_egress_set p,4,50` and `50,4,p`), providing strict hardware L2 isolation despite sharing native VLAN 100.
3. **Eliminating the `ETH2` Outage via `bridge_slave isolated on`**:
   - On the switch ASIC, `ETH1–ETH4` share a single CPU uplink port `CPU0 (800)`.
   - If the Linux software bridge `br-lan` forwards broadcast/unknown-unicast frames between its member ports, plugging in a second port reflects LAN MACs learned on port 1 back into `CPU0 (800)` via port 2. The ASIC FDB immediately re-learns every LAN host MAC on `CPU0`, and split-horizon drops all subsequent traffic.
   - **Solution**: using OpenWrt's `iproute2` (`ip-full`), every `br-lan` member (`eth19`, `eth18`, `eth7`, `eth100`) is forced to **`isolated=on`**. As a result:
     - **Client ↔ Gateway (`br-lan` local stack / NAT / DHCP / NTP / PTP)**: works normally;
     - **Client ↔ Client (across front-panel ports)**: switches directly inside the hardware ASIC and never reflects through the software bridge back to `CPU0`.

## 3. Data Plane (LAN ↔ WAN) & Isolated-Core CPU Offload

### Egress (LAN → WAN)
```text
LAN Client -> ETH1..ETH4 -> br-lan (192.168.10.1/24)
  -> Kernel route lookup (including TI blackhole routes & quarantine policy rules)
  -> default dev tun0 (169.254.255.1/30)
  -> natd / nat.py (AF_PACKET reads tun0 -> rewrites src IP/port & checksums, pinned CPU 21)
  -> wan100@eth16 (AF_PACKET inject, dedicated fixed MAC) -> Upstream Gateway
```

### Ingress (WAN → LAN)
```text
Upstream Gateway -> ETH5 (eth16) -> wan100 (macvlan, IP/32)
  ├── AF_PACKET tap -> natd / nat.py reverses NAT table -> injects tun0 -> br-lan -> LAN
  └── Kernel stack copy -> /32 has no connected route + rp_filter=1 -> silent drop (zero TCP RST)
```

### Host Tuning & CGEL Isolated-Core Offload (`setup-host.sh` + `cpu-offload.py`)
- **Frequency lock**: `setup-host.sh` locks all non-isolated CPUs to the `performance` governor (2.2 GHz).
- **NIC IRQ policy**: empirical testing shows a stock host daemon periodically resets `ice_sw` NIC IRQs back to `CPU 1–5` (`eth19→1, eth16→2, eth18→3, eth7→4, eth100→5`). To avoid fighting the vendor daemon and causing IRQ bounce, `cpu-offload.py` only snapshots IRQ affinity read-only. Meanwhile, the container `/sys` mount is read-only (`rps=000000`), which pairs cleanly with dedicated single-core per-NIC IRQs.
- **Isolated-core offloading (`isolcpus=16-23`)**: 3,900+ vendor BBU threads crowd `CPU 0–15`, leaving `CPU 18–23` completely idle. Note a critical CGEL scheduler quirk: **passing a multi-CPU mask (e.g., `20-21`) on isolated CPUs causes CGEL to filter the `(actual)` mask empty — single-core pins must be used**. Every `watchdog.sh` tick calls `cpu-offload.py` idempotently to pin critical userspace planes onto three zero-contention physical cores:
  - **`CPU 21`**: `natd` userspace NAT engine (exclusive core, zero vendor thread contention);
  - **`CPU 22`**: real-time timing plane (`ptpgm.py`, `ptp4l`, `ptp2sys.py`, `ntpd` — isolated from network/UI bursts);
  - **`CPU 23`**: control & monitoring plane (`uhttpd`, `dnsmasq`, `faultd.py`, `gnss-sync.py`, `tid.py`, `switch_poll.py`).

## 4. Persistence, Dual Backups & Flash Wear Reduction

Under certain cold-boot conditions, the vendor script `start_dockerd.sh` wipes `/var/lib/docker/*`, and container root filesystems live in tmpfs. Persistence is therefore three-layered:

1. **Boot Entry (`/mnt/flash` persistent ext4)**: `autostart.sh` runs early in `rcS`, pre-seeds `/zone/usr/share/zoneinfo/defaultzone` (preventing statically linked `natd` from caching UTC permanently), restores SSH `authorized_keys`, and launches the outer supervision loop for `watchdog.sh` and `panel-port.sh`.
2. **Triple-Copy Drift Protection**:
   - Live volume: `/var/lib/docker/volumes/openwrt-data/_data` (`/data` inside container)
   - Dual Flash backups: `/mnt/flash/autotest/openwrt-backup` and `openwrt-backup-b` (daily diff written to `backup-drift.txt`, surfaced by `faultd`)
   - Off-Flash daily mirror: synced to `sda` (`/var/lib/router-backup`) to guard against `/dev/sdb6` DOM failure.
3. **Flash Wear Hardening**:
   - `watchdog.sh` caps logs >1 MB to 512 KB via **copy-truncate** (`tail > .cut && cat .cut > log`), preserving open file descriptor inodes for long-running daemons;
   - Flash log mirroring runs once per hour, syncing only files newer than their destination (`-nt`) and capping each mirrored log at 256 KB — cutting useless Flash writes from ~2.5 GB/day by >99%.
