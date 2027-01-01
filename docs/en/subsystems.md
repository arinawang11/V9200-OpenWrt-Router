# Subsystems Guide

**English** | [简体中文](../subsystems.md)

Beyond core routing and userspace NAT, this repository ships a full suite of field-tested gateway subsystems for V9200, each independently usable or optional.

## 1. Offline GNSS + OCXO Stratum-1 NTP & IEEE 1588v2 PTP (`scripts/time/` + `pkg/gnss-status/`)

Because the V9200 main control board ships without an RTC battery (cold-booting to year 2021 after power loss), time relies on the onboard **u-blox M8 GNSS + OCXO + Si5381/AD9516 + `/dev/ptp0`** timing hardware, which remains fully functional:
- **`ptp2sys.py`**: runs on the host, continuously disciplining the Linux system clock from the GNSS-locked `/dev/ptp0` PHC (~0.2–0.7 µs offset, setting kernel `ADJ_TAI=37` for `CLOCK_TAI`; 100% offline with zero dependency on WAN or `natd`).
- **`ptpgm.py` + `ptp4l` / `pmc`**: runs on the host and enters the OpenWrt `netns` via `setns()` to serve an **IEEE 1588v2 UDPv4 E2E Grandmaster** on `br-lan` (all `ETH1–ETH4` LAN ports) in **read-only** `free_running=1` + `serverOnly=1` + `clock_servo=nullf` mode (never adjusting `/dev/ptp0` frequency, avoiding PLL conflict with `HWM.EXE`). Polls `:8068/board/clk/state` to dynamically update `clockClass` via `pmc SET GRANDMASTER_SETTINGS_NP` (GNSS locked=`6`, OCXO holdover=`7`, unlocked=`248`). See `patches/linuxptp-4.4-v9200-bridge-tai.patch` (injects true `TAI +37s` on `br-lan` software timestamps and bypasses Linux bridge `ethtool -T` probe errors).
- **`gnss-sync.py`**: reads live GNSS state directly from host `:8068` BspHttpd (falling back to `gnsssvinfo.txt`) and atomically writes ephemeris, fix mode, and per-satellite PRN/elevation/azimuth/C/N0 into `/data/run/gnss.json` for the Web UI (polar skyplot + C/N0 bars) and LuCI.
- **`bootclock.sh` + `clock_probe.py`**: early-boot coarse HTTP `Date` fallback inside the container `netns` if system year `<2024` before GNSS locks.
- **Service export & isolated core**: container `startup.sh` runs BusyBox `ntpd` on `UDP 123` (advertised via `dnsmasq` DHCP Option 42), while `ptpgm.py` serves TAI PTPv2 on `224.0.1.129:319/320` (Domain 0). All timing daemons are pinned to dedicated isolated **`CPU 22`** via `cpu-offload.py` for minimal jitter.

### NTP / PTP (IEEE 1588v2) / SyncE Capability Boundaries

| Protocol | Hardware Support | Availability in This OpenWrt Setup | Details |
|---|---|---|---|
| **NTP** | Native | **Out-of-the-box (Offline Stratum-1)** | `u-blox M8 + OCXO` locks `/dev/ptp0`, `ptp2sys.py` locks system time (~0.2–0.7 µs), and `ntpd` serves LAN `UDP 123`; OCXO provides automatic holdover during GNSS loss. |
| **PTP (IEEE 1588v2)** | Native (`/dev/ptp0` + 1PPS/ToD) | **Working across all LAN ports (sub-µs to µs GM)** | `ice_sw 0.15.0_rc5_33` `TX_HARDWARE` timestamping stalls returning a frozen timestamp to Linux userspace; we instead use kernel-level `SOF_TIMESTAMPING_TX/RX_SOFTWARE` on `br-lan` + true `+37s` TAI offset (disciplined to GNSS+OCXO at ~0.2 µs). Live test across a core switch to an Intel hardware-PTP NIC locked at **`master offset ~0.36 µs`**, `path delay ~27.5 µs`, and exact `PHC - UTC = +37.000 s`. Without ASIC 1588 TC residence correction, telecom G.8275.1 Class-C `<30 ns` is not reachable. |
| **SyncE (G.8261/G.8262)** | Native (Si5381 DPLL + AD9516 + platform SyncE hooks) | **Not directly configurable with open tools (do NOT wipe stock OS)** | **Wiping the stock OS for a mainline kernel does not unlock SyncE — it breaks `8086:1896` and every business port.** SyncE hardware (Si5381 and PHY recovered clock selection) is owned exclusively by proprietary `HWM.EXE`, so mainline `synce4l` cannot drive it. |

## 2. Board Sensor Monitoring & Read-Only BSP Telemetry (`pkg/hwm-power/` + `scripts/monitoring/bsp-telemetry.py`)

- **`hwm-power daemon`**: runs inside OpenWrt and polls host `192.168.99.1:8068` over `veth` for CPU temperature, AC input voltage, chassis power draw (W), memory, and disk stats, feeding both LuCI and the Web UI.
- **`bsp-telemetry.py`**: invoked periodically by `watchdog.sh`; parses existing host logs under `/var/lib/logs/BSP/` strictly read-only with `(mtime, size)` caching and atomically outputs to `/data/run/`:
  - `clockocxolog.txt` → `/data/run/ocxo.json` (converts UTC timestamps to local time; drives `/api/ocxo` for the **Time / GNSS** 48-hour OCXO DAC & crystal temperature dual-axis SVG chart);
  - `OptMoni.log` + `BspMoni.log` → `/data/run/optical.json` (drives `/api/optical` for the **Ports** table showing `ETH1–ETH4` PHY lane, SerDes/FEC mode, transceiver presence, vendor/PN/SN/media, and live DDM temperature/Tx/Rx optical power/bias current, or passive DAC copper label).

## 3. Isolated-Core CPU Offload (`scripts/host/cpu-offload.py`)

- Tailored for CGEL's `isolcpus=16-23` layout and called idempotently on every `watchdog.sh` cycle:
  - Uses libc `sched_setaffinity` with **single-core pins** to lock `natd` to `CPU 21`, timing daemons to `CPU 22`, and control/WebUI daemons to `CPU 23`;
  - Snapshots `ice_sw` NIC IRQ affinity read-only to `/data/run/cpu-offload.json` without fighting the stock host IRQ manager;
  - Completely reversible and non-disruptive to baseline connectivity.

## 4. Multi-Channel Fault Watchdog (`scripts/monitoring/faultd.py` + `faultctl`)

- **Fast loop (5s)**: checks Docker container health, `docker exec` responsiveness, WAN carrier & `wan100`, critical daemons (`uhttpd`, `dnsmasq`, `ntpd`, `dropbear`, `natd`), upstream gateway & internet reachability, `lpm_keepalive` freshness, dual-Flash backup drift (`backup-drift.txt`), and high-severity threat-intel hits in the past 15 minutes.
- **Slow loop (60s, optional)**: if `/data/etc/switch.cred` exists, reuses a single persistent Telnet session to audit core-switch uplink status, STP state, and link flaps (silently skipped when `switch.cred` is absent).
- **Three outputs**:
  1. `/data/run/faults.json` → live top alert bar in the Web UI (5s refresh);
  2. `/data/etc/fault-banner` → Dropbear SSH `-b` login banner;
  3. LAN UDP 514 Syslog broadcast (on state transitions and every 5 min while active).
- **`faultctl`**: CLI helper to inject/clear simulated faults (`sim` / `clear`) and view active alerts.

## 5. Netfilter-Free Threat Intelligence (`scripts/security/`)

Without `iptables` or `nftables`, defense operates via **kernel routing + DNS + policy routing**:
1. **`ti_update.py` (daily IOC refresh)**: downloads open feeds (Feodo C2, Spamhaus DROP, CINS), applies `/data/etc/ti-allowlist.conf`, and produces `/data/ti/iocs.json` plus `dnsmasq` sinkhole rules `/data/ti/block-domains.conf`.
2. **`tiblock.py` (kernel `blackhole` routes)**: installs 9,000+ IOC IP/CIDR `blackhole` routes in 1–2 seconds via `ip -force -batch`, with hard guards protecting RFC 1918, local WAN, and upstream gateway plus a sudden-drop safety circuit breaker.
3. **`tid.py` (out-of-band traffic detector)**: monitors outbound connections and logs hits to daily `hits-YYYYMMDD.jsonl`.
4. **`tiquar.py` (per-host policy-routing quarantine)**: moves LAN hosts with repeated high-confidence C2 hits within a 7-day window (excluding gateway, switch, and `/data/etc/ti-protect.conf`) into isolated routing table `300+N` via `ip rule from <ip> lookup <300+N>`, permitting only `ti-quarantine-allow.conf` destinations and blackholing the rest.
5. **`ti_boot.sh`**: called by `watchdog.sh` to keep daemons alive, refresh IOCs daily, and replay blackhole/quarantine state after container rebuilds.

## 6. Zero-Dependency Unified Gateway Web Console (`pkg/webui/`)

- Pure HTML/CSS/JS + BusyBox Shell CGI (zero build step, zero external CDNs, zero third-party vendor images), deployed automatically by `startup.sh` to container `/www2` and served over HTTP/HTTPS by `uhttpd`.
- Pages: **Dashboard** (system/resources/sensors/6-port live throughput/ARP neighbors & static bindings), **Ports** (+ `ETH1–ETH4` Optical DDM & SerDes panel), **Switch**, **Network** (+ browser WAN DHCP/Static configuration), **DHCP**, **Time / GNSS** (polar skyplot + PTP GM + 48h OCXO dual-axis SVG chart), **Services**, **Security (Threat Intel)**, **System** (password change, reboot, health details).
- Credentials are stored as salted SHA-256 in `/data/etc/webui.pass` (mode 600).

## 7. Optional Core Switch Integration (`scripts/monitoring/switch_*`)

Two daemons for Dell OS6 switches reading credentials from mode-600 `/data/etc/switch.cred` (2 lines: username / password) with `SWITCH_HOST` / `SWITCH_PORT` / `SWITCH_UPLINK` env overrides:
- **`switch_poll.py`**: maintains one persistent Telnet session polling port status, VLANs, and MAC tables every 60s into `/data/run/switch.json` (avoiding short-lived login floods in the switch log ring).
- **`switch_cfgd.py`**: whitelisted structured config runner (VLAN create/delete, Access/Trunk switch, port description/admin state, config save) that **always backs up full `running-config` to dual Flash before writing**, blocks accidental shutdown of uplink `Te1/0/1`, and verifies post-write `show` output.
