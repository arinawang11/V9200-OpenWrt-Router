# Live Field Notes & Verification Logs

**English** | [简体中文](../field-notes.md)

The records below come from live verification on a **ZTE V9200** (VSWD1, Intel Atom P5962B 24C, CGEL `4.19.82-rt30`, OpenWrt 24.10.8 container). All site-specific IPs, serial numbers, and device identifiers are sanitized.

## 2027-01-01 (Late): Isolated-Core Offload + BSP Telemetry Web UI + PTP GM Full Verification

| Check Area | Live Observed Result |
|---|---|
| **Isolated-Core CPU Offload (`CPU 21–23`)** | Verified live `PSR` & `Cpus_allowed_list`: `natd` pinned on **`CPU 21`** (`21(actual)`), timing plane (`ptpgm.py` / `ptp4l` / `ptp2sys.py` / `ntpd`) on **`CPU 22`** (`22(actual)`), control/UI plane (`uhttpd` / `dnsmasq` / `faultd.py` / `gnss-sync.py` / `tid.py` / `switch_poll.py`) on **`CPU 23`** (`23(actual)`); re-running `cpu-offload.py` returns `offload ok (no changes)` with 0% WAN loss |
| **IEEE 1588v2 PTP Grandmaster** | True-TAI UDPv4 E2E GM on `br-lan` (Domain 0, `clockClass=6`); locked a downstream Intel hardware-PTP NIC across a core switch to **`master offset ~0.36 µs`**, `path delay ~27.5 µs`, and exact `PHC - UTC = +37.000 s` |
| **Optical / SerDes & 48h OCXO Telemetry** | `bsp-telemetry.py` read-only export powering `/api/optical` (`ETH1` `SFI 10G` 2 m passive DAC, `ETH2` `AUI`, `ETH3/ETH4` `CAUI4/CL91`) and `/api/ocxo` (48-hour OCXO DAC 5.21–5.57 and crystal temperature 32.6–37.7 °C dual-axis SVG chart) |
| **Read-Only SPI Flash Backup** | Streamed full 32 MiB `/dev/mtd0ro` off-box and verified bit-exact SHA-256 (zero writes) |
| **Full Boot Verification** | `verify_boot.sh` **`OK=65, FAIL=0`**, both Flash backups (`BK1`/`BK2`) bit-identical |

## 2027-01-01 (Early): v2 4-Port Plug-and-Play LAN + Tuning + Flash Wear Verification

| Check Area | Live Observed Result |
|---|---|
| **4-Port Standard LAN** | `ETH1(eth19)`, `ETH2(eth18)`, `ETH3(eth7)`, `ETH4(eth100)` all attached to `br-lan` with `brport/isolated = 1`; ASIC `lgport 10/20/30/40` on native VLAN 100 with pairwise hardware egress, isolated from `ETH5(lgport 50 / WAN)` |
| **ETH2 Outage Fix** | With `bridge_slave isolated on`, plugging a second port no longer reflects MACs into ASIC `CPU0(800)` FDB — zero packet loss across the LAN |
| **GNSS + OCXO Timing** | 13–14 visible satellites (7 used in fix), Fix 5 (Time-Only), live `:8068` polling (0 s lag), `ptp2sys` offset ~0.2 µs |
| **Flash Wear Reduction** | Copy-truncate log capping (preserving open daemon FDs) + hourly dirty-only mirroring capped at 256 KB/file reduced daily DOM writes by >99% |
| **Long-Term Stability** | 16+ days continuous zero-fault uptime; ~97.9 W chassis power, `26.8°C` CPU temp, `45%` RAM utilization |

## 2026-11-28: Read-Only LAN SSH Audit

- Confirmed OpenWrt 24.10.8 container shares stock `4.19.82-rt30` kernel (`CONFIG_NETFILTER` disabled, IPv4 forwarding enabled).
- `wan100@eth16` confirmed `UP,LOWER_UP`, MTU 1500, IPv4 `/32`, `rp_filter=1`, default route via `tun0`.
- Both `natd` `AF_PACKET` sockets (IPv4 + ARP) bound to the live `wan100` `ifindex`.

## 2026-11-17: Container Pruning Verification

- Trimmed running Docker workload from 162 vendor containers down to the core runtime; all 35 baseline router checks passed.

## 2026-11-04: WAN Migration from VLAN 16 to Native VLAN 100

- Throughput comparison: custom VLAN 16 (`eth16.16`) hit an egress ceiling of **26.9 Mbps**; moving to native VLAN 100 + macvlan `wan100@eth16` restored full gigabit line rate (**920 Mbps out / 898 Mbps in**).
- Two consecutive cold-boot tests confirmed automatic recovery of `wan100`, `tun0`, default route, and LAN/WAN connectivity.

## Useful Read-Only Inspection Commands

On the V9200 host:

```sh
sh /var/lib/docker/volumes/openwrt-data/_data/bin/verify_boot.sh
cat /var/lib/docker/volumes/openwrt-data/_data/run/cpu-offload.json
```

Inside the OpenWrt container:

```sh
ip -d link show dev wan100
ip -4 addr show dev wan100
ip -4 route show default
cat /proc/sys/net/ipv4/conf/wan100/rp_filter
for i in eth19 eth18 eth7 eth100; do
    echo "$i isolated=$(cat /sys/class/net/$i/brport/isolated 2>/dev/null)"
done
```
