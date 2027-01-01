# -*- coding: utf-8 -*-
"""tiquar.py v2 —— 可疑设备隔离：高置信自动隔离 + 7天滚动窗口 + BMC/核心设施硬保护 (2026-12-27)"""
import json
import os
import subprocess
import sys
import time

TI = os.environ.get("TI_DIR", "/var/lib/docker/volumes/openwrt-data/_data/ti")
DATA = os.environ.get("DATA", "/var/lib/docker/volumes/openwrt-data/_data")
IP = os.environ.get("TI_IP_BIN", "/sbin/ip")

ALLOW_FILE = os.path.join(DATA, "etc/ti-quarantine-allow.conf")
SUS_FILE = os.path.join(DATA, "etc/ti-suspect.conf")
PROTECT_FILE = os.path.join(DATA, "etc/ti-protect.conf")
STATE = os.path.join(TI, "quarantine.state")
TABLE_BASE = 300
RULE_PREF = 10000
HIT_THRESHOLD = 3
WINDOW_DAYS = 7

AUTO_QUAR_TYPES = set([
    u"远控木马 C2",
    u"高危C2/失陷主机",
    u"多源共识恶意IP",
])

DEFAULT_ALLOW = [
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
]


def log(msg):
    sys.stdout.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


def batch(lines):
    if not lines:
        return 0
    p = os.path.join(TI, ".qbatch")
    with open(p, "w") as f:
        f.write("\n".join(lines) + "\n")
    try:
        pr = subprocess.Popen([IP, "-force", "-batch", p],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = pr.communicate()
        if pr.returncode != 0:
            log("    batch RC=%d %s" % (pr.returncode,
                                       (err or out or "").strip().replace("\n", " | ")))
        return pr.returncode
    finally:
        try:
            os.unlink(p)
        except Exception:
            pass


def read_list(path, default=None):
    out = []
    try:
        with open(path) as f:
            for l in f:
                l = l.split("#")[0].strip()
                if l:
                    out.append(l)
    except IOError:
        return list(default or [])
    return out


def recent_hit_files():
    valid_dates = set()
    for d in range(WINDOW_DAYS + 1):
        valid_dates.add(time.strftime("%Y%m%d", time.localtime(time.time() - d * 86400)))
    out = []
    try:
        files = sorted(os.listdir(TI))
    except OSError:
        return out
    for fn in files:
        if not (fn.startswith("hits-") and fn.endswith(".jsonl")):
            continue
        day = fn[5:-6]
        if day in valid_dates:
            out.append(fn)
    return out


def read_suspects():
    manual = set(read_list(SUS_FILE))
    protected = set(read_list(PROTECT_FILE))
    for i in range(200, 211):
        protected.add("192.168.10.%d" % i)
    protected.add("192.168.10.1")
    protected.add("192.168.10.2")

    out = set(manual)
    cnt = {}
    for fn in recent_hit_files():
        try:
            with open(os.path.join(TI, fn)) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    t = r.get("type")
                    if t not in AUTO_QUAR_TYPES:
                        continue
                    if r.get("level") != u"高":
                        continue
                    s = r.get("src")
                    if s and s.startswith("192.168.10."):
                        if s in protected:
                            continue
                        cnt[s] = cnt.get(s, 0) + 1
        except IOError:
            continue
    for ip, n in cnt.items():
        if n >= HIT_THRESHOLD and ip not in protected:
            out.add(ip)
    return out, cnt


def table_for(ip):
    try:
        last = int(ip.split(".")[3])
        if 0 <= last <= 255:
            return TABLE_BASE + last
    except Exception:
        pass
    return TABLE_BASE


LAN_CIDR = "192.168.10.0/24"


def _cmds(ip, allow):
    t = table_for(ip)
    c = []
    if _has_rule(ip, t):
        c.append("rule del from %s lookup %d" % (ip, t))
    c.append("route flush table %d" % t)
    c.append("route replace %s dev br-lan scope link table %d" % (LAN_CIDR, t))
    allow = [r for r in allow if r != LAN_CIDR]
    for r in allow:
        c.append("route replace %s dev tun0 table %d" % (r, t))
    c.append("route replace blackhole default table %d" % t)
    c.append("rule add from %s lookup %d pref %d" % (ip, t, RULE_PREF))
    return t, c


def apply_device(ip, allow, dry=False):
    t, cmds = _cmds(ip, allow)
    if dry:
        n = len([r for r in allow if r != LAN_CIDR])
        log("  [dry] 隔离 %s -> table %d（放行 %d 条）" % (ip, t, n))
        return
    batch(cmds)
    log("  已隔离 %s -> table %d（放行 %d 条 + blackhole default）"
        % (ip, t, len(allow)))


def remove_device(ip):
    t = table_for(ip)
    c = []
    if _has_rule(ip, t):
        c.append("rule del from %s lookup %d" % (ip, t))
    c.append("route flush table %d" % t)
    batch(c)
    log("  已解除隔离 %s (table %d)" % (ip, t))


def main():
    dry = "--dry" in sys.argv
    if "--remove" in sys.argv:
        for ip in sys.argv[sys.argv.index("--remove") + 1:]:
            remove_device(ip)
        return 0
    if "--status" in sys.argv:
        for ip in read_list(STATE):
            t = table_for(ip)
            print("  %-16s table %-4d 规则: %s  表项: %d" % (
                ip, t,
                "有" if _has_rule(ip, t) else "无",
                len(_table_lines(t))))
        return 0

    allow = read_list(ALLOW_FILE, DEFAULT_ALLOW)
    if not allow:
        log("!! 放行清单为空，拒绝执行（否则会立刻切断设备全部网络）")
        return 1

    prev = set(read_list(STATE))
    sus, cnt = read_suspects()

    log("命中统计(近%d天高置信C2): %s" % (
        WINDOW_DAYS,
        ", ".join("%s×%d" % (k, v) for k, v in sorted(cnt.items(), key=lambda x: -x[1])[:8])
        if cnt else "(无)"))
    log("可疑设备 %d 台: %s" % (len(sus), ", ".join(sorted(sus)) or "(无)"))
    if not sus:
        for ip in sorted(prev):
            remove_device(ip)
        if not dry:
            open(STATE, "w").close()
        return 0

    for ip in sorted(prev - sus):
        remove_device(ip)
    for ip in sorted(sus):
        t = table_for(ip)
        if ip in prev and _has_rule(ip, t) and _table_lines(t):
            log("  已在隔离中: %s (table %d)" % (ip, t))
            continue
        if ip in prev and not dry:
            log("  规则缺失，重建 %s (table %d)" % (ip, t))
        apply_device(ip, allow, dry)

    if not dry:
        tmp = STATE + ".new"
        with open(tmp, "w") as f:
            for ip in sorted(sus):
                f.write(ip + "\n")
        os.rename(tmp, STATE)
    return 0


def _table_lines(t):
    try:
        r = subprocess.Popen([IP, "route", "show", "table", str(t)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out = r.communicate()[0]
        return [l for l in out.splitlines() if l.strip()]
    except Exception:
        return []


def _has_rule(ip, t):
    try:
        r = subprocess.Popen([IP, "rule", "show"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out = r.communicate()[0]
        for l in out.splitlines():
            if ("from %s" % ip) in l and ("lookup %d" % t) in l:
                return True
    except Exception:
        pass
    return False


if __name__ == "__main__":
    sys.exit(main())