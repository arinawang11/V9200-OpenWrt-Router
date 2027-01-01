# V9200-OpenWrt-Router

**English** | [简体中文](README.zh-CN.md)

Turn a **ZTE ZXRAN V9200** (5G BBU chassis with a **VSWD1** Intel Atom P5962B Snow Ridge control/switch board) into a production software router, Stratum-1 GNSS/OCXO NTP server, and unified network gateway — running **OpenWrt 24.10.8** inside Docker on the untouched stock vendor kernel (`4.19.82-rt30`, `CONFIG_NETFILTER` disabled).

> **v2 Upgrade (2027-01-01)**: This release replaces the legacy VLAN 16 (`eth16.16`) experiment with the complete, sanitized production suite verified on live hardware (`59/59` boot verification checks passing): `wan100` macvlan userspace NAT, 4-port plug-and-play LAN (`ETH1–ETH4`) with hardware ASIC switching + bridge isolation, offline GNSS+OCXO Stratum-1 NTP, board sensor monitoring, netfilter-free threat-intel blocking & host quarantine, a zero-dependency Web UI, and flash wear-hardened persistence.

## Key Capabilities

| Subsystem | Implementation | Highlights |
|---|---|---|
| **Userspace NAT** | `scripts/host/nat-up.sh` + `nat.py` (or compiled C `natd`) | Works without `CONFIG_NETFILTER`; `/32` WAN + `rp_filter=1` prevents kernel RSTs; automatic `ifindex` & MAC invariant checks; inbound DNAT (`--forward`) |
| **4-Port Plug-and-Play LAN** | `scripts/host/panel-port.sh` + `setup-host.sh` | Maps `ETH1–ETH4` (`eth19`, `eth18`, `eth7`, `eth100`) to `br-lan` on vendor native VLAN 100, enables ASIC inter-LAN hardware egress while isolating WAN (`ETH5`/lgport 50), sets `bridge_slave isolated on` to prevent CPU0 FDB poisoning, locks CPU `performance` governor & pins 6 `ice_sw` IRQs |
| **Cold-Boot Self-Healing** | `autostart.sh` + `watchdog.sh` + `startup.sh` + `verify_boot.sh` | Survives vendor `start_dockerd.sh` wiping `/var/lib/docker` via dual flash backups (`/mnt/flash/autotest/openwrt-backup{,-b}`) + daily `sda` mirror; copy-truncate log capping & hourly dirty-only flash sync (>99% flash wear reduction); 59-point read-only boot verifier |
| **Offline Stratum-1 NTP** | `scripts/time/*` + `pkg/gnss-status/` | Onboard GNSS + OCXO hardware clock disciplining (`ptp2sys.py` + `gnss-sync.py`) + HTTP Date fallback (`bootclock.sh`) for dead CMOS RTC; exports Stratum-1 NTP on UDP 123 |
| **Hardware Monitoring & Faults** | `pkg/hwm-power/` + `scripts/monitoring/faultd.py` | Real-time CPU temp, AC voltage/wattage, memory, disk via board API (`:8068`); 5s fast / 60s slow fault daemon driving Web UI banner, Dropbear SSH login banner, and LAN syslog broadcast |
| **Netfilter-Free Security** | `scripts/security/*` | High-confidence IOC blocking (Spamhaus DROP / Feodo C2) via `ip -force -batch` kernel `blackhole` routes + DNS sinkhole + per-host policy-routing quarantine (`ip rule` + table `300+N`) — zero `iptables` required |
| **Unified Web Console** | `pkg/webui/` | Pure HTML/CSS/JS + BusyBox CGI (zero external frameworks or third-party vendor images): Dashboard, Ports, Switch, Network/ARP, DHCP, Time/GNSS, Services, Security, System |
| **Optional Switch Integration** | `scripts/monitoring/switch_{poll,cfgd}.*` | Persistent-session Dell OS6 Telnet polling (prevents switch log ring flooding) + whitelisted backup-before-write config runner reading credentials from mode-600 `switch.cred` |

## Repository Layout

```text
├── configs/                 # Example configs (v9200.env, dnsmasq, static ARP, DNAT, switch.cred)
├── docs/
│   ├── architecture.md      # Host/container topology, VLAN 100 + isolated=on L2 design, persistence
│   ├── hardware.md          # VSWD1 Snow Ridge hardware, ETH1–ETH5 + LMT mapping, 25G/100G notes
│   ├── natd-internals.md    # Userspace NAT mechanics (/32, rp_filter, ifindex invariant, DNAT)
│   ├── subsystems.md        # GNSS+OCXO NTP, HWM sensors, faultd, netfilter-free TI, Web UI, switch
│   ├── deployment.md        # End-to-end deployment & flash backup guide
│   ├── field-notes.md       # Live V9200 verification snapshots & test results
│   └── troubleshooting.md   # Real-world failure modes (ETH2 loop, ifindex drift, tmpfs /www2, UTC)
├── scripts/
│   ├── host/                # Run on V9200 vendor host (autostart, watchdog, setup-host, panel-port, nat)
│   ├── container/           # Run inside OpenWrt container (startup, system-stub, arp-static)
│   ├── time/                # GNSS + OCXO disciplining & HTTP bootclock
│   ├── monitoring/          # faultd, faultctl, optional Dell OS6 switch poll/config daemons
│   └── security/            # Netfilter-free threat-intel engine, blackhole routes, host quarantine
└── pkg/
    ├── hwm-power/           # Board power/sensor daemon + LuCI app
    ├── gnss-status/         # GNSS satellite status LuCI app
    └── webui/               # Self-contained Unified Gateway Web UI (pure CSS/JS/CGI)
```

## What Is Intentionally Excluded

To keep this repository legally clean, safe, and portable across sites, it **never** includes:
- Any ZTE proprietary binaries, firmware, kernel modules, or vendor scripts (`HWM.EXE`, `bsp_shell`, `DenvertonPwrMon`, etc.).
- Compiled third-party binaries or large tarballs (`openwrt-24.10.8-x86-64-rootfs.tar.gz`, `iproute2`, `uloop.so`, or prebuilt `natd` — see [docs/deployment.md](docs/deployment.md) for official OpenWrt download links; `scripts/host/nat.py` is included as a working pure-Python fallback).
- Site-specific ISP/campus captive-portal auth scripts, credentials, private IPs, MAC tables, or TLS keys.

## Quick Start

1. Read [docs/hardware.md](docs/hardware.md) and confirm interface mappings (`dmesg`) on your own VSWD1 board revision before touching production ports.
2. Back up original partitions and keep LMT (`192.254.1.16`) reachable at all times.
3. Follow [docs/deployment.md](docs/deployment.md) to copy `scripts/*/*` into `/data/bin/`, `pkg/*` into `/data/pkg/`, and customize `configs/*.example` into `/data/etc/`.
4. Run `sh /data/bin/verify_boot.sh` on the host after cold boot to verify every subsystem.

## License

All scripts, Web UI assets, and documentation in this repository are licensed under the [MIT License](LICENSE).
