# V9200 真机验收记录

这里汇总两次已留档的真机验收，不代表设备实时状态。本次更新未能通过 LMT SSH 登录，未重新验证设备，也未改动设备。

## 2026-11-04：WAN 迁到原厂 VLAN 100

- **物理 WAN** 是 VSWD1 的 ETH5（1GbE，对应这台样机的 `eth16`）。交换侧走原厂 VLAN 100；OpenWrt 网络命名空间中的 WAN 接口是 `wan100`，类型为以 `eth16` 为父口的 macvlan，**不是** Linux 创建的 802.1Q VLAN 100 子接口。
- `natd` 绑定 `wan100`，WAN 使用静态 IPv4 `/32`，内核默认路由仍指向 `tun0`。如果重建 `wan100` 导致 ifindex 变化，需要让 `natd` 重新绑定接口，不能只检查旧进程是否存活。子口使用固定、与父口不同的 MAC。
- 容器仍以 `--network none` 运行；当时 Docker 重启策略为 `no`，开机恢复由宿主自启脚本和软件守护负责。第二次冷启动复验确认 `wan100`、`tun0`、默认路由以及 LAN 和 WAN TCP 连通性均恢复。

[`eth16.16` 方案](deployment.md)是更早的 VLAN 16 实验。仓库随附脚本只覆盖该实验，**不能直接覆盖这套 VLAN 100 部署**。本仓库不提供生产自启脚本、板载交换机配置或 `natd` 二进制。

## 2026-11-17：厂商容器裁剪后的验收

- 运行中的 Docker 容器从 162 个减到 2 个（`openwrt` 与 `registry`）。这里统计的是运行中容器，不表示其他容器、镜像或原厂系统已删除。
- 当天记录的软路由检查为 35 项通过、0 项失败，且出网正常。这是这台样机的验收结果，不是其他固件版本可安全裁剪的保证，也不是当前容器数量。

## 下次有管理通道时怎么复核

在 V9200 宿主执行下列只读命令；如果默认容器名不同，先修改变量。这里仅检查容器、接口和路由，不启动服务，也不触碰板载交换机配置。

```sh
(
    set -e
    CONTAINER=openwrt
    docker ps --format '{{.Names}}'
    docker inspect -f '{{.State.Running}} {{.HostConfig.NetworkMode}} {{.HostConfig.RestartPolicy.Name}}' "$CONTAINER"
    CPID=$(docker inspect -f '{{.State.Pid}}' "$CONTAINER")
    [ "$CPID" -gt 0 ]
    nsenter --net="/proc/$CPID/ns/net" -- ip -d link show dev wan100
    nsenter --net="/proc/$CPID/ns/net" -- ip -4 addr show dev wan100
    nsenter --net="/proc/$CPID/ns/net" -- ip -4 route show default
)
```

如果需要验收转发，从 LAN 客户端发起一次真实 HTTPS 请求；仅检查进程或查询 DNS 不够，DNS 可能命中缓存。
