# V9200-OpenWrt-Router

**English** | [简体中文](README.zh-CN.md)

I run a retired ZTE ZXRAN V9200 5G BBU (with a VSWD1 control/switch board in slot 1) as my main router and local NTP/PTP time server. The stock vendor OS and kernel (`4.19.82-rt30`, built without `CONFIG_NETFILTER`) stay untouched. No flashing, no repartitioning. OpenWrt 24.10.8 sits on top inside a Docker container.

Earlier commits in this repo were notes from a VLAN 16 (`eth16.16`) experiment that topped out around 27 Mbps on egress. This branch holds what actually runs on the box now: `wan100` macvlan on the vendor's native VLAN 100, all four front-panel optical ports wired up as plug-and-play LAN, userspace NAT, offline GNSS+OCXO time sync, and a small Web UI. Everything here has been stripped of site-specific IPs and credentials; `verify_boot.sh` currently checks 65 items after a cold boot and passes all 65.

## What is actually running on this box

Because the host kernel has no netfilter, installing standard OpenWrt firewall or NAT packages won't do anything. Instead, the work splits between host scripts and a `--network none` OpenWrt container.

For WAN and LAN routing, packets leave `br-lan` into `tun0`, get rewritten in userspace (`scripts/host/nat-up.sh`, `nat.py`, or a self-built static C `natd`), and go out `wan100@eth16` (ETH5). Giving `wan100` a `/32` address plus `rp_filter=1` stops the host kernel from firing TCP RSTs at inbound replies. `nat-up.sh` checks the live `ifindex` and MAC every 15 seconds so recreating the interface doesn't silently blackhole traffic, and inbound DNAT (`--forward`) reads from `/data/etc/nat-forward.conf`. On the LAN side (`scripts/host/panel-port.sh`, `setup-host.sh`), ETH1–ETH4 (`eth19`, `eth18`, `eth7`, `eth100`) all sit in `br-lan` over vendor native VLAN 100. East-west traffic between those four ports switches directly in the ASIC while WAN (ETH5 / `lgport 50`) stays isolated in hardware. Every `br-lan` slave has `isolated=on` set via `ip-full`; without that flag, plugging a second cable into ETH2 reflects LAN MACs back into `CPU0` and kills the whole network immediately.

A few other pieces keep the box useful day to day:

- CPU pinning (`scripts/host/cpu-offload.py`): stock CGEL boots with `isolcpus=16-23`, piling 3,900+ vendor threads onto cores 0–15 while cores 18–23 sit idle. The script pins `natd` to CPU 21, NTP/PTP daemons to CPU 22, and control/Web UI processes to CPU 23 with single-core masks (CGEL drops multi-core masks on isolated cores).
- Offline Stratum-1 NTP and PTP (`scripts/time/`, `patches/linuxptp-4.4-v9200-bridge-tai.patch`, `pkg/gnss-status/`): the board has no CMOS/RTC battery at all (cold boots reset to year 2021), so `bootclock.sh` grabs rough time over HTTP `Date` early on, then `ptp2sys.py` locks system time to the onboard u-blox M8 GNSS + OCXO (`/dev/ptp0`, typically within 0.2–0.7 µs). BusyBox `ntpd` serves UDP 123, and `ptpgm.py` + patched `ptp4l` serve read-only TAI IEEE 1588v2 PTPv2 on `br-lan` without touching `/dev/ptp0`.
- Sensors, optics, and faults (`pkg/hwm-power/`, `scripts/monitoring/faultd.py`, `bsp-telemetry.py`): reads AC voltage, wattage, and CPU temp from the host `:8068` API, parses `/var/lib/logs/BSP/` read-only (mtime/size cached) for ETH1–ETH4 transceiver DDM/SerDes info and a 48-hour OCXO curve, and forwards fault alerts to the Web UI bar, SSH login banner, and LAN syslog.
- Threat-intel blocking without iptables (`scripts/security/`): daily Spamhaus DROP / Feodo C2 lists go straight into kernel `blackhole` routes (`ip -force -batch`, ~9,000 entries in a second or two), paired with `dnsmasq` sinkholing and per-host policy-routing quarantine (`ip rule` + table `300+N`).
- Web UI (`pkg/webui/`): plain HTML/CSS/JS backed by BusyBox CGI. No build step, no CDN links, no vendor logos. Covers Dashboard, Ports (with optical DDM/SerDes), optional Dell OS6 switch polling/config (`switch.cred`, mode 600), Network/ARP/WAN settings, DHCP, Time/GNSS (skyplot + PTP GM + 48h OCXO chart), Services, Security, and System.
- Surviving cold boots (`autostart.sh`, `watchdog.sh`, `startup.sh`, `verify_boot.sh`): vendor `start_dockerd.sh` can wipe `/var/lib/docker` on boot, so everything mirrors to two Flash trees (`/mnt/flash/autotest/openwrt-backup{,-b}`) plus a daily copy on `sda`. Logs cap via copy-truncate and only sync dirty files hourly so the 2 GB USB DOM doesn't wear out.

## Installing it

You don't have to copy files around by hand. Plug a computer into the front-panel **LMT** port (`192.254.1.16`, give your PC `192.254.1.10/16`) and let the installer handle it. Your LMT IP stays untouched as a rescue backdoor.

### If the V9200 doesn't have internet yet (offline bundle)

On a machine that has internet access (Linux, macOS, or Windows Git Bash), pack the repo together with the official OpenWrt `24.10.8` rootfs, `ip-full`, and `uloop.so` (~6 MB total):

```sh
git clone https://github.com/arinawang11/V9200-OpenWrt-Router.git
cd V9200-OpenWrt-Router
sh scripts/host/prepare-bundle.sh
```

Then move the cable to the V9200 LMT port and run the installer (or skip this step by passing `--deploy root@192.254.1.16 -- --yes` to `prepare-bundle.sh`):

```sh
scp v9200-offline-bundle.tar.gz root@192.254.1.16:/tmp/
ssh root@192.254.1.16 'tar -xzf /tmp/v9200-offline-bundle.tar.gz -C /tmp && sh /tmp/v9200-openwrt-router/install.sh'
```

Passing `--yes` uses the defaults: LAN `192.168.10.1/24`, WAN `DHCP`, Web UI `admin` / `v9200admin`.

### If the V9200 host is already online

```sh
sh install.sh
# or non-interactive:
sh install.sh --yes --admin-pass YourStrongPass
```

### After install

1. Plug your PC or switch into any of `ETH1`–`ETH4`. DHCP hands out `192.168.10.100–200`.
2. Open `http://192.168.10.1` (or HTTPS) and sign in as `admin`.
3. Plug your uplink into `ETH5`, set DHCP or static IPv4/DNS/MTU under **Network**, and change the admin password under **System**.
4. Whenever you want to check that a cold reboot came back clean, run `sh /var/lib/docker/volumes/openwrt-data/_data/bin/verify_boot.sh` on the host.

Before trying this on a different VSWD1 hardware revision or firmware build, check `dmesg` interface names against [docs/en/hardware.md](docs/en/hardware.md). Manual step-by-step setup is in [docs/en/deployment.md](docs/en/deployment.md).

## Layout

```text
├── install.sh               # Host-side interactive / --yes installer
├── configs/                 # Example configs (v9200.env, dnsmasq, static ARP, DNAT, ptp4l, switch.cred)
├── patches/                 # linuxptp 4.4 patch for br-lan software TAI timestamps
├── docs/                    # Full Chinese (docs/*.md) and English (docs/en/*.md) docs
│   ├── en/
│   │   ├── architecture.md  # Host/container layout, VLAN 100 + isolated=on, CPU 21–23 offload
│   │   ├── hardware.md      # VSWD1 dual-switch PHY/lane map, NIC-mode limits, QAT, VGCd1 notes
│   │   ├── natd-internals.md # Why /32 + rp_filter=1, ifindex tracking, DNAT
│   │   ├── subsystems.md    # GNSS+OCXO NTP/PTP/SyncE limits, BSP telemetry, faultd, TI, Web UI
│   │   ├── deployment.md    # Manual setup, read-only SPI backup, Flash backups, rollback
│   │   ├── field-notes.md   # Live test snapshots (OK=65 FAIL=0)
│   │   └── troubleshooting.md # Real breakages (ETH2 loop, CGEL isolcpus, ptp4l, ifindex, UTC)
│   └── *.md                 # Chinese versions
├── scripts/
│   ├── host/                # autostart, watchdog, setup-host, panel-port, nat, cpu-offload, verify_boot
│   ├── container/           # startup, system-stub, arp-static, persist-root-hash
│   ├── time/                # gnss-sync, ptp2sys, ptpgm, bootclock
│   ├── monitoring/          # faultd, faultctl, bsp-telemetry, optional Dell OS6 switch scripts
│   └── security/            # Netfilter-free blackhole route & quarantine scripts
└── pkg/
    ├── hwm-power/           # Board power collector + LuCI view
    ├── gnss-status/         # GNSS status LuCI view
    └── webui/               # Standalone Web UI (HTML/CSS/JS + BusyBox CGI)
```

## What is not in this repo

- No ZTE or silicon-vendor binaries, firmware, kernel modules, SDK code, or stock scripts (`HWM.EXE`, `bsp_shell`, etc.).
- No NDA-restricted documents, confidential doc IDs, register manuals, or vendor PDFs. Everything in `docs/` comes from public specs and direct inspection of the running box.
- No large prebuilt tarballs or compiled binaries (`openwrt-24.10.8-x86-64-rootfs.tar.gz`, `ip-full`, `uloop.so`, or compiled `natd`). `prepare-bundle.sh` pulls the official OpenWrt files directly, and `scripts/host/nat.py` works out of the box as a Python fallback.
- No private ISP/campus login scripts, credentials, real LAN/WAN IPs, MAC tables, or TLS keys.

## License

MIT ([LICENSE](LICENSE)).
