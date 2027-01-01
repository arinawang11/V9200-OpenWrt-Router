# V9200-OpenWrt-Router

**English** | [简体中文](README.zh-CN.md)

Turn a **ZTE ZXRAN V9200** (5G BBU chassis with a **VSWD1** Intel Atom P5962B Snow Ridge control/switch board) into a production software router, Stratum-1 GNSS/OCXO NTP server, and unified network gateway — running **OpenWrt 24.10.8** inside Docker on the untouched stock vendor kernel (`4.19.82-rt30`, `CONFIG_NETFILTER` disabled).

> **v2 Production Suite (2027-01-01)**: Complete, sanitized production suite verified on live hardware (`65/65` boot verification checks passing): `wan100` macvlan userspace NAT, 4-port plug-and-play LAN (`ETH1–ETH4`) with hardware ASIC switching + bridge isolation, CGEL isolated-core CPU offload (`CPU 21–23`), offline GNSS+OCXO Stratum-1 NTP & IEEE 1588v2 PTP Grandmaster, BSP optical DDM/SerDes & 48h OCXO telemetry, board sensor monitoring, netfilter-free threat-intel blocking & host quarantine, a zero-dependency Web UI, and flash wear-hardened persistence.

## Key Capabilities

| Subsystem | Implementation | Highlights |
|---|---|---|
| **Userspace NAT** | `scripts/host/nat-up.sh` + `nat.py` (or compiled C `natd`) | Works without `CONFIG_NETFILTER`; `/32` WAN + `rp_filter=1` prevents kernel RSTs; automatic `ifindex` & MAC invariant checks; inbound DNAT (`--forward`) |
| **4-Port Plug-and-Play LAN & CPU Offload** | `scripts/host/{panel-port,setup-host}.sh` + `cpu-offload.py` | Maps `ETH1–ETH4` (`eth19`, `eth18`, `eth7`, `eth100`) to `br-lan` on vendor native VLAN 100, enables ASIC inter-LAN hardware egress while isolating WAN (`ETH5`/lgport 50), sets `bridge_slave isolated on` to prevent CPU0 FDB poisoning, locks CPU `performance`, and pins `natd` (`CPU 21`), timing plane (`CPU 22`), and control/UI plane (`CPU 23`) onto zero-contention CGEL isolated cores |
| **Cold-Boot Self-Healing** | `autostart.sh` + `watchdog.sh` + `startup.sh` + `verify_boot.sh` | Survives vendor `start_dockerd.sh` wiping `/var/lib/docker` via dual flash backups (`/mnt/flash/autotest/openwrt-backup{,-b}`) + daily `sda` mirror; copy-truncate log capping & hourly dirty-only flash sync (>99% flash wear reduction); 65-point read-only boot verifier |
| **Offline Stratum-1 NTP & PTP GM** | `scripts/time/*` + `patches/linuxptp-*` + `pkg/gnss-status/` | Onboard u-blox M8 GNSS + OCXO hardware clock disciplining (`ptp2sys.py` + `gnss-sync.py`), read-only `br-lan` IEEE 1588v2 UDPv4 E2E Grandmaster (`ptpgm.py` + `ptp4l`), HTTP Date fallback (`bootclock.sh`) for dead CMOS RTC; exports Stratum-1 NTP (UDP 123) and TAI PTPv2 across all LAN ports |
| **Hardware Telemetry & Faults** | `pkg/hwm-power/` + `scripts/monitoring/{faultd,bsp-telemetry}.py` | Real-time CPU temp, AC voltage/wattage, memory, disk via board API (`:8068`); mtime-cached read-only BSP parser exposing `ETH1–ETH4` SFP28/QSFP28 DDM/SerDes (`/api/optical`) & 48h OCXO DAC/temperature curve (`/api/ocxo`); 5s/60s fault daemon driving Web UI banner, SSH banner, and LAN syslog |
| **Netfilter-Free Security** | `scripts/security/*` | High-confidence IOC blocking (Spamhaus DROP / Feodo C2) via `ip -force -batch` kernel `blackhole` routes + DNS sinkhole + per-host policy-routing quarantine (`ip rule` + table `300+N`) — zero `iptables` required |
| **Unified Web Console** | `pkg/webui/` | Pure HTML/CSS/JS + BusyBox CGI (zero external frameworks or third-party vendor images): Dashboard, Ports (+ Optical DDM/SerDes), Switch, Network/ARP/WAN setup, DHCP, Time/GNSS (skyplot + PTP GM + 48h OCXO SVG chart), Services, Security, System |
| **Optional Switch Integration** | `scripts/monitoring/switch_{poll,cfgd}.*` | Persistent-session Dell OS6 Telnet polling (prevents switch log ring flooding) + whitelisted backup-before-write config runner reading credentials from mode-600 `switch.cred` |

## Repository Layout

```text
├── configs/                 # Example configs (v9200.env, dnsmasq, static ARP, DNAT, switch.cred)
├── docs/                    # Bilingual documentation (Chinese in docs/*.md, English in docs/en/*.md)
│   ├── en/
│   │   ├── architecture.md  # Host/container topology, VLAN 100 + isolated=on L2, CPU 21–23 offload
│   │   ├── hardware.md      # VSWD1 Snow Ridge dual-switch PHY/lane map, NIC-mode limits, QAT, VGCd1
│   │   ├── natd-internals.md # Userspace NAT mechanics (/32, rp_filter, ifindex invariant, DNAT)
│   │   ├── subsystems.md    # GNSS+OCXO NTP/PTP/SyncE, BSP optical/OCXO telemetry, faultd, TI, Web UI
│   │   ├── deployment.md    # End-to-end deployment, SPI read-only backup & flash backup guide
│   │   ├── field-notes.md   # Live V9200 verification snapshots & test results (OK=65 FAIL=0)
│   │   └── troubleshooting.md # Real-world failure modes (ETH2 loop, CGEL isolcpus, ptp4l, ifindex)
│   └── *.md                 # Simplified Chinese counterparts (简体中文版)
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
- Any ZTE or silicon-vendor proprietary binaries, firmware, kernel modules, SDK sources, or vendor scripts (`HWM.EXE`, `bsp_shell`, `DenvertonPwrMon`, etc.).
- Any NDA-restricted / confidential vendor documentation, internal document IDs, register maps, or copyrighted PDFs (all documentation here is based strictly on public specifications and live-hardware inspection).
- Compiled third-party binaries or large tarballs (`openwrt-24.10.8-x86-64-rootfs.tar.gz`, `iproute2`, `uloop.so`, or prebuilt `natd` — see [docs/en/deployment.md](docs/en/deployment.md) for official OpenWrt download links; `scripts/host/nat.py` is included as a working pure-Python fallback).
- Site-specific ISP/campus captive-portal auth scripts, credentials, private IPs, MAC tables, or TLS keys.

## Quick Start (LMT One-Stop Deploy → Plug into LAN → Configure Like a Router)

You do **not** need to hand-copy scripts or manually set up Docker. Plug your computer into the V9200 **LMT** port (`192.254.1.16`, set your PC to `192.254.1.10/16`) and deploy everything in one shot:

### Option A: One-Command Offline Bundle + LMT Push (Recommended when V9200 has no internet yet)

1. **On your Internet-connected PC/Mac/Linux (or Windows Git Bash)**, build the ~6 MB self-contained bundle (automatically fetches official OpenWrt `24.10.8` rootfs + `ip-full` + `uloop.so`):
   ```sh
   git clone https://github.com/arinawang11/V9200-OpenWrt-Router.git
   cd V9200-OpenWrt-Router
   sh scripts/host/prepare-bundle.sh
   ```
2. **Connect your PC to V9200 LMT (`192.254.1.16`)** and deploy directly in one command (or pass `--deploy` in step 1):
   ```sh
   scp v9200-offline-bundle.tar.gz root@192.254.1.16:/tmp/
   ssh root@192.254.1.16 'tar -xzf /tmp/v9200-offline-bundle.tar.gz -C /tmp && sh /tmp/v9200-openwrt-router/install.sh'
   ```
   *(Use `--yes` for zero-prompt defaults: LAN `192.168.10.1/24`, WAN `DHCP`, initial Web UI `admin` / `v9200admin`. Your LMT port `192.254.1.16` is never modified.)*

### Option B: Direct Run on an Internet-Connected V9200 Host

```sh
sh install.sh          # interactive wizard (press Enter for defaults)
# or: sh install.sh --yes --admin-pass YourStrongPass
```

### Then Use It Like a Normal Router

1. **Plug your PC or switch into any front-panel LAN port (`ETH1`, `ETH2`, `ETH3`, or `ETH4`)** — DHCP automatically assigns `192.168.10.100–200`.
2. **Open `http://192.168.10.1` (or `https://192.168.10.1`)** and sign in (`admin` / initial password).
3. **Plug your uplink cable into `ETH5` (WAN)** and configure **WAN (DHCP / Static IPv4 + DNS + MTU)** under **Network**, change the admin password under **System**, and manage **DHCP / Static ARP / GNSS NTP / Security** directly in the browser.
4. *(Optional)* Verify cold-boot persistence anytime on the host with `sh /var/lib/docker/volumes/openwrt-data/_data/bin/verify_boot.sh`.

> Before deploying on a different VSWD1 revision, skim [docs/en/hardware.md](docs/en/hardware.md) and confirm `dmesg` interface names; full manual/custom steps live in [docs/en/deployment.md](docs/en/deployment.md). For full bilingual documentation, see [docs/en/](docs/en/architecture.md) (English) or [docs/](docs/architecture.md) (简体中文).

## License

All scripts, Web UI assets, and documentation in this repository are licensed under the [MIT License](LICENSE).
