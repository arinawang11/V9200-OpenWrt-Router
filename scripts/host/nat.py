#!/usr/bin/env python2
# -*- coding: utf-8 -*-
"""
nat.py — V9200 用户态 NAT（Python 2.7，宿主 python3 被裁剪不可用）

内核没有 CONFIG_NETFILTER（iptables/nft 无法加载），故把 NAT 搬到用户态：

    LAN 客户端 --br-lan--> 内核(ip_forward=1) --默认路由--> tun0
                                                          |
                                                    nat.py 改写五元组
                                                          |
                                      eth16 (AF_PACKET 原始以太网帧, 自带 ARP/DHCP)
                                                          |
                                                       上游网关

内核只做"转发 + 路由"；地址/端口改写、校验和、MSS 钳制、ARP、DHCP
全部在本进程完成，完全不依赖 netfilter。

性能要点（2026-10-29）：
  * 校验和用 RFC 1624 增量更新，O(1) / 包，不再对整包做 Python 字节循环
    （旧实现 1500B 包要跑 ~1500 次循环，是唯一的真实瓶颈）
  * tun0 设 O_NONBLOCK，select 置位后循环读到 EAGAIN，摊薄 select 开销
  * AF_PACKET 同样批量读

用法:
    python2 nat.py --wan eth16 --lan tun0 [--mtu 1500] [--no-dhcp]
    python2 nat.py --wan eth16 --static-ip 192.168.1.100 --static-gw 192.168.1.1
"""

import argparse
import binascii
import fcntl
import os
import select
import socket
import struct
import sys
import time

# ---------------------------------------------------------------- 常量

ETH_P_IP = 0x0800
ETH_P_ARP = 0x0806

TUNSETIFF = 0x400454CA
SIOCGIFHWADDR = 0x8927
IFF_TUN = 0x0001
IFF_NO_PI = 0x1000

PROTO_ICMP = 1
PROTO_TCP = 6
PROTO_UDP = 17

DHCP_SERVER_PORT = 67
DHCP_CLIENT_PORT = 68

NAT_PORT_MIN = 20000
NAT_PORT_MAX = 60000
TCP_TIMEOUT = 600
UDP_TIMEOUT = 120
ICMP_TIMEOUT = 60

MASK16 = 0xFFFF
BCAST_MAC = b'\xff' * 6
ZERO_IP = b'\x00' * 4


def log(msg):
    sys.stderr.write('%s nat.py: %s\n' % (time.strftime('%F %T'), msg))
    sys.stderr.flush()


def _b(*vals):
    """等价于 py2 的 bytes([...])，py3 也能用"""
    return bytes(bytearray(vals))


# ---------------------------------------------------------------- 校验和

def _fold(s):
    while s >> 16:
        s = (s & MASK16) + (s >> 16)
    return s


def csum(data):
    """RFC 1071 反码和；仅用于本进程自己构造的包（DHCP）"""
    data = bytearray(data)
    if len(data) & 1:
        data.append(0)
    total = 0
    for i in range(0, len(data), 2):
        total += (data[i] << 8) | data[i + 1]
    return (~_fold(total)) & MASK16


def csum_update(cs, old, new):
    """RFC 1624 Eqn 3: HC' = ~(~HC + ~m + m')，O(1)"""
    s = (~cs & MASK16) + (~old & MASK16) + new
    return (~_fold(s)) & MASK16


def l4_csum(pkt, ihl, proto):
    """全量 L4 校验和（仅 DHCP 构造用）"""
    total = struct.unpack('!H', bytes(pkt[2:4]))[0]
    l4len = total - ihl
    pseudo = bytes(pkt[12:20]) + b'\x00' + _b(proto) + struct.pack('!H', l4len)
    seg = bytearray(pkt[ihl:total])
    if proto == PROTO_TCP:
        seg[16:18] = b'\x00\x00'
    elif proto == PROTO_UDP:
        seg[6:8] = b'\x00\x00'
    return csum(pseudo + bytes(seg))


def _w16(b, off):
    """取 b[off:off+2] 的网络序 16 位整数"""
    return (b[off] << 8) | b[off + 1]


def chg_ip(pkt, off, new_ip, ip_cs):
    """
    改写 IP 头中 off(12=src/16=dst) 处的 4 字节地址。

    返回 (新 IP 头校验和, [(old_word, new_word), ...])；
    调用方把这些字对应用到 TCP/UDP 伪头校验和上。
    """
    old_ip = pkt[off:off + 4]              # bytearray: 索引得 int (py2/py3 一致)
    if bytes(old_ip) == bytes(new_ip):
        return ip_cs, ()
    newbuf = bytearray(new_ip)
    words = []
    for k in (0, 2):
        o = _w16(old_ip, k)
        n = _w16(newbuf, k)
        if o != n:
            ip_cs = csum_update(ip_cs, o, n)
            words.append((o, n))
    pkt[off:off + 4] = new_ip
    return ip_cs, words


# ---------------------------------------------------------------- MSS 钳制

def clamp_mss(pkt, ihl, mss_max, l4_cs, l4_valid):
    """原地改 TCP MSS 选项，返回更新后的 TCP 校验和"""
    doff = ihl + (pkt[ihl + 12] >> 4) * 4
    i = ihl + 20
    while i < doff:
        kind = pkt[i]
        if kind == 0:                       # End of options
            break
        if kind == 1:                       # NOP
            i += 1
            continue
        if i + 1 >= doff:
            break
        ln = pkt[i + 1]
        if ln < 2:
            break
        if kind == 2 and ln == 4:           # MSS
            cur = _w16(pkt, i + 2)
            if cur > mss_max:
                pkt[i + 2:i + 4] = struct.pack('!H', mss_max)
                if l4_valid:
                    l4_cs = csum_update(l4_cs, cur, mss_max)
            return l4_cs
        i += ln
    return l4_cs


# ---------------------------------------------------------------- TUN

class Tun(object):
    def __init__(self, name):
        self.fd = os.open('/dev/net/tun', os.O_RDWR | os.O_NONBLOCK)
        ifr = struct.pack('16sH', name.encode(), IFF_TUN | IFF_NO_PI)
        fcntl.ioctl(self.fd, TUNSETIFF, ifr)
        self.name = name

    def read(self):
        """非阻塞读；无数据返回 None"""
        try:
            return bytearray(os.read(self.fd, 65535))
        except (socket.error, OSError, IOError):
            return None

    def write(self, pkt):
        try:
            os.write(self.fd, bytes(pkt))
        except (socket.error, OSError, IOError):
            pass


# ---------------------------------------------------------------- WAN

class WanLink(object):
    """WAN 侧原始以太网: ARP 解析、DHCP 租约、帧收发"""

    def __init__(self, iface, dhcp=True, static=None):
        self.iface = iface
        self.dhcp = dhcp
        self.static = static
        self.sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_IP))
        self.sock.bind((iface, ETH_P_IP))
        self.sock.setblocking(False)
        self.arp_sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ARP))
        self.arp_sock.bind((iface, ETH_P_ARP))
        self.arp_sock.setblocking(False)
        self.mac = self._iface_mac()
        self.ip = None
        self.gw = None
        self.dns = None
        self.gw_mac = None
        self.gw_mac_ts = 0
        self.lease_ts = 0
        self.lease_len = 0
        self.server_id = None
        self.xid = int(time.time()) & 0xFFFFFFFF

    def _iface_mac(self):
        # nsenter 只切 netns 不切 mount ns, /sys 是宿主视角, 必须用 ioctl
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            ifr = struct.pack('256s', self.iface[:15])
            r = fcntl.ioctl(s.fileno(), SIOCGIFHWADDR, ifr)
            return r[18:24]
        finally:
            s.close()

    # ---- 帧收发
    def send_frame(self, dst_mac, ethertype, payload):
        self.sock.send(dst_mac + self.mac + struct.pack('!H', ethertype) + payload)

    def recv_ip(self):
        """非阻塞读；无数据返回 None，非 IP 帧跳过"""
        while True:
            try:
                frame = self.sock.recv(65535)
            except (socket.error, OSError, IOError):
                return None
            if len(frame) < 34 or frame[12:14] != b'\x08\x00':
                continue
            return bytearray(frame[14:])

    # ---- ARP
    def resolve(self, target_ip, timeout=3.0):
        now = time.time()
        if self.gw_mac and now - self.gw_mac_ts < 60:
            return self.gw_mac
        req = struct.pack('!6s6sH', BCAST_MAC, self.mac, ETH_P_ARP)
        req += struct.pack('!HHBBH', 1, ETH_P_IP, 6, 4, 1)
        req += self.mac + socket.inet_aton(self.ip or '0.0.0.0')
        req += b'\x00' * 6 + socket.inet_aton(target_ip)
        req += b'\x00' * 18
        try:
            self.arp_sock.send(req)
        except (socket.error, OSError, IOError):
            return None
        deadline = time.time() + timeout
        while time.time() < deadline:
            r, _, _ = select.select([self.arp_sock], [], [], 0.2)
            if not r:
                continue
            try:
                frame = self.arp_sock.recv(2048)
            except (socket.error, OSError, IOError):
                continue
            if len(frame) < 42:
                continue
            if struct.unpack('!H', bytes(frame[20:22]))[0] != 2:       # reply
                continue
            if socket.inet_ntoa(frame[28:32]) != target_ip:
                continue
            self.gw_mac = frame[22:28]
            self.gw_mac_ts = time.time()
            log('ARP %s -> %s' % (target_ip, binascii.hexlify(self.gw_mac)))
            return self.gw_mac
        return None

    # ---- DHCP
    def _dhcp_build(self, msgtype, extra=b''):
        pkt = struct.pack('!BBBBIHH', 1, 1, 6, 0, self.xid, 0, 0)
        pkt += ZERO_IP * 4
        pkt += self.mac + b'\x00' * 10
        pkt += b'\x00' * 64 + b'\x00' * 128
        pkt += b'\x63\x82\x53\x63'
        pkt += _b(53, 1, msgtype) + extra + b'\xff'
        return pkt

    def _dhcp_send(self, payload):
        udp = struct.pack('!HHHH', DHCP_CLIENT_PORT, DHCP_SERVER_PORT, 8 + len(payload), 0)
        udp += payload
        ip = bytearray(struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0,
                                   ZERO_IP, b'\xff\xff\xff\xff'))
        ip[10:12] = struct.pack('!H', csum(ip))
        pkt = bytearray(bytes(ip) + udp)
        c = l4_csum(pkt, 20, PROTO_UDP)
        pkt[26:28] = struct.pack('!H', c or 0xFFFF)
        try:
            self.send_frame(BCAST_MAC, ETH_P_IP, bytes(pkt))
        except (socket.error, OSError, IOError) as e:
            log('DHCP 发送失败: %s' % e)

    @staticmethod
    def _dhcp_opts(payload):
        opts = {}
        i = 240
        while i < len(payload):
            code = payload[i]
            if code == 255:
                break
            if code == 0:
                i += 1
                continue
            if i + 1 >= len(payload):
                break
            ln = payload[i + 1]
            opts[code] = bytearray(payload[i + 2:i + 2 + ln])
            i += 2 + ln
        return opts

    def dhcp_acquire(self, timeout=15.0):
        self.xid = (self.xid + 1) & 0xFFFFFFFF
        log('DHCP DISCOVER (xid=%08x)' % self.xid)
        self._dhcp_send(self._dhcp_build(1, _b(55, 4, 1, 3, 6, 15)))
        deadline = time.time() + timeout
        offer = None
        while time.time() < deadline and offer is None:
            pkt = self.recv_ip()
            if not pkt or len(pkt) < 20 + 8 + 240:
                continue
            ihl = (pkt[0] & 0x0F) * 4
            if pkt[9] != PROTO_UDP:
                continue
            if struct.unpack('!H', bytes(pkt[ihl:ihl + 2]))[0] != DHCP_SERVER_PORT:
                continue
            payload = pkt[ihl + 8:]
            if payload[0] != 2:                          # BOOTREPLY
                continue
            if struct.unpack('!I', bytes(payload[4:8]))[0] != self.xid:
                continue
            opts = self._dhcp_opts(payload)
            mt = opts.get(53)
            if mt is not None and mt[0] == 2:            # OFFER
                offer = (payload, opts)
        if not offer:
            log('DHCP 无 OFFER')
            return False

        payload, opts = offer
        yiaddr = socket.inet_ntoa(bytes(payload[16:20]))
        server_id = bytes(opts.get(54, b''))
        log('DHCP OFFER %s' % yiaddr)
        extra = _b(50, 4) + bytes(payload[16:20])
        if server_id:
            extra += _b(54, len(server_id)) + server_id
        self._dhcp_send(self._dhcp_build(3, extra))
        deadline = time.time() + timeout
        while time.time() < deadline:
            pkt = self.recv_ip()
            if not pkt:
                continue
            ihl = (pkt[0] & 0x0F) * 4
            if len(pkt) < ihl + 8 + 240 or pkt[9] != PROTO_UDP:
                continue
            if struct.unpack('!H', bytes(pkt[ihl:ihl + 2]))[0] != DHCP_SERVER_PORT:
                continue
            pl = pkt[ihl + 8:]
            if struct.unpack('!I', bytes(pl[4:8]))[0] != self.xid:
                continue
            o = self._dhcp_opts(pl)
            mt = o.get(53)
            if mt is None or mt[0] != 5:                 # ACK
                continue
            self.ip = socket.inet_ntoa(bytes(pl[16:20]))
            self.gw = socket.inet_ntoa(bytes(o[3])) if 3 in o else None
            if 6 in o and len(o[6]) >= 4:
                self.dns = socket.inet_ntoa(bytes(o[6][:4]))
            self.lease_len = struct.unpack('!I', bytes(o[51]))[0] if 51 in o else 3600
            self.lease_ts = time.time()
            self.server_id = socket.inet_ntoa(bytes(o[54])) if 54 in o else None
            log('DHCP ACK ip=%s gw=%s dns=%s lease=%ds' %
                (self.ip, self.gw, self.dns, self.lease_len))
            return True
        log('DHCP 无 ACK')
        return False

    def ensure_ready(self):
        if self.static:
            self.ip, self.gw, self.dns = self.static
            log('静态 WAN: ip=%s gw=%s dns=%s' % (self.ip, self.gw, self.dns))
        elif self.dhcp:
            if not self.dhcp_acquire():
                return False
        else:
            log('未配置 WAN 地址')
            return False
        if self.gw:
            self.resolve(self.gw)
        return True

    def maybe_renew(self):
        if not self.dhcp or not self.lease_ts:
            return
        if time.time() - self.lease_ts > self.lease_len * 0.5:
            log('DHCP 续租')
            if not self.dhcp_acquire():
                log('续租失败, 继续使用旧地址')
            elif self.gw:
                self.resolve(self.gw)


# ---------------------------------------------------------------- NAT 表

class NatTable(object):
    def __init__(self):
        self.fwd = {}       # (proto, lan_ip, lan_port) -> [wan_port, ts]
        self.rev = {}       # (proto, wan_port) -> [lan_ip, lan_port, ts]
        self.next_port = NAT_PORT_MIN

    def alloc(self, proto, lan_ip, lan_port, now):
        key = (proto, lan_ip, lan_port)
        ent = self.fwd.get(key)
        if ent:
            ent[1] = now
            return ent[0]
        # 用 while 计数：py2 的 range(40000) 会先建 4 万元素列表
        tries = 0
        limit = NAT_PORT_MAX - NAT_PORT_MIN
        while tries < limit:
            tries += 1
            p = self.next_port
            self.next_port += 1
            if self.next_port > NAT_PORT_MAX:
                self.next_port = NAT_PORT_MIN
            if (proto, p) not in self.rev:
                self.fwd[key] = [p, now]
                self.rev[(proto, p)] = [lan_ip, lan_port, now]
                return p
        return None

    def lookup_rev(self, proto, wan_port, now):
        ent = self.rev.get((proto, wan_port))
        if ent:
            ent[2] = now
        return ent

    def gc(self, now):
        dead = []
        for key, v in self.rev.items():
            p = key[0]
            if p == PROTO_TCP:
                tmo = TCP_TIMEOUT
            elif p == PROTO_UDP:
                tmo = UDP_TIMEOUT
            else:
                tmo = ICMP_TIMEOUT
            if now - v[2] > tmo:
                dead.append((key, v))
        for key, v in dead:
            self.rev.pop(key, None)
            self.fwd.pop((key[0], v[0], v[1]), None)


# ---------------------------------------------------------------- 主逻辑

class Nat(object):
    def __init__(self, wan, tun, mtu):
        self.wan = wan
        self.tun = tun
        self.mtu = mtu
        self.mss_max = mtu - 40
        self.table = NatTable()
        self.rx_lan = 0
        self.rx_wan = 0
        self.tx_lan = 0
        self.last_lan_log = 0.0

    # LAN -> WAN
    def from_lan(self, pkt):
        self.rx_lan += 1
        wan_ip, gw = self.wan.ip, self.wan.gw
        if not wan_ip or not gw:
            now = time.time()
            if now - self.last_lan_log > 5:
                self.last_lan_log = now
                log('tun0 已收到 %d 个包, 但 WAN 未就绪' % self.rx_lan)
            return
        if len(pkt) < 20:
            return
        ihl = (pkt[0] & 0x0F) * 4
        proto = pkt[9]
        total = struct.unpack('!H', bytes(pkt[2:4]))[0]
        if ihl < 20 or total < ihl or total > len(pkt):
            return
        if total < len(pkt):
            pkt = bytearray(pkt[:total])

        ip_cs = _w16(pkt, 10)
        first_frag = (_w16(pkt, 6) & 0x1FFF) == 0
        l4_cs = 0
        l4_off = 0
        l4_valid = False
        if first_frag and proto in (PROTO_TCP, PROTO_UDP, PROTO_ICMP):
            if proto == PROTO_TCP:
                l4_off = ihl + 16
            elif proto == PROTO_UDP:
                l4_off = ihl + 6
            else:
                l4_off = ihl + 2
            if l4_off + 2 <= total:
                l4_cs = _w16(pkt, l4_off)
                l4_valid = not (proto == PROTO_UDP and l4_cs == 0)

        if first_frag:
            if proto == PROTO_TCP:
                if len(pkt) < ihl + 20:
                    return
                lan_port = _w16(pkt, ihl)
                wan_port = self.table.alloc(proto, bytes(pkt[12:16]), lan_port, time.time())
                if wan_port is None:
                    return
                if pkt[ihl + 13] & 0x02 and not pkt[ihl + 13] & 0x10:   # SYN
                    l4_cs = clamp_mss(pkt, ihl, self.mss_max, l4_cs, l4_valid)
                pkt[ihl:ihl + 2] = struct.pack('!H', wan_port)
                if l4_valid:
                    l4_cs = csum_update(l4_cs, lan_port, wan_port)
            elif proto == PROTO_UDP:
                if len(pkt) < ihl + 8:
                    return
                lan_port = _w16(pkt, ihl)
                wan_port = self.table.alloc(proto, bytes(pkt[12:16]), lan_port, time.time())
                if wan_port is None:
                    return
                pkt[ihl:ihl + 2] = struct.pack('!H', wan_port)
                if l4_valid:
                    l4_cs = csum_update(l4_cs, lan_port, wan_port)
            elif proto == PROTO_ICMP:
                if len(pkt) < ihl + 8 or pkt[ihl] != 8:                  # echo request
                    return
                icmp_id = _w16(pkt, ihl + 4)
                wan_id = self.table.alloc(proto, bytes(pkt[12:16]), icmp_id, time.time())
                if wan_id is None:
                    return
                pkt[ihl + 4:ihl + 6] = struct.pack('!H', wan_id)
                l4_cs = csum_update(l4_cs, icmp_id, wan_id)
                l4_valid = True
            else:
                return

        gw_mac = self.wan.gw_mac or self.wan.resolve(gw)
        if not gw_mac:
            return

        ip_cs, words = chg_ip(pkt, 12, socket.inet_aton(wan_ip), ip_cs)
        if l4_valid and proto in (PROTO_TCP, PROTO_UDP):
            for o, n in words:
                l4_cs = csum_update(l4_cs, o, n)
        pkt[10:12] = struct.pack('!H', ip_cs)
        if l4_valid:
            if proto == PROTO_UDP and l4_cs == 0:
                l4_cs = MASK16
            pkt[l4_off:l4_off + 2] = struct.pack('!H', l4_cs)
        self.wan.send_frame(gw_mac, ETH_P_IP, bytes(pkt))
        self.tx_lan += 1

    # WAN -> LAN
    def from_wan(self, pkt):
        self.rx_wan += 1
        if len(pkt) < 20:
            return
        ihl = (pkt[0] & 0x0F) * 4
        proto = pkt[9]
        total = struct.unpack('!H', bytes(pkt[2:4]))[0]
        if ihl < 20 or total < ihl or total > len(pkt):
            return
        if total < len(pkt):
            pkt = bytearray(pkt[:total])
        if (_w16(pkt, 6) & 0x1FFF) != 0:                # 非首片, 无法按端口查表
            return

        if proto == PROTO_ICMP:
            if len(pkt) < ihl + 8 or pkt[ihl] != 0:     # echo reply
                return
            wan_port = _w16(pkt, ihl + 4)
            l4_off = ihl + 2
        elif proto in (PROTO_TCP, PROTO_UDP):
            if len(pkt) < ihl + 8:
                return
            wan_port = _w16(pkt, ihl + 2)
            l4_off = ihl + (16 if proto == PROTO_TCP else 6)
        else:
            return
        if l4_off + 2 > total:
            return

        ent = self.table.lookup_rev(proto, wan_port, time.time())
        if not ent:
            return
        lan_ip, lan_port, _ = ent

        ip_cs = _w16(pkt, 10)
        l4_cs = _w16(pkt, l4_off)
        l4_valid = not (proto == PROTO_UDP and l4_cs == 0)

        if proto == PROTO_ICMP:
            pkt[ihl + 4:ihl + 6] = struct.pack('!H', lan_port)
            l4_cs = csum_update(l4_cs, wan_port, lan_port)
            l4_valid = True
        else:
            pkt[ihl + 2:ihl + 4] = struct.pack('!H', lan_port)
            if l4_valid:
                l4_cs = csum_update(l4_cs, wan_port, lan_port)

        ip_cs, words = chg_ip(pkt, 16, lan_ip, ip_cs)
        if l4_valid and proto in (PROTO_TCP, PROTO_UDP):
            for o, n in words:
                l4_cs = csum_update(l4_cs, o, n)

        pkt[10:12] = struct.pack('!H', ip_cs)
        if l4_valid:
            if proto == PROTO_UDP and l4_cs == 0:
                l4_cs = MASK16
            pkt[l4_off:l4_off + 2] = struct.pack('!H', l4_cs)
        self.tun.write(pkt)

    def run(self):
        log('启动: wan=%s lan=%s mtu=%d mss=%d' %
            (self.wan.iface, self.tun.name, self.mtu, self.mss_max))
        self.wan.ensure_ready()
        last_gc = time.time()
        next_retry = time.time() + 30
        while True:
            try:
                r, _, _ = select.select([self.tun.fd, self.wan.sock], [], [], 1.0)
            except (socket.error, OSError, IOError, ValueError):
                break
            for fd in r:
                if fd == self.tun.fd:
                    while True:
                        pkt = self.tun.read()
                        if pkt is None:
                            break
                        if pkt:
                            self.from_lan(pkt)
                else:
                    while True:
                        pkt = self.wan.recv_ip()
                        if pkt is None:
                            break
                        self.from_wan(pkt)
            now = time.time()
            if now - last_gc > 30:
                self.table.gc(now)
                last_gc = now
            if not self.wan.ip and now >= next_retry:
                log('WAN 未就绪, 30s 后重试 (lan_rx=%d wan_rx=%d)' %
                    (self.rx_lan, self.rx_wan))
                self.wan.ensure_ready()
                next_retry = now + 30
            self.wan.maybe_renew()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--wan', default='eth16')
    ap.add_argument('--lan', default='tun0')
    ap.add_argument('--mtu', type=int, default=1500)
    ap.add_argument('--no-dhcp', action='store_true')
    ap.add_argument('--static-ip')
    ap.add_argument('--static-gw')
    ap.add_argument('--static-dns')
    a = ap.parse_args()

    static = None
    if a.static_ip and a.static_gw:
        static = (a.static_ip, a.static_gw, a.static_dns or a.static_gw)

    tun = Tun(a.lan)
    wan = WanLink(a.wan, dhcp=not a.no_dhcp, static=static)
    Nat(wan, tun, a.mtu).run()


if __name__ == '__main__':
    main()
