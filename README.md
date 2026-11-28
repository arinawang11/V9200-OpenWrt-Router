# V9200-OpenWrt-Router

**English** | [简体中文](README.zh-CN.md)

I use a ZTE V9200 as a router. I kept the original OS and kernel and ran OpenWrt in Docker, without flashing the board or changing the partitions. This repo is where I kept my notes and test scripts. It isn't a complete installer.

## What this box is running

On November 28, 2026 at 17:43 UTC, I logged into OpenWrt 24.10.8 over SSH from the LAN. `wan100@eth16` had a link and a `/32` IPv4 address. The default route went through `tun0`, and there was no `eth16.16` in the container.

The WAN cable goes into ETH5 on the VSWD1 board. That's `eth16` on this unit. The switch uses the vendor's VLAN 100, but `wan100` itself is a macvlan on `eth16`, not a Linux VLAN subinterface. The [field notes](docs/field-notes.md) have the full snapshot and the earlier cold-boot and internet connectivity tests. This SSH check was limited to the container; I didn't run a new internet connectivity test.

**The scripts here are from the earlier VLAN 16 experiment. Don't use them to overwrite a working `wan100` setup.**

## Why NAT runs in userspace

The container shares the host kernel, which was built without `CONFIG_NETFILTER`. Installing firewall or NAT packages in OpenWrt doesn't change what the host kernel supports.

I ended up using `natd`. The kernel forwards packets from `br-lan` to `tun0`; `natd` reads them there, rewrites the source address and port, and sends them out on the WAN. On the way back it captures packets on the WAN, looks up the connection, and hands them back to the kernel through `tun0` for delivery to the LAN.

I started with a `/24` on the WAN. It worked briefly, then long-lived connections dropped and DNS got flaky. The `/24` added a connected route, which meant the kernel could accept some of the same incoming packets as `natd` and send a TCP reset when it found no matching socket. With a `/32` and the default route through `tun0`, strict reverse-path filtering on the WAN drops the kernel's copy. `natd` still gets its copy through `AF_PACKET`.

Two other things took some checking: putting a static address on the interface doesn't configure `natd`, and an upstream gateway can keep sending replies to the old MAC after a switch-over. The [natd notes](docs/natd-internals.md) cover the startup arguments and ARP handling.

## Hardware I tested

My unit has a VSWD1 switch board in slot 1, with an Intel Atom P5962B, 16 GB of RAM, and a 32 GB SSD. I tested the ETH1 and ETH2 optical ports at 10G and used ETH5 as the gigabit WAN. I haven't pinned down the two QSFP ports individually.

The vendor kernel was `4.19.82-rt30-CGELV7.01.80B2-intel-axxia-standard`, with `ice_sw 0.15.0_rc5_33`. On a different board revision or firmware, check the interface renames in `dmesg` before copying any `eth` names. The [hardware notes](docs/hardware.md) also cover power, LEDs, serial, and the watchdog.

## What's in this repo

- [Field notes](docs/field-notes.md): the VLAN 100 setup, earlier tests, and read-only checks.
- [Architecture](docs/architecture.md): what the host and container each do, and where packets go.
- [natd notes](docs/natd-internals.md): the `/32` setup, static arguments, and ARP.
- [VLAN 16 deployment](docs/deployment.md) and [troubleshooting](docs/troubleshooting.md): for reproducing the earlier `eth16.16` experiment only.

The test scripts assume an existing OpenWrt container, a LAN bridge, and a compatible NAT program. This repo doesn't ship `natd`, `nat.py`, vendor firmware, or the startup and switch configuration used on the live box. If you're trying this on another unit, back up the original partitions and adjust the example settings to match your wiring and network.

The docs and scripts are [MIT licensed](LICENSE).
