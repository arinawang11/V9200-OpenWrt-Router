# 历史部署：VLAN 16

> 这份指南只适用于早期 `eth16.16` 实验，不是 [VLAN 100 真机部署](field-notes.md)的安装或回滚指南。不要在已经使用 `wan100` 的设备上运行下列部署脚本或按本文删除接口。

## 前置检查

以下命令都在 **V9200 原厂宿主**执行。示例沿用默认容器名 `openwrt` 和接口映射；先按实机确认，保留可独立访问的 LMT 管理通道，再改动业务口。

- 已有运行中的 OpenWrt 容器（`--network none`），持久卷挂载到 `/data`；容器已配置 `br-lan`、LAN 地址和 IPv4 转发。需要 DHCP/DNS 时，单独配置并启动 `dnsmasq`。本仓库脚本不负责创建容器、配置 LAN 网桥或安装 DHCP/DNS。
- 宿主需要 Docker、支持 VLAN 的 `iproute2`、`nsenter`、`arping` 和可用的 `/dev/net/tun`。
- 仓库不含 `natd` 或 `nat.py`。请预先准备与脚本参数兼容且有使用授权的实现：默认读取卷里的 `bin/natd`，需可执行；选用 `NAT_IMPL=py` 则需卷里的 `bin/nat.py` 和宿主 `/usr/bin/python2`。

```sh
docker inspect -f '{{.State.Running}}' openwrt   # 期望 true
ip link show eth16                             # 期望 WAN 父口在宿主
zcat /proc/config.gz | grep -E 'NETFILTER|VLAN_8021Q'
# 适用内核：未启用 CONFIG_NETFILTER，支持 CONFIG_VLAN_8021Q
```

## 步骤 1：备份并部署脚本

```sh
DATA=/var/lib/docker/volumes/openwrt-data/_data
cp -a "$DATA/etc" "/root/openwrt-etc.bak.$(date +%Y%m%d-%H%M%S)"
mkdir -p "$DATA/bin"
cp scripts/*.sh "$DATA/bin/"
if [ ! -f "$DATA/etc/v9200.env" ]; then
    cp configs/v9200.env.example "$DATA/etc/v9200.env"
fi
vi "$DATA/etc/v9200.env"
```

## 步骤 2：建立网络通道并启动 NAT

用同一个 WAN 地址替换旧路由器时，先断开旧设备的 WAN。`setup-host.sh` 在宿主创建 WAN VLAN 子接口（如果尚不存在），把它移入 OpenWrt 网络命名空间并启用。WAN 父口留在宿主，不要一起移入。

```sh
set -a; . "$DATA/etc/v9200.env"; set +a
sh "$DATA/bin/setup-host.sh" && sh "$DATA/bin/nat-up.sh"
```

首次启动应看到 `eth16.16 已就绪` 和 `NAT 已启动`。如果只是复跑且 NAT 已在运行，`nat-up.sh` 可以无输出。

<a id="send-garp"></a>

## 步骤 3：发 GARP

切换后立即通告本机 WAN IP 对应的新 MAC，避免上游继续向旧设备发包。用宿主的 `arping`，但只进入容器的 **网络**命名空间。GARP 通告的目标是本机 `WAN_IP`，不是网关 `WAN_GW`。

```sh
CONTAINER=${CONTAINER:-openwrt}
WAN_IF=${WAN_IF:-eth16.16}
CPID=$(docker inspect -f '{{.State.Pid}}' "$CONTAINER")
nsenter --net="/proc/$CPID/ns/net" -- \
    arping -U -c 3 -I "$WAN_IF" -s "$WAN_IP" "$WAN_IP"
```

## 步骤 4：验证

```sh
# WAN 地址应为 <WAN_IP>/32，默认路由应指向 tun0
docker exec "$CONTAINER" ip addr show "$WAN_IF"
docker exec "$CONTAINER" ip route

# WAN 接口的 rp_filter 应为 1
nsenter --net="/proc/$CPID/ns/net" -- \
    cat "/proc/sys/net/ipv4/conf/$WAN_IF/rp_filter"

# nat-up.sh 从宿主启动进程，PID 也在宿主侧检查
kill -0 "$(cat "$DATA/logs/nat.pid")" && echo 'NAT 进程存活'
```

最后从 **LAN 客户端**测试 DNS 解析，并访问一个可达的 HTTPS 站点。只在容器里执行 `nslookup` 不能验证整条 LAN → WAN 路径。

## 步骤 5：配置软件守护

用 `crontab -e` 添加以下条目一次；如果用了其他卷路径，两处路径都要修改：

```cron
* * * * * set -a; . /var/lib/docker/volumes/openwrt-data/_data/etc/v9200.env; set +a; sh /var/lib/docker/volumes/openwrt-data/_data/bin/watchdog.sh --once
```

或者在已加载环境变量的宿主 shell 里运行常驻进程（二选一）：

```sh
nohup sh "$DATA/bin/watchdog.sh" >/dev/null 2>&1 &
```

## 回滚

先确认旧路由器保留了正确的 WAN 配置。**先停软件守护**（撤下上面的 cron 条目，或停止常驻 `watchdog.sh`），否则它会重新创建 VLAN 并拉起 NAT。核对 PID 文件对应的是当前 NAT 进程，再在宿主停止它：

```sh
kill "$(cat "$DATA/logs/nat.pid")"
```

如果 WAN VLAN 已移入容器，刷新容器 PID 后从该网络命名空间删除子接口；如果在迁移前就失败、子接口还留在宿主，则在宿主执行 `ip link del dev "$WAN_IF"`。不要删除父口。

```sh
CPID=$(docker inspect -f '{{.State.Pid}}' "$CONTAINER")
nsenter --net="/proc/$CPID/ns/net" -- ip link del dev "$WAN_IF"
```

断开 V9200 的业务连接，让旧设备重新接管。以上操作回滚 WAN 切换，不会还原手工修改过的 LAN 和 DHCP 配置；需要时从备份恢复。

## 常见坑

| 现象 | 原因 | 修法 |
|---|---|---|
| `容器内无 eth16.16` | 子接口尚未创建或移入 | 在宿主重跑步骤 2，检查容器状态和 WAN 父口 |
| `ip link add type vlan` 报错 | 命令跑在容器内，或宿主缺 VLAN 支持 | 在宿主运行 `setup-host.sh`；检查 `iproute2` 和内核配置 |
| LAN 通几分钟后全断 | 用了 `/24` | 改 `/32` + `rp_filter=1` |
| 切换后收不到上游回包 | 上游可能缓存了旧 MAC | [在容器网络命名空间发 GARP](#send-garp) |
| `nslookup` 无响应但 `ip a` 有地址 | natd 缺 `--static-ip` | 检查启动参数 |
| 上游能 ping 通，出向 `TX_BCST=0` | 从 `eth16` 而非 `eth16.16` 发 | 改 `--wan` |
| 切换后 SSH 失联 | 宿主缺回程路由 | 通道四的 `ip route add` |
