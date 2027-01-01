# hwm-power — V9200 板级功率采集 (OpenWrt)

[English](README.md) | **简体中文**

从 ZTE V9200 宿主机 8068 端口 BspHttpd 读取电源板电压/功率，常驻采样并写入状态文件。

## 数据源

```text
GET http://<host>:8068/board/get_vpd_vol_n_pow?slot=5
→ 12 字节 = 3 × float32 小端: [输入电压 V, 输入功率 W, 保留]
```

- `slot=5` 是电源板唯一有效通道，实测输入 ~226V（交流市电）/ ~98W
- 无需认证，仅本机/板内可达

## 容器网络要求

本项目的运行环境是 `--network none` 的隔离容器，宿主与容器之间用 veth 点对点通道：

| 部署形态 | UCI `host` | 说明 |
|---|---|---|
| 隔离容器 + veth（当前） | `192.168.99.1` | 容器唯一网络出口，BspHttpd 在宿主 `0.0.0.0:8068` |
| `--network host` | `127.0.0.1` | 共享宿主网络命名空间 |

容器内工具链：busybox 提供 `wget` / `hexdump` / `awk`，**没有 `od`**——脚本优先用 `hexdump`，`od` 仅作后备。

## 安装（免编译）

容器内执行：

```sh
cp files/hwm-power /usr/sbin/hwm-power
chmod +x /usr/sbin/hwm-power
cp files/hwm-power.config /etc/config/hwm-power
uci set hwm-power.main.host=192.168.99.1
uci commit hwm-power
```

完整部署（含 LuCI 与主题补丁）由 `scripts/container/startup.sh` 一键完成。

> 注意：隔离容器不运行 procd，`hwm-power.init` 仅在标准 OpenWrt 系统上有效；
> 容器内用 `startup.sh` 后台拉起 `hwm-power daemon`。

## 使用

```sh
hwm-power selftest   # 自检：配置/工具链/取数/解析
hwm-power read       # 单次读数 → "226.00 98.50"
hwm-power json       # 单次读数 → {"voltage":226.00,"power":98.50,"ts":...}
hwm-power status     # daemon 最近一次采样 → /var/run/hwm-power.json
```

## 配置

`/etc/config/hwm-power`（UCI section 名为 `main`，按名字访问）：

```text
config hwm-power 'main'
	option enabled '1'
	option host '192.168.99.1'
	option port '8068'
	option slot '5'
	option interval '5'
```

环境变量可覆盖：`HWM_POWER_HOST` / `HWM_POWER_PORT` / `HWM_POWER_SLOT` / `HWM_POWER_INTERVAL`。

## LuCI 状态页

```sh
cp luci/htdocs/luci-static/resources/view/hwm-power/status.js \
   /www/luci-static/resources/view/hwm-power/
cp luci/root/usr/share/luci/menu.d/luci-app-hwm-power.json \
   /usr/share/luci/menu.d/
cp luci/root/usr/share/rpcd/acl.d/luci-app-hwm-power.json \
   /usr/share/rpcd/acl.d/
```

重启 rpcd 后，LuCI「状态 → V9200 功率」显示最近采样值。

**ACL 路径必须写 realpath**：OpenWrt 的 `/var` 是指向 `/tmp` 的符号链接，rpcd 按 realpath 匹配，
所以 ACL 中 `/var/run/hwm-power.json` 与 `/tmp/run/hwm-power.json` 两条都要写。

## 编译 ipk（可选，标准 OpenWrt 系统）

```sh
make package/hwm-power/compile V=s
```

## 故障排查

| 现象 | 排查 |
|---|---|
| `selftest` 取数失败 | 容器 veth 是否通（`ping 192.168.99.1`）；`wget -qO- http://192.168.99.1:8068/board/get_vpd_vol_n_pow?slot=5 \| hexdump -v -e '1/1 "%u\n"'` |
| 返回非 12 字节 | slot 不是 5；或 HWM 未运行 |
| 解析值异常 | 确认返回小端 float32（首 4 字节应为 `00 00 62 43` 一类） |
| LuCI 页面 500 | ubusd 是否用默认 socket（不带 `-s`）；主题 header 是否已打 `boardinfo ?? {}` 补丁 |
| LuCI 页面无数据 | ACL 是否包含 realpath `/tmp/run/hwm-power.json`；rpcd 重启过没有 |
