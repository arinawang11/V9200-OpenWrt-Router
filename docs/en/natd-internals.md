# Userspace NAT Internals & Production Evolution (`nat-up.sh` / `natd` / `nat.py`)

**English** | [简体中文](../natd-internals.md)

The stock V9200 kernel is compiled without `CONFIG_NETFILTER` (no `iptables`, `nftables`, or `nf_conntrack`), so all NAT translation runs in userspace. This document explains the critical invariants behind the production **`wan100` (macvlan on native VLAN 100)** design.

## 1. Data-Plane Path

```text
Egress: LAN -> br-lan -> Kernel route (default dev tun0)
          -> natd/nat.py reads tun0 via AF_PACKET -> rewrites src IP/port & checksums (pinned CPU 21)
          -> injects onto wan100@eth16 via AF_PACKET -> Upstream Gateway

Ingress: Upstream Gateway -> wan100@eth16
          ├── AF_PACKET copy -> natd/nat.py reverses NAT table -> injects tun0 -> br-lan
          └── Kernel ip_rcv copy -> /32 has no connected route + rp_filter=1 -> silent drop (no RST)
```

## 2. Why We Migrated from VLAN 16 (`eth16.16`) to `wan100` (macvlan)

Live measurements showed:
- A custom **VLAN 16** plane lacked a complete hardware FDB learning domain on the switch ASIC, hard-capping egress throughput at **26.9 Mbps**;
- Switching WAN to vendor native **VLAN 100** (port 50 set to `pvid=100`, `[100:untag]`) immediately restored full gigabit line rate (**920 Mbps out / 898 Mbps in**).
- Why **macvlan (`wan100@eth16`)** instead of raw `eth16` or an 802.1Q subinterface:
  1. Port 50 is `[100:untag]`, so untagged frames already land in VLAN 100 — adding an 802.1Q tag would break framing;
  2. `wan100` gets a dedicated locally-administered MAC (`02:00:00:00:21:11`) that **must differ from its parent `eth16` (`02:00:00:00:21:10`)** — the kernel silently rejects identical parent/child MACs and falls back to a random MAC, breaking upstream ARP across rebuilds.

## 3. Core Invariant: `/32` + `rp_filter=1` + `arp_ignore=1`

- **Never assign `/24` to `wan100`**: a `/24` installs a connected route, causing `rp_filter` to accept inbound WAN replies into the kernel stack. Because no local kernel socket exists for NATted flows, the kernel blasts **TCP RST** to every active connection ("works for a few minutes then drops everything").
- **Always assign `/32`**:
  ```sh
  ip addr replace 203.0.113.10/32 dev wan100
  # Written via host nsenter (container /proc/sys is read-only)
  echo 1 > /proc/sys/net/ipv4/conf/wan100/rp_filter
  echo 1 > /proc/sys/net/ipv4/conf/wan100/arp_ignore
  echo 1 > /proc/sys/net/ipv4/conf/all/arp_ignore
  echo 0 > /proc/sys/net/ipv4/conf/wan100/proxy_arp
  ```
- **Why `arp_ignore=1` instead of `2`**: a `/32` does not belong to a subnet, so `arp_ignore=2` refuses upstream ARP probes; `arp_ignore=1` answers normally whenever the target IP is configured on the receiving interface.

## 4. `ifindex` & MAC Invariant Self-Healing (`nat-up.sh` v2)

At startup, `natd` binds its `AF_PACKET` sockets once via `if_nametoindex()` and caches its source MAC once via `SIOCGIFHWADDR`:
- If `wan100` is recreated externally, its `ifindex` increments while the running `natd` silently turns into a blackhole;
- On every 15-second pass, `scripts/host/nat-up.sh`:
  1. Terminates any stale `natd` lingering in an obsolete container `netns` (which would otherwise pin the physical NIC);
  2. Compares the `ifindex` bound in `/proc/<natd_pid>/net/packet` against `/proc/<CPID>/root/sys/class/net/wan100/ifindex`;
  3. Cleanly restarts `natd` whenever `ifindex`, MAC, or `--forward` DNAT rules change.

## 5. Inbound Port Forwarding (DNAT)

Define one forwarding rule per line in `/data/etc/nat-forward.conf` (see `configs/nat-forward.conf.example`):
```text
tcp:8443:192.168.10.10:443
udp:51820:192.168.10.20:51820
```
`nat-up.sh` strictly validates protocol (`tcp`/`udp`), port range (`1–65535`), and RFC 1918 private destinations before generating `--forward` flags and restarting `natd` on changes.

## 6. Implementations, Core Pinning & Throughput

| Implementation | Location | Observed Throughput | Notes |
|---|---|---|---|
| **Static C `natd`** | Self-compiled binary at `/data/bin/natd` | ~8.3M pkt/s (~100× headroom for 1G) | Recommended for production (pass `TZ=CST-8` so static `localtime_r` does not cache UTC); pinned to isolated **`CPU 21`** via `cpu-offload.py` for zero vendor-thread contention |
| **Python fallback `nat.py`** | `scripts/host/nat.py` (bundled in repo) | ~39k pkt/s (~455 Mbps) | Works out of the box and serves as automatic fallback in `nat-up.sh` if `natd` is absent or fails |
