# Troubleshooting & Field Failure Modes

**English** | [简体中文](../troubleshooting.md)

Every failure mode below was encountered and root-caused on live V9200 hardware, organized by **Symptom → Root Cause → Verification / Fix**.

## 1. Plugging a Cable into `ETH2` (or `ETH3`/`ETH4`) Instantly Drops the Entire Network

- **Root Cause**: `ETH1–ETH4` share a single `CPU0(800)` uplink port on the switch ASIC. Without `isolated=on` on `br-lan` bridge slaves, the Linux bridge reflects broadcasts/unknown-unicasts learned on `ETH1` back into `CPU0(800)` via `ETH2`. The ASIC FDB re-learns all LAN MACs onto `CPU0` and split-horizon drops all traffic.
- **Verify & Fix**:
  ```sh
  for i in eth19 eth18 eth7 eth100; do
      echo "$i isolated=$(cat /sys/class/net/$i/brport/isolated 2>/dev/null)"
  done
  ```
  All four must print `1`. `panel-port.sh` and `startup.sh` enforce this using `/data/pkg/iproute2/ip-full link set dev <if> type bridge_slave isolated on`, while inter-port L2 traffic switches directly in ASIC hardware.

## 2. LAN Works Briefly, Then All Long-Lived Connections Time Out / Reset (TCP RST)

- **Root Cause**: `wan100` was assigned `/24` instead of `/32`. A `/24` adds a connected route so `rp_filter` accepts WAN return packets into the kernel stack, which emits TCP RSTs because it has no local socket for NATted flows.
- **Fix**: configure `wan100` as `<WAN_IP>/32`, and write `rp_filter=1`, `arp_ignore=1`, `proxy_arp=0` from the host via `nsenter`.

## 3. `natd` Is Running, Yet WAN Traffic Is Completely Blackholed

- **Cause A (`ifindex` drift)**: `wan100` was recreated externally with a new `ifindex`, while `natd` kept its `AF_PACKET` sockets bound to the old `ifindex`. `nat-up.sh` v2 compares `/proc/<pid>/net/packet` against `/proc/<CPID>/root/sys/class/net/wan100/ifindex` and restarts `natd` automatically.
- **Cause B (duplicate parent/child MAC)**: setting `wan100` to the same MAC as parent `eth16` causes the kernel to silently reject it and assign a random MAC, breaking upstream ARP. Keep `eth16=02:00:00:00:21:10` and `wan100=02:00:00:00:21:11`.
- **Cause C (stale `natd` in old netns)**: after `docker restart openwrt`, an unkilled `natd` stays pinned in the defunct netns. `nat-up.sh` cleans up non-current-netns `natd` processes before creating VIFs.

## 4. Browser Suddenly Falls Back to LuCI (Custom Web UI Missing)

- **Root Cause**: `/www2` lives in container tmpfs and vanishes on container recreation. If `startup.sh` fails to copy `/data/pkg/webui/www` into `/www2`, `uhttpd` falls back to `/www` (LuCI).
- **Check**:
  ```sh
  docker exec openwrt ls -la /www2/login.html
  docker exec openwrt ps w | grep '[u]httpd'   # expect -h /www2
  ```

## 5. `nat.log` or Container Timestamps Lag by 8 Hours (Stuck in UTC)

- **Root Cause**: statically linked `natd` caches timezone on its first `localtime_r()` call, whereas the stock platform creates `/zone/usr/share/zoneinfo/defaultzone` ~6 minutes after boot.
- **Fix**: pre-seed `$DATA/etc/defaultzone.cst` so `autostart.sh` populates it early, and pass `TZ=CST-8` when launching `natd`.

## 6. Board Sensor Values Freeze / `hwm-power` Errors

- Verify `veth-ow` ↔ `veth-ow-c` (`192.168.99.1` ↔ `192.168.99.2`) reachability, confirm `hwm-power daemon` is running inside OpenWrt, and verify `/etc/config/hwm-power` sets `host='192.168.99.1'`.

## 7. Logs Stop Updating or Disk Space Doesn't Reclaim After Truncation

- **Root Cause**: rotating logs with `mv`/`rm` leaves long-running daemons appending to unlinked inodes.
- **Fix**: `watchdog.sh` uses **copy-truncate** (`tail -c 524288 log > log.cut && cat log.cut > log && rm log.cut`) to preserve open FDs.

## 8. Core Switch Log Ring Flooded / VLAN Deletions Silently Fail

- **Log flooding**: avoid short-lived Telnet sessions on every poll; both `switch_poll.py` and `faultd.py` reuse a single persistent Telnet session.
- **Prompt desync**: on Dell OS6, disable paging (`terminal length 0`), drain stale output before each command, and match prompts at the buffer tail (see `scripts/monitoring/switch_cfgd.py`).

## 9. `ip link add` or Writing `/proc/sys` Fails Inside Container

- Expected behavior: the container ships BusyBox `ip` and mounts `/proc/sys` and `/sys` read-only. Create `macvlan` interfaces and tune sysctls from the **V9200 host** via `nsenter --net=/proc/<CPID>/ns/net`.

## 10. Multi-CPU Affinity Mask on Isolated Cores (`CPU 16–23`) Has No Effect

- **Root Cause**: CGEL's scheduler filters multi-CPU affinity masks (such as `20-21`) on `isolcpus=16-23` down to an empty `(actual)` set in `/proc/<pid>/status`.
- **Fix**: use **single-core pins** (as implemented in `cpu-offload.py`: `natd→21`, timing→`22`, control/UI→`23`) and verify `Cpus_allowed_list` shows `21(actual)` and `PSR=21`.

## 11. `ice_sw` NIC IRQ Affinity Keeps Snapping Back to `CPU 1–5`

- **Root Cause**: a stock host daemon periodically enforces `ice_sw` IRQ affinity on `CPU 1–5` (`eth19=1, eth16=2, eth18=3, eth7=4, eth100=5`). Repeatedly overwriting `/proc/irq/*/smp_affinity_list` fights the host daemon and introduces jitter.
- **Fix**: leave `ice_sw` IRQ affinity untouched (`cpu-offload.py` records it read-only) and offload userspace gateway processes onto isolated `CPU 21–23`.

## 12. Stock `ptp4l` Fails Hardware TX Timestamping on `ice_sw` or Refuses `br-lan`

- **Root Cause**: `ice_sw 0.15.0_rc5_33` returns a frozen `TX_HARDWARE` timestamp to Linux userspace; additionally, upstream `linuxptp` aborts on Linux bridge devices (`br-lan`) due to `ethtool -T` probing and sends UTC instead of TAI in software-timestamping mode.
- **Fix**: build `ptp4l`/`pmc` with `patches/linuxptp-4.4-v9200-bridge-tai.patch` and run via `scripts/time/ptpgm.py` in read-only `free_running=1` + `serverOnly=1` + `clock_servo=nullf` mode (never touching `/dev/ptp0`).

## 13. Wiping Stock CGEL or Trying Standard NIC Mode Loses Front-Panel Ports & SyncE

- **Root Cause**: mainline Linux `ice` does not support `8086:1896` switch mode; physically, `ETH1`/`ETH2`/`ETH5`/`LMT` live on `dev=0` `PHY2` and the Marvell backplane link lives on `PHY1`, whereas standard NIC mode only attaches to `PHY0`. SyncE PLLs (`Si5381`) are likewise owned exclusively by `HWM.EXE`. See [hardware.md](hardware.md) and [subsystems.md](subsystems.md).
