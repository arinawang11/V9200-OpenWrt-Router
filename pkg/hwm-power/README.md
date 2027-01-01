# hwm-power — V9200 Board Power Collector (OpenWrt)

**English** | [简体中文](README.zh-CN.md)

Reads AC input voltage and chassis wattage from the ZTE V9200 host BspHttpd API (`:8068`), sampling continuously and writing JSON state for LuCI and the Web UI.

## Data Source

```text
GET http://<host>:8068/board/get_vpd_vol_n_pow?slot=5
-> 12 bytes = 3 x little-endian float32: [input voltage V, input power W, reserved]
```

- `slot=5` is the AC power module (VPM) channel; typical live reading is ~226 V AC / ~98 W.
- Unauthenticated, reachable only on-board / over the host-container `veth`.

## Container Networking

In this project, OpenWrt runs inside a `--network none` isolated container linked to the host via a point-to-point `veth`:

| Deployment Mode | UCI `host` | Notes |
|---|---|---|
| Isolated container + veth (default) | `192.168.99.1` | Host BspHttpd listens on `0.0.0.0:8068` |
| `--network host` | `127.0.0.1` | Shared host network namespace |

Container toolchain: BusyBox ships `wget`, `hexdump`, and `awk` (no `od`), so the collector prefers `hexdump` and uses `od` only as fallback.

## Installation (No Compilation Required)

Run inside the container:

```sh
cp files/hwm-power /usr/sbin/hwm-power
chmod +x /usr/sbin/hwm-power
cp files/hwm-power.config /etc/config/hwm-power
uci set hwm-power.main.host=192.168.99.1
uci commit hwm-power
```

Full automated installation (including LuCI views and theme patch) is handled by `scripts/container/startup.sh`.

> Note: the isolated container does not run `procd`, so `hwm-power.init` applies only to standard OpenWrt installs; in Docker, `startup.sh` launches `hwm-power daemon` directly.

## Usage

```sh
hwm-power selftest   # Self-test: config / toolchain / HTTP fetch / decode
hwm-power read       # One-shot reading -> "226.00 98.50"
hwm-power json       # One-shot JSON    -> {"voltage":226.00,"power":98.50,"ts":...}
hwm-power status     # Latest daemon sample -> /var/run/hwm-power.json
```

## Configuration

`/etc/config/hwm-power` (UCI section name `main`):

```text
config hwm-power 'main'
	option enabled '1'
	option host '192.168.99.1'
	option port '8068'
	option slot '5'
	option interval '5'
```

Environment overrides: `HWM_POWER_HOST`, `HWM_POWER_PORT`, `HWM_POWER_SLOT`, `HWM_POWER_INTERVAL`.

## LuCI Status Page

```sh
cp luci/htdocs/luci-static/resources/view/hwm-power/status.js \
   /www/luci-static/resources/view/hwm-power/
cp luci/root/usr/share/luci/menu.d/luci-app-hwm-power.json \
   /usr/share/luci/menu.d/
cp luci/root/usr/share/rpcd/acl.d/luci-app-hwm-power.json \
   /usr/share/rpcd/acl.d/
```

After restarting `rpcd`, the view appears under LuCI **Status → V9200 Power**.

**ACL realpath requirement**: on OpenWrt `/var` is a symlink to `/tmp`, and `rpcd` matches ACLs by realpath — both `/var/run/hwm-power.json` and `/tmp/run/hwm-power.json` must remain listed.

## Building an `.ipk` (Optional, Standard OpenWrt SDK)

```sh
make package/hwm-power/compile V=s
```

## Troubleshooting

| Symptom | Check |
|---|---|
| `selftest` fetch fails | Verify `ping 192.168.99.1` over veth; test `wget -qO- http://192.168.99.1:8068/board/get_vpd_vol_n_pow?slot=5 \| hexdump -v -e '1/1 "%u\n"'` |
| Payload is not 12 bytes | Check `slot=5` and confirm `HWM.EXE` is running on host |
| Garbled values | Confirm little-endian float32 bytes (first 4 bytes around `00 00 62 43`) |
| LuCI HTTP 500 | Confirm `ubusd` uses default socket path (no `-s`) and theme header has the `boardinfo ?? {}` patch |
| LuCI shows empty data | Confirm ACL includes `/tmp/run/hwm-power.json` and `rpcd` was restarted |
