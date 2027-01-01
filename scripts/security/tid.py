#!/usr/bin/python2
# -*- coding: utf-8 -*-
"""V9200 威胁情报匹配引擎 (tid)

在容器 netns 内用 AF_PACKET 旁听 br-lan，对下行设备的出网流量做 IOC 匹配：
  * IP 情报：新会话首包比对 IP 库 + 恶意网段
  * 域名情报：DNS 查询名比对域名库（同时用于命中"命中用户"归属）
输出 hits.jsonl（字段对齐派网 威胁情报/命中日志）+ hosts.json（命中用户）

只读旁听，不修改任何转发路径。
"""
import socket, struct, time, os, sys, json, signal, threading, errno

TI_DIR = os.environ.get("TI_DIR", "/var/lib/docker/volumes/openwrt-data/_data/ti")
IFACE = os.environ.get("TI_IFACE", "br-lan")
LAN_NET = "192.168.10."
HIT_SUPPRESS = 300      # 同一 (源, IOC) 5 分钟内只记一次
FLOW_TTL = 120
ROTATE_BYTES = 64 * 1024 * 1024

RUN = True


def log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stderr.flush()


def ip2int(s):
    try:
        return struct.unpack("!I", socket.inet_aton(s))[0]
    except Exception:
        return None


def int2ip(n):
    return socket.inet_ntoa(struct.pack("!I", n))


# ---------------- IOC 库 ----------------
class IOC(object):
    def __init__(self):
        self.ips = {}
        self.domains = {}
        self.by_mask = {}     # masklen -> set(prefix_int)
        self.netinfo = {}     # (masklen, prefix) -> (level, type, family)
        self.mtime = 0

    def load(self):
        p = os.path.join(TI_DIR, "iocs.json")
        try:
            st = os.stat(p)
        except OSError:
            log("IOC 库不存在: %s" % p)
            return False
        if st.st_mtime == self.mtime:
            return True
        with open(p) as f:
            d = json.load(f)
        self.ips = d.get("ips") or {}
        self.domains = d.get("domains") or {}
        self.by_mask = {}
        self.netinfo = {}
        for net in d.get("nets") or []:
            base, mlen, level, typ, fam, src = net
            n = ip2int(base)
            if n is None:
                continue
            key = (mlen, n >> (32 - mlen))
            self.by_mask.setdefault(mlen, set()).add(key[1])
            self.netinfo[key] = (level, typ, fam or src)
        self.mtime = st.st_mtime
        self.built = d.get("built") or ""
        log("IOC 已加载: IP=%d 网段=%d 域名=%d"
            % (len(self.ips), len(self.netinfo), len(self.domains)))
        return True

    def hit_ip(self, ip):
        r = self.ips.get(ip)
        if r:
            return r["l"], r["t"], r["f"] or r["s"]
        n = ip2int(ip)
        if n is None:
            return None
        for mlen, s in self.by_mask.items():
            k = n >> (32 - mlen)
            if k in s:
                return self.netinfo.get((mlen, k), ("高", "恶意网段", "net"))
        return None

    def hit_domain(self, name):
        r = self.domains.get(name)
        if r:
            return r["l"], r["t"], r["f"] or r["s"]
        i = name.find(".")
        while i > 0:
            r = self.domains.get(name[i + 1:])
            if r:
                return r["l"], r["t"], r["f"] or r["s"]
            i = name.find(".", i + 1)
        return None


# ---------------- DNS 解析 ----------------
def dns_qname(p):
    if len(p) < 13:
        return None
    try:
        if struct.unpack("!H", p[4:6])[0] < 1:
            return None
        i, labels = 12, []
        while i < len(p):
            l = ord(p[i])
            if l == 0:
                break
            if l & 0xC0:
                return None
            labels.append(p[i + 1:i + 1 + l])
            i += 1 + l
            if len(labels) > 20:
                return None
        if not labels:
            return None
        return ".".join(labels).lower()
    except Exception:
        return None


# ---------------- 地理富化 ----------------
class Geo(object):
    def __init__(self):
        self.cache = {}
        self.lock = threading.Lock()
        self.q = []
        self.p = os.path.join(TI_DIR, "geo_cache.json")
        try:
            with open(self.p) as f:
                self.cache = json.load(f)
        except Exception:
            self.cache = {}

    def get(self, ip):
        return self.cache.get(ip, "")

    def want(self, ip):
        with self.lock:
            if ip not in self.cache and ip not in self.q and len(self.q) < 500:
                self.q.append(ip)

    def seed_recent(self):
        """启动时从近期命中日志预热未知外网 IP 的 GeoIP 缓存。"""
        try:
            files = sorted([f for f in os.listdir(TI_DIR) if f.startswith("hits-") and f.endswith(".jsonl")], reverse=True)[:3]
            for fn in files:
                p = os.path.join(TI_DIR, fn)
                if not os.path.getsize(p):
                    continue
                with open(p) as f:
                    for line in f:
                        try:
                            rec = json.loads(line)
                            ip = rec.get("dst", "")
                            if ip and not ip.startswith(("10.", "192.168.", "172.", "127.")):
                                self.want(ip)
                        except Exception:
                            pass
        except Exception:
            pass

    def _save(self):
        try:
            tmp = self.p + ".new"
            with open(tmp, "w") as f:
                json.dump(self.cache, f, ensure_ascii=False)
            os.rename(tmp, self.p)
        except Exception:
            pass

    def _query_one(self, ip, urllib2):
        # 优先 ipwho.is（实测上游网络直连秒回），失败时回退 ip-api.com
        ua = {"User-Agent": "Mozilla/5.0 (V9200-TI/2.0)"}
        try:
            req = urllib2.Request("http://ipwho.is/%s" % ip, headers=ua)
            r = urllib2.urlopen(req, timeout=8)
            item = json.loads(r.read())
            if item.get("success"):
                conn = item.get("connection") or {}
                cc = item.get("country") or ""
                isp = conn.get("isp") or conn.get("org") or ""
                return ("%s %s" % (cc, isp)).strip() or "未知"
        except Exception:
            pass
        req = urllib2.Request("http://ip-api.com/json/%s?fields=status,country,isp&lang=zh-CN" % ip, headers=ua)
        r = urllib2.urlopen(req, timeout=8)
        item = json.loads(r.read())
        if item.get("status") == "success":
            return ("%s %s" % (item.get("country") or "", item.get("isp") or "")).strip() or "未知"
        return "未知"

    def run(self):
        import urllib2
        self.seed_recent()
        while RUN:
            with self.lock:
                batch = self.q[:20]
                self.q = self.q[20:]
            if not batch:
                time.sleep(5)
                continue
            dirty = 0
            for ip in batch:
                if not RUN:
                    break
                if ip in self.cache:
                    continue
                try:
                    self.cache[ip] = self._query_one(ip, urllib2)
                    dirty += 1
                except Exception as e:
                    log("geo 查询失败 (%s): %s" % (ip, e))
                time.sleep(0.5)
            if dirty > 0:
                self._save()
            time.sleep(3)


# ---------------- 主循环 ----------------
def main():
    global RUN
    ioc = IOC()
    ioc.load()
    geo = Geo()
    gt = threading.Thread(target=geo.run)
    gt.daemon = True
    gt.start()

    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
    s.bind((IFACE, 0))
    s.settimeout(1.0)
    log("监听 %s (netns %s)" % (IFACE, os.readlink("/proc/self/ns/net")))

    flows = {}
    last_hit = {}
    hosts = {}
    hits_f = None
    hits_day = None
    hits_count = 0
    last_dump = 0
    last_prune = 0
    last_reload = 0

    def open_hits():
        day = time.strftime("%Y%m%d")
        return open(os.path.join(TI_DIR, "hits-%s.jsonl" % day), "a"), day

    def emit(src, sport, dst, dport, proto, iocval, info, mac, action, kind):
        level, typ, fam = info
        rec = {
            "ts": int(time.time()),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "src": src, "sport": sport,
            "dst": dst, "dport": dport,
            "proto": proto,
            "geo": geo.get(dst) if kind == "ip" else "-",
            "level": level, "type": typ, "family": fam,
            "ioc": iocval,
            "action": action,
        }
        hits_f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        hits_f.flush()
        h = hosts.get(src)
        if not h:
            h = hosts[src] = {"mac": mac, "n": 0, "first": rec["ts"], "last": rec["ts"],
                              "level": "低", "last_ioc": ""}
        h["n"] += 1
        h["last"] = rec["ts"]
        h["mac"] = mac or h.get("mac")
        h["last_ioc"] = iocval
        if level == "高":
            h["level"] = "高"
        elif level == "中" and h["level"] != "高":
            h["level"] = "中"
        return rec

    while RUN:
        now = time.time()
        if hits_f is None:
            hits_f, hits_day = open_hits()
            log("命中日志: hits-%s.jsonl" % hits_day)

        # IOC 热更新
        if now - last_reload > 300:
            last_reload = now
            ioc.load()

        # 日志按天/按大小轮转
        if time.strftime("%Y%m%d") != hits_day or hits_f.tell() > ROTATE_BYTES:
            hits_f.close()
            hits_f, hits_day = open_hits()

        # 过期清理
        if now - last_prune > 30:
            last_prune = now
            for k in [k for k, v in flows.items() if now - v > FLOW_TTL]:
                del flows[k]
            for k in [k for k, v in last_hit.items() if now - v > 3600]:
                del last_hit[k]

        try:
            d = s.recv(65535)
        except socket.timeout:
            d = None
        except Exception as e:
            if getattr(e, "errno", None) == errno.EINTR:
                continue
            log("收包异常: %s" % e)
            time.sleep(1)
            continue

        if d:
            if len(d) < 34:
                continue
            eth = struct.unpack("!H", d[12:14])[0]
            off = 14
            if eth == 0x8100 and len(d) >= 38:
                eth = struct.unpack("!H", d[16:18])[0]
                off = 18
            if eth != 0x0800:
                continue
            mac = ":".join("%02x" % ord(c) for c in d[6:12])
            src = "%d.%d.%d.%d" % tuple(ord(c) for c in d[off + 12:off + 16])
            dst = "%d.%d.%d.%d" % tuple(ord(c) for c in d[off + 16:off + 20])
            proto = ord(d[off + 9])
            ih = (ord(d[off]) & 0x0F) * 4
            l4 = off + ih
            if l4 + 4 > len(d):
                continue

            # DNS: 只看出网方向的查询（发给网关 = 本机 192.168.10.1）
            if proto == 17 and src.startswith("10.123") and len(d) >= l4 + 8:
                sp, dp = struct.unpack("!HH", d[l4:l4 + 4])
                if dp == 53:
                    name = dns_qname(d[l4 + 8:])
                    if name:
                        info = ioc.hit_domain(name)
                        if info:
                            k = (src, name)
                            if now - last_hit.get(k, 0) > HIT_SUPPRESS:
                                last_hit[k] = now
                                emit(src, sp, dst, dp, "udp", name, info,
                                     mac, "阻断", "domain")
                                hits_count += 1
                    continue

            # 只统计下行设备 -> 公网 的新会话
            if not src.startswith(LAN_NET):
                continue
            if dst.startswith("10.") or dst.startswith("192.168.") or dst.startswith("172.") \
               or dst.startswith("127.") or dst.startswith("169.254.") or dst.startswith("224."):
                continue
            if proto == 6:
                if l4 + 14 > len(d):
                    continue
                sport, dport = struct.unpack("!HH", d[l4:l4 + 4])
                flags = ord(d[l4 + 13])
                if not (flags & 0x02) or (flags & 0x10):   # 只认 SYN，不认 SYN+ACK
                    continue
                pname = "tcp"
            elif proto == 17:
                sport, dport = struct.unpack("!HH", d[l4:l4 + 4])
                pname = "udp"
            else:
                continue

            fk = (src, dst, sport, dport, proto)
            if fk in flows:
                continue
            flows[fk] = now

            info = ioc.hit_ip(dst)
            if info:
                k = (src, dst)
                if now - last_hit.get(k, 0) > HIT_SUPPRESS:
                    last_hit[k] = now
                    iocval = "%s:%d" % (dst, dport)
                    emit(src, sport, dst, dport, pname, iocval, info, mac, "告警", "ip")
                    geo.want(dst)
                    hits_count += 1

        # 定期落盘命中用户
        if now - last_dump > 10:
            last_dump = now
            try:
                tmp = os.path.join(TI_DIR, "hosts.json.new")
                with open(tmp, "w") as f:
                    json.dump({"ts": int(now), "hosts": hosts}, f, ensure_ascii=False)
                os.rename(tmp, os.path.join(TI_DIR, "hosts.json"))
                # TSV / KV 副本：CGI 是 BusyBox ash，直接读文本比解析 JSON 可靠
                tsv = os.path.join(TI_DIR, "hosts.tsv.new")
                with open(tsv, "w") as f:
                    for ip, h in sorted(hosts.items(), key=lambda kv: -kv[1]["n"]):
                        f.write("%s\t%s\t%d\t%s\t%s\t%d\n"
                                % (ip, h.get("mac") or "-", h["n"], h["level"],
                                   (h.get("last_ioc") or "-").replace("\t", " "), h["last"]))
                os.rename(tsv, os.path.join(TI_DIR, "hosts.tsv"))
                with open(os.path.join(TI_DIR, "status.txt"), "w") as f:
                    f.write("pid=%d\nflows=%d\nhits_total=%d\nioc_ips=%d\n"
                            "ioc_domains=%d\nioc_nets=%d\nbuilt=%s\nioc_built=%s\nnow=%d\n"
                            % (os.getpid(), len(flows), hits_count, len(ioc.ips),
                               len(ioc.domains), len(ioc.netinfo),
                               time.strftime("%Y-%m-%d %H:%M:%S"),
                               getattr(ioc, "built", ""), int(now)))
                with open(os.path.join(TI_DIR, "status.json"), "w") as f:
                    json.dump({"ts": int(now), "pid": os.getpid(), "iface": IFACE,
                               "flows": len(flows), "hits_total": hits_count,
                               "ioc_ips": len(ioc.ips), "ioc_domains": len(ioc.domains),
                               "ioc_nets": len(ioc.netinfo),
                               "built": time.strftime("%Y-%m-%d %H:%M:%S"),
                               "ioc_built": getattr(ioc, "built", "")}, f)
            except Exception as e:
                log("落盘失败: %s" % e)

    try:
        hits_f.close()
    except Exception:
        pass
    log("退出")


def stop(sig, frm):
    global RUN
    RUN = False
    log("收到信号 %d，准备退出" % sig)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    main()
