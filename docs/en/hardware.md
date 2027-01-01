# Hardware & Front-Panel Port Architecture (ZXRAN V9200 / VSWD1)

**English** | [简体中文](../hardware.md)

This project targets the **VSWD1** control/switch blade installed in Slot 1 of a **ZTE ZXRAN V9200** 2U 5G BBU chassis. All specifications and port mappings below are compiled from public product specs and direct live-hardware inspection (`lspci`, `dmesg`, `/proc/cmdline`, `/var/lib/logs/BSP/*`).

## 1. VSWD1 Core Hardware Specifications

| Component | Observed Hardware | Notes |
|---|---|---|
| CPU | Intel Atom P5962B (Snow Ridge) | **24 physical cores / 24 threads** (Tremont, no SMT/HT). Stock kernel boots with `isolcpus=16-23`: vendor BBU threads occupy `CPU 0–15`, while `CPU 18–23` sit 100% idle and serve as our offload pool via `cpu-offload.py` |
| Memory | 16 GB DDR4 (~15.2 GB usable) | ~45% utilized while running OpenWrt, all daemons, Web UI, and threat-intel blocking |
| Storage | 32 GB M.2 SATA SSD (`TS32GMTS400I`) + 2 GB USB DOM Flash | `/data` resides on SSD (~29.2 GB); `/mnt/flash` resides on the USB DOM — write amplification must be minimized |
| SPI Flash | 32 MiB (`/dev/mtd0ro`) | Recommended to take a read-only `dd` off-box cold backup with SHA-256 verification before deep experimentation; **never write SPI Flash on a live production gateway** |
| Switch Fabric | **Dual-Switch Architecture**: `dev=0` integrated 100G switch engine (`0000:ec:00.0`, `8086:1896`, `E822-X` switch mode) + `dev=1` Marvell `98DX8332` (`0000:01:00.0`, `11ab:c81f`) | Driven by vendor `ice_sw 0.15.0_rc5_33` + `HWM.EXE` via `ushell`; `dev=0` directly drives all 6 front-panel ports, while `dev=1` is a pure chassis backplane switch |
| Crypto Accelerator | Intel QAT `c4xxx` (`0000:f4:00.0`) | 32 acceleration engines (`up` at 800 MHz), 128 VFs; 100% idle (`fw_counters` all zero) under normal gateway operation — available for future IPsec/TLS offload |
| Timing Hardware | Onboard u-blox M8 GNSS + OCXO + Si5381/AD9516 + `/dev/ptp0` | Attach an active SMA GNSS antenna to operate as an offline Stratum-1 NTP & IEEE 1588v2 PTP Grandmaster |
| Hardware Watchdog | EPLD MMIO `0xFE0BF000` | Vendor keepalive daemon must remain active or the board hard-resets (`faultd.py` monitors `lpm_keepalive`) |
| Chassis Power | ~95–100 W measured (VSWD1 + AC power module) | 220V AC via Slot 5 VPM; chassis fan tray is autonomously controlled |

## 2. Dual-Switch Topology & Front-Panel Port Mapping (Live Verified)

Direct inspection of `/var/lib/logs/BSP/BspMoni.log` confirms a clean split between the two switch chips on VSWD1:

- **`dev=0` (Atom P5962B Integrated Switch Engine, `0000:ec:00.0`)**: manages **3 PHY groups totaling 20 external SerDes lanes** plus 3 internal host/crypto ports:
  - **`PHY0` (Lanes 0–7)**: `ETH4` 100G QSFP28 (Lanes 0–3) and `ETH3` 100G QSFP28 (Lanes 4–7)
  - **`PHY1` (Lanes 8–15)**: 8×10G (`80G` aggregate, `IC0_P0..P7`) inter-chip link to `dev=1` (Marvell switch)
  - **`PHY2` (Lanes 16–19)**: `ETH5` 1G (Lane 16), `DBG/LMT` 1G (Lane 17), `ETH2` 25G/10G (Lane 18), `ETH1` 25G/10G (Lane 19)
  - **Internal Pipes**: Port `20` = `CPU0` (100G host interface), Ports `21`/`22` = `QAT1`/`QAT2` inline crypto pipes
- **`dev=1` (Marvell `98DX8332`, `0000:01:00.0`)**: pure chassis backplane switch terminating `IC1_P0..P7` (8×10G uplink from `dev=0`), `MS_P0..P3`, 5 business slots (`SLOT3/4/6/7/8` × 4 SerDes lanes), and `SLOT13_P0`.

Front-panel faceplate layout (left to right): `ETH1(SFP28) · ETH2(SFP28) · ETH3(QSFP28) · ETH4(QSFP28) · ETH5(RJ45) · DBG/LMT(RJ45) · CLK(RJ45) · GNSS(SMA) · USB-C`

| Faceplate Silkscreen | Physical Form | Speed | Switch Logical Port (`lgport`) | `dev=0` PHY / Lane | Linux Interface | Role in This Setup |
|---|---|---|---|---|---|---|
| **ETH1** | SFP28 | 25G / 10G | `10` (`ABIS1_0`) | `(0,0,19)` · PHY2 Lane 19 | `eth19` | **Standard LAN** (`br-lan`, `isolated=on`) |
| **ETH2** | SFP28 | 25G / 10G | `20` (`ABIS2_0`) | `(0,0,18)` · PHY2 Lane 18 | `eth18` | **Standard LAN** (`br-lan`, `isolated=on`) |
| **ETH3** | QSFP28 | 100G | `30` (`ABIS3_3`) | `(0,0,4..7)` · PHY0 Lane 4–7 | `eth7` | **Standard LAN** (`br-lan`, `isolated=on`) |
| **ETH4** | QSFP28 | 100G | `40` (`ABIS4_0`) | `(0,0,0..3)` · PHY0 Lane 0–3 | `eth100` | **Standard LAN** (`br-lan`, `isolated=on`) |
| **ETH5** | RJ45 | 1G | `50` (`ABIS5_0`) | `(0,0,16)` · PHY2 Lane 16 | `eth16` → `wan100` | **WAN Uplink** (macvlan, isolated from LAN) |
| **DBG/LMT** | RJ45 | 1G | `0` (`DEBUG`) | `(0,0,17)` · PHY2 Lane 17 | `eth1` → `eth0`/`mv-ow` | **Out-of-Band Mgmt** (stock `192.254.1.16`) |
| **GNSS** | SMA | — | — | — | `:8068` + `gnsssvinfo.txt` + `ptp0` | Active antenna timing source |
| **USB-C** | USB 3.0 | — | — | — | Host-only | External USB storage on host |

> **Revision Note**: Linux `eth*` interface numbering and default MAC last-octets (`port + 0x11`) depend on firmware revision. Before deploying onto a different VSWD1 unit, verify mappings via `dmesg`, `/var/lib/logs/BSP/BspMoni.log`, and `ushell`.

## 3. Why Not Wipe the Stock OS or Switch to Standard NIC Mode?

Users frequently ask whether a vanilla Linux/OpenWrt kernel can replace the vendor OS, or whether `8086:1896` can be switched to standard `E822-C` NIC mode. Given the dual-switch hardware topology and driver realities:

1. **Mainline Linux `ice` does not support `8086:1896` switch mode**: replacing the stock CGEL host + `ice_sw` + `HWM.EXE` leaves every front-panel business port and the backplane switch non-functional.
2. **Hard physical PHY limitation of standard NIC mode**: standard NIC mode binds only a single 8-lane 100G PHY (`PHY0`). Even on a spare board, switching to standard NIC mode could only reach `ETH3`/`ETH4`, while **`ETH1`, `ETH2`, `ETH5`, and `LMT` (`PHY2`)** plus the 80G inter-chip link to the Marvell backplane switch (`PHY1`) become physically unreachable.
3. **Takeaway**: keeping the untouched stock host for switching, timing, and power management while overlaying OpenWrt in Docker is currently the **only practical way** to preserve all 6 front-panel ports, wire-speed L2 hardware switching, GNSS/OCXO timing, and chassis thermal control.

## 4. 25G / 100G Throughput Expectations

- **Inter-LAN L2 hardware switching (`ETH1–ETH4`)**: with the ASIC hardware egress matrix enabled, east-west traffic switches directly inside `dev=0` at near line rate without touching the CPU.
- **L3 routing / userspace NAT (`CPU0` → `tun0` → `natd`)**:
  - In original telecom service, the 100G QSFP28 ports serve fronthaul/backhaul using DPDK / hardware offload bypassing the Linux stack. Under our netfilter-free container path, L3 NAT passes through `AF_PACKET` + `tun0`.
  - Pinning C `natd` to its dedicated isolated core (`CPU 21` via `cpu-offload.py`) sustains gigabit to multi-gigabit NAT cleanly with zero vendor-thread contention, but a single `tun0` queue + userspace copy **cannot saturate 25G/100G line-rate L3 NAT**.
  - The sweet spot is using **`ETH1–ETH4` as a wire-speed hardware-switched LAN** and routing internet traffic through L3 NAT on `ETH5`.

## 5. Hardware Caveats & Chassis Expansion Slots

1. **Never poke Marvell BARs (`0000:01:00.0`, `11ab:c81f`) with `devmem`**: `HWM.EXE` holds exclusive ownership; raw BAR accesses hang the bus and trigger a hard reset. Always interact through `ushell_client.py` via `HWM.EXE`.
2. **EPLD hardware watchdog (`0xFE0BF000`)**: keep the stock keepalive daemon running to prevent automatic hard resets (`faultd.py` watches `lpm_keepalive`).
3. **LMT hardware destination-IP filter**: the switch ASIC enforces an exact `/32` destination match on `192.254.1.16` for LMT ingress, silently dropping external unicast to `mv-ow` (`192.254.1.17`). Use the LAN gateway IP for daily SSH/Web access and keep stock `192.254.1.16` as an untouched out-of-band rescue path.
4. **No onboard RTC battery**: VSWD1 ships without a CMOS/RTC battery by design, so cold boots fall back to year 2021; `bootclock.sh` (HTTP `Date` coarse sync) and `ptp2sys.py` + `gnss-sync.py` (GNSS+OCXO locking) restore accurate time automatically.
5. **Remaining chassis business slots**: besides VSWD1 in Slot 1, V9200 business slots accept VBP baseband boards or VGC general-purpose compute blades, including:
   - Single-slot **VGC** (older generation): 4× Intel Atom C3808 nodes (8 GB RAM + 32 GB storage per node + onboard switch);
   - Dual-slot **VGCd1** (NodeEngine compute blade): single-socket **LGA 4189** (3rd Gen Xeon Scalable Ice Lake-SP), 8-channel blue DDR4 DIMM slots, onboard AST2500 BMC (standalone management via front-panel `DBG` RJ45), dual 25G SFP28 (`ETH1`/`ETH2`), dual M.2 2242 slots, an internal horizontal PCIe x16 expansion slot, and an onboard `ZTE ZXDB650` 48V→12V 650W DC-DC module. Before installing high-power compute blades, verify total VPM AC power headroom and inspect the original air-duct shroud and all four LGA 4189 T30 heatsink fasteners.
