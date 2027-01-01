#!/usr/bin/python2
# -*- coding: utf-8 -*-
"""V9200 威胁情报库更新器 v2 (2026-12-27)"""
import urllib2, ssl, socket, os, json, time, sys, re, gzip, StringIO, io

TI_DIR = os.environ.get("TI_DIR", "/var/lib/docker/volumes/openwrt-data/_data/ti")
DATA_DIR = os.environ.get("DATA", "/var/lib/docker/volumes/openwrt-data/_data")
ALLOW_FILE = os.path.join(DATA_DIR, "etc/ti-allowlist.conf")
IP_ALLOW_FILE = os.path.join(DATA_DIR, "etc/ti-ip-allowlist.conf")
CTX = ssl._create_unverified_context()
UA = "Mozilla/5.0 (V9200-TI/2.0)"
MAX_IPS = 400000
MAX_DOMAINS = 40000

RE_IP = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
RE_CIDR = re.compile(r"^(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})/(\d{1,2})")

FEEDS = [
    ("et-compromised", "https://rules.emergingthreats.net/blockrules/compromised-ips.txt", "高", "高危C2/失陷主机", "ET-Compromised"),
    ("ipsum-l5",       "https://raw.githubusercontent.com/stamparm/ipsum/master/levels/5.txt", "高", "多源共识恶意IP", "IPsum-L5"),
    ("blocklist-de",   "https://lists.blocklist.de/lists/strongips.txt", "高", "高频攻击源", "Blocklist.de"),
    ("cins",           "https://cinsscore.com/list/ci-badguys.txt", "中", "攻击源", "CINS"),
    ("spamhaus",       "https://www.spamhaus.org/drop/drop.txt", "高", "恶意网段", "Spamhaus DROP"),
]
DNS_FEED = ("urlhaus-dns", "https://malware-filter.gitlab.io/malware-filter/urlhaus-filter-domains.txt",
            "高", "恶意域名")


def valid_ip(s):
    m = RE_IP.match(s)
    if not m:
        return False
    return all(0 <= int(g) <= 255 for g in m.groups())


def ip2int(s):
    if not valid_ip(s):
        return None
    a = [int(x) for x in s.split(".")]
    return (a[0] << 24) | (a[1] << 16) | (a[2] << 8) | a[3]


def cidr_range(cidr):
    if "/" in cidr:
        b, m = cidr.split("/", 1)
        m = int(m)
    else:
        b, m = cidr, 32
    v = ip2int(b)
    if v is None or m < 0 or m > 32:
        return None
    mask = (0xFFFFFFFF << (32 - m)) & 0xFFFFFFFF if m else 0
    lo = v & mask
    hi = lo | (~mask & 0xFFFFFFFF)
    return (lo, hi)


def load_domain_allow():
    out = []
    try:
        f = io.open(ALLOW_FILE, encoding="utf-8")
    except IOError:
        return out
    for l in f:
        l = l.split("#")[0].strip().lower().strip(".")
        if l:
            out.append(l)
    f.close()
    return out


def load_ip_allow():
    out = []
    try:
        f = io.open(IP_ALLOW_FILE, encoding="utf-8")
    except IOError:
        return out
    for l in f:
        l = l.split("#")[0].strip()
        if not l:
            continue
        r = cidr_range(l)
        if r is not None:
            out.append(r)
    f.close()
    return out


def dom_allowed(dom, allow):
    for a in allow:
        if dom == a or dom.endswith("." + a):
            return True
    return False


def ip_or_cidr_allowed(cidr, allow_ranges):
    if not allow_ranges:
        return False
    r = cidr_range(cidr)
    if r is None:
        return False
    lo, hi = r
    for alo, ahi in allow_ranges:
        if not (hi < alo or ahi < lo):
            return True
    return False


def fetch(url, timeout=35):
    req = urllib2.Request(url, headers={"User-Agent": UA})
    r = urllib2.urlopen(req, context=CTX, timeout=timeout)
    data = r.read()
    if url.endswith(".gz"):
        data = gzip.GzipFile(fileobj=StringIO.StringIO(data)).read()
    return data


def load_prev():
    p = os.path.join(TI_DIR, "iocs.json")
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return {}


def main():
    dry = "--dry" in sys.argv
    prev = load_prev()
    prev_ips = prev.get("ips") or {}
    prev_nets = prev.get("nets") or []
    prev_domains = prev.get("domains") or {}

    ips = {}
    nets = []
    domains = {}
    report = []
    dom_allow = load_domain_allow()
    ip_allow = load_ip_allow()
    ip_skipped = 0

    for name, url, level, typ, family in FEEDS:
        t0 = time.time()
        try:
            text = fetch(url)
        except Exception as e:
            fb_ip = 0
            fb_net = 0
            for k, v in prev_ips.items():
                if v.get("s") == name and not ip_or_cidr_allowed(k, ip_allow):
                    if k not in ips:
                        ips[k] = v
                        fb_ip += 1
            for net in prev_nets:
                if len(net) >= 6 and net[5] == name:
                    if not ip_or_cidr_allowed("%s/%d" % (net[0], net[1]), ip_allow):
                        nets.append(net)
                        fb_net += 1
            report.append((name, fb_ip + fb_net, "FALLBACK(旧库) %s" % e))
            continue

        n = 0
        for line in text.splitlines():
            line = line.strip()
            if not line or line[0] in "#;":
                continue
            line = line.split(";")[0].split("#")[0].strip()
            if not line:
                continue
            mc = RE_CIDR.match(line)
            if mc and mc.group(1) and valid_ip(mc.group(1)):
                cidr = "%s/%d" % (mc.group(1), int(mc.group(2)))
                if ip_or_cidr_allowed(cidr, ip_allow):
                    ip_skipped += 1
                    continue
                nets.append([mc.group(1), int(mc.group(2)), level, typ, family, name])
                n += 1
                continue
            token = line.split()[0].split(",")[0].strip('"')
            if valid_ip(token):
                if ip_or_cidr_allowed(token, ip_allow):
                    ip_skipped += 1
                    continue
                if token not in ips:
                    ips[token] = {"l": level, "t": typ, "f": family, "s": name}
                    n += 1
        report.append((name, n, "%.1fs" % (time.time() - t0)))

    if ip_allow:
        report.append(("ip-allow", ip_skipped, "豁免IP/网段(规则%d)" % len(ip_allow)))

    dname, durl, dlevel, dtyp = DNS_FEED
    t0 = time.time()
    try:
        text = fetch(durl, timeout=60)
        dn = 0
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("!"):
                continue
            parts = line.split()
            dom = parts[-1].lower().strip(".")
            if ("." in dom and len(dom) < 200
                    and dom not in domains and not dom_allowed(dom, dom_allow)):
                domains[dom] = {"l": dlevel, "t": dtyp, "f": "", "s": dname}
                dn += 1
        if dn == 0 and prev_domains:
            for k, v in prev_domains.items():
                if not dom_allowed(k, dom_allow):
                    domains[k] = v
            report.append((dname, len(domains), "FALLBACK(空响应保留旧库)"))
        else:
            if dom_allow:
                report.append(("dom-allow", len(dom_allow), "豁免域名"))
            report.append((dname, dn, "%.1fs" % (time.time() - t0)))
    except Exception as e:
        for k, v in prev_domains.items():
            if not dom_allowed(k, dom_allow):
                domains[k] = v
        report.append((dname, len(domains), "FALLBACK(旧库) %s" % e))

    if len(ips) > MAX_IPS:
        order = {"et-compromised": 0, "ipsum-l5": 1, "blocklist-de": 2, "spamhaus": 3, "cins": 4}
        keys = sorted(ips.keys(), key=lambda k: (order.get(ips[k]["s"], 9), k))
        ips = dict((k, ips[k]) for k in keys[:MAX_IPS])

    out = {
        "ts": int(time.time()),
        "built": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ips": ips,
        "nets": nets,
        "domains": domains,
        "stats": {"ips": len(ips), "nets": len(nets), "domains": len(domains)},
        "sources": [{"name": r[0], "count": r[1], "note": r[2]} for r in report],
    }

    print("=== IOC 源 (v2) ===")
    for r in report:
        print("  %-16s %8d  %s" % r)
    print("=== 汇总 IP=%d  网段=%d  域名=%d ===" % (len(ips), len(nets), len(domains)))

    if dry:
        return 0

    if len(ips) == 0 and len(nets) == 0:
        print("!! IP 与网段全为空，放弃本次更新（保留旧库）")
        return 1

    if not os.path.isdir(TI_DIR):
        os.makedirs(TI_DIR)

    tmp = os.path.join(TI_DIR, "iocs.json.new")
    with open(tmp, "w") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    os.rename(tmp, os.path.join(TI_DIR, "iocs.json"))

    if len(domains) > 0:
        conf = os.path.join(TI_DIR, "block-domains.conf")
        with open(conf + ".new", "w") as f:
            f.write("# 由 ti_update.py v2 生成 %s，共 %d 条（上限 %d）\n"
                    % (out["built"], min(len(domains), MAX_DOMAINS), MAX_DOMAINS))
            f.write("# dnsmasq: 命中情报的域名返回 NXDOMAIN（不转发上游）\n")
            for i, dom in enumerate(sorted(domains.keys())):
                if i >= MAX_DOMAINS:
                    break
                f.write("address=/%s/\n" % dom)
        os.rename(conf + ".new", conf)

    sz = os.path.getsize(os.path.join(TI_DIR, "iocs.json"))
    print("已写入 %s/iocs.json (%.1f MB)" % (TI_DIR, sz / 1048576.0))
    return 0


if __name__ == "__main__":
    sys.exit(main())