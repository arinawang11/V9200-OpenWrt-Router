# 用户态 NAT 原理与生产演进（`nat-up.sh` / `natd` / `nat.py`）

[English](en/natd-internals.md) | **简体中文**

V9200 原厂内核未启用 `CONFIG_NETFILTER`（无 `iptables`/`nftables`/`nf_conntrack`），因此所有 NAT 改写必须在用户态完成。本文总结现网 **`wan100`（macvlan，原厂 VLAN 100）** 生产方案的关键不变量。

## 1. 数据面路径

```text
出向: LAN -> br-lan -> 内核路由 (default dev tun0)
        -> natd/nat.py 经 AF_PACKET 读 tun0 -> 改写源 IP/端口 & 校验和 (独占隔离核 CPU 21)
        -> 经 AF_PACKET 从 wan100@eth16 发出 -> 上游网关

入向: 上游网关 -> wan100@eth16
        ├── AF_PACKET 旁路副本 -> natd/nat.py 反查连接表 -> 还原目的 IP/端口 -> 注入 tun0 -> br-lan
        └── 内核 ip_rcv 副本 -> /32 无 connected 路由 + rp_filter=1 -> 静默丢弃（不发 RST）
```

## 2. 为什么从早期的 VLAN 16 (`eth16.16`) 迁移到 `wan100` (macvlan)

实测证明：
- 自建的 **VLAN 16** 平面在芯片侧缺少完整 FDB 学习域，出向被硬顶在 **26.9 Mbps**；
- 切换到厂商原生 **VLAN 100**（端口 50 设为 `pvid=100`、`[100:untag]`）后，双向立即可达千兆线速（出 920 / 入 898 Mbps）。
- 使用 **macvlan (`wan100@eth16`)** 而不是裸 `eth16` 或 802.1Q 子接口的原因：
  1. 端口 50 为 `[100:untag]`，无 tag 帧天然落入 VLAN 100，不能再打 802.1Q tag；
  2. 可给 `wan100` 分配独立且合法的本地管理 MAC（`02:00:00:00:21:11`），且**必须与父口 `eth16`（`02:00:00:00:21:10`）不同**——内核会拒绝子父同 MAC，静默回退成随机 MAC，导致每次重建后上游 ARP 失效。

## 3. 最核心不变量：`/32` + `rp_filter=1` + `arp_ignore=1`

- **绝不能给 `wan100` 配 `/24`**：`/24` 会自动生成 connected 路由，导致内核的 `rp_filter` 放行上游回包，内核找不到对应本地 socket 便会向所有长连接发 **TCP RST**，表现为“通几分钟就全断”。
- **必须配 `/32`**：
  ```sh
  ip addr replace 203.0.113.10/32 dev wan100
  # 通过宿主 nsenter 写入（容器内 /proc/sys 为只读）
  echo 1 > /proc/sys/net/ipv4/conf/wan100/rp_filter
  echo 1 > /proc/sys/net/ipv4/conf/wan100/arp_ignore
  echo 1 > /proc/sys/net/ipv4/conf/all/arp_ignore
  echo 0 > /proc/sys/net/ipv4/conf/wan100/proxy_arp
  ```
- **为什么 `arp_ignore` 要设成 `1` 而不是 `2`**：`/32` 不属于任何网段，`arp_ignore=2` 会拒绝响应上游 ARP 请求；设为 `1` 后，只要目的 IP 挂在收包接口上即正常应答。

## 4. `ifindex` 与 MAC 不变量自愈（`nat-up.sh` v2）

`natd` 启动时只通过 `if_nametoindex()` 绑定一次 `AF_PACKET` `ifindex`，并通过 `SIOCGIFHWADDR` 缓存一次源 MAC：
- 一旦 `wan100` 被外部重建，`ifindex` 改变，旧 `natd` 虽然活着但已成为黑洞；
- `scripts/host/nat-up.sh` 在每轮 15s 巡检中：
  1. 清理驻留在已废弃容器 `netns` 的旧 `natd`（防止死锁占用物理口）；
  2. 从 `/proc/<natd_pid>/net/packet` 读当前绑定的 `ifindex`，与 `/proc/<CPID>/root/sys/class/net/wan100/ifindex` 比对；
  3. 只要 `ifindex` 漂移、MAC 变更或 `--forward` 规则变更，立即安全重启 `natd`。

## 5. 入向端口转发（DNAT）

在 `/data/etc/nat-forward.conf` 中按行配置（参见 `configs/nat-forward.conf.example`）：
```text
tcp:8443:192.168.10.10:443
udp:51820:192.168.10.20:51820
```
`nat-up.sh` 会做严格白名单校验（仅允许 `tcp`/`udp`、端口 `1–65535` 及 RFC 1918 私网目标），自动翻译为 `--forward` 参数并在规则变化时重启 `natd` 生效。

## 6. 实现选择、隔离核绑定与吞吐参考

| 实现 | 文件 | 实测吞吐参考 | 说明 |
|---|---|---|---|
| **C 静态版 `natd`** | 自编译放入 `/data/bin/natd` | ~8.3M pkt/s（1G 线速余量 ~100x） | 推荐用于长期生产（需显式传 `TZ=CST-8` 防静态 `localtime_r` 锁死 UTC）；由 `cpu-offload.py` 单核绑定至隔离核 **`CPU 21`**，彻底消除原厂基站线程抢占 |
| **Python 回退版 `nat.py`** | `scripts/host/nat.py`（本仓库已内置） | ~39k pkt/s（~455 Mbps） | 开箱即用，或当 `natd` 启动异常时由 `nat-up.sh` 自动回退 |
