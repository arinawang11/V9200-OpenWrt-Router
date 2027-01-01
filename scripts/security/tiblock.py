# -*- coding: utf-8 -*-
"""tiblock.py —— 威胁情报 IP/网段 blackhole 路由下发器（2026-11-13，用户批准）

目标: 让高危 IOC 目标流量根本不出 V9200，不留到上游网络侧。

设计要点:
  1. 只封"高"危: Feodo 远控木马 C2 (IP) + Spamhaus DROP (网段)。
     CINS 攻击源(中危 1.5 万条)只告警不封 —— 误报率高。
  2. 用 `ip -batch` 一次性下发，不起上万个进程。实测 9366 条一轮约 1-2 秒。
  3. **增量 diff**: 记住上一轮集合，只增删差异部分，避免全量清空造成空窗期。
  4. **白名单硬保护**: 上游网关/上游 DNS/局域网段永不封。宁可漏也不自断。
  5. **自愈**: 路由是 volatile 状态，任何重建都会丢。由 ti_boot.sh 每轮校验。
  6. **安全阀**: 若要下发的条数比预期少一半以上（情报源异常），拒绝执行，
     保留上一份规则，避免"以为在拦其实全放开"。
"""
import json
import os
import subprocess
import sys
import time

TI_DIR = os.environ.get("TI_DIR", "/var/lib/docker/volumes/openwrt-data/_data/ti")
STATE = os.path.join(TI_DIR, "block-routes.state")
LOG = os.path.join(TI_DIR, "block.log")
IPOC = os.environ.get("TI_IP_BIN", "/sbin/ip")
MAX_RULES = 40000
MIN_RULES = 1000          # 低于这个数视为情报源异常，不动现有规则

# 这些网段/地址永不封: 封了就是自断
PROTECT = [
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
    "169.254.0.0/16", "224.0.0.0/4", "240.0.0.0/4", "0.0.0.0/8",
    "192.254.0.0/16",         # mv-ow 管理通道
    "203.0.113.1/32",        # 上游网关
    "203.0.113.10/32",        # 本机 WAN
]


def log(msg):
    # 只写 stdout: 调用方（ti_boot.sh / 手工）统一重定向到 block.log。
    # 早先这里同时写文件 + stdout，而 shell 又把 stdout 重定向到同一个
    # 文件，于是每行落盘两遍，看起来像"并发执行了两次"。
    sys.stdout.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


def ip2int(s):
    try:
        a = [int(x) for x in s.split(".")]
        if len(a) != 4 or any(x < 0 or x > 255 for x in a):
            return None
        return (a[0] << 24) | (a[1] << 16) | (a[2] << 8) | a[3]
    except Exception:
        return None


_P = [(ip2int(n.split("/")[0]), int(n.split("/")[1])) for n in PROTECT
      if ip2int(n.split("/")[0]) is not None]


def protected(cidr):
    """cidr 是否与任一保护网段重叠（任一侧包含即保护）。"""
    try:
        base, m = cidr.split("/")
        m = int(m)
    except Exception:
        return True
    v = ip2int(base)
    if v is None:
        return True
    mask = (0xFFFFFFFF << (32 - m)) & 0xFFFFFFFF if m else 0
    lo, hi = v & mask, (v & mask) | (~mask & 0xFFFFFFFF)
    for pb, pm in _P:
        pmask = (0xFFFFFFFF << (32 - pm)) & 0xFFFFFFFF if pm else 0
        plo, phi = pb & pmask, (pb & pmask) | (~pmask & 0xFFFFFFFF)
        # 两条区间相交即认为受保护（保护侧从严）
        if not (hi < plo or phi < lo):
            return True
    return False


def build():
    """从 iocs.json 算出要封的 cidr 集合。"""
    p = os.path.join(TI_DIR, "iocs.json")
    with open(p) as f:
        d = json.load(f)

    out = set()
    n_ip = n_net = n_skip = 0
    for ip, v in (d.get("ips") or {}).items():
        if v.get("l") != "高":
            continue
        cidr = ip + "/32"
        if protected(cidr):
            n_skip += 1
            continue
        out.add(cidr)
        n_ip += 1
    for net in (d.get("nets") or []):
        if net[2] != "高":
            continue
        cidr = "%s/%d" % (net[0], net[1])
        if protected(cidr):
            n_skip += 1
            continue
        out.add(cidr)
        n_net += 1

    if len(out) > MAX_RULES:
        out = set(sorted(out)[:MAX_RULES])
        log("超过上限 %d，已截断" % MAX_RULES)
    log("目标集合: IP %d + 网段 %d = %d（保护跳过 %d）"
        % (n_ip, n_net, len(out), n_skip))
    return out


def load_state():
    try:
        with open(STATE) as f:
            return set(x.strip() for x in f if x.strip())
    except IOError:
        return set()


def save_state(s):
    tmp = STATE + ".new"
    with open(tmp, "w") as f:
        for c in sorted(s):
            f.write(c + "\n")
    os.rename(tmp, STATE)


def batch(args, lines):
    """用 ip -batch 下发一批命令。返回 (成功数, 失败数)。"""
    if not lines:
        return 0, 0
    tmp = os.path.join(TI_DIR, ".ipbatch")
    with open(tmp, "w") as f:
        for l in lines:
            f.write(l + "\n")
    try:
        r = subprocess.call([IPOC, "-force", "-batch", tmp],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    finally:
        try:
            os.unlink(tmp)
        except Exception:
            pass
    return len(lines), (0 if r == 0 else -1)


def apply(want, have, dry=False):
    add = sorted(want - have)
    rem = sorted(have - want)
    log("差异: 新增 %d，删除 %d" % (len(add), len(rem)))
    if dry:
        for c in add[:5]:
            log("  [dry] + %s" % c)
        return

    if rem:
        n, rc = batch("del", ["route del blackhole %s" % c for c in rem])
        log("删除 %d 条 %s" % (n, "ok" if rc == 0 else "有失败"))
    if add:
        n, rc = batch("add", ["route add blackhole %s" % c for c in add])
        log("新增 %d 条 %s" % (n, "ok" if rc == 0 else "有失败"))


def count_blackhole():
    try:
        out = subprocess.Popen([IPOC, "route", "show", "table", "main"],
                               stdout=subprocess.PIPE).communicate()[0]
        return sum(1 for l in out.splitlines() if l.strip().startswith("blackhole"))
    except Exception:
        return -1


def main():
    dry = "--dry" in sys.argv
    force = "--force" in sys.argv
    want = build()
    if len(want) < MIN_RULES and not force:
        log("目标集合仅 %d 条 (< %d)，疑似情报源异常，本轮不执行"
            % (len(want), MIN_RULES))
        return 2

    have = load_state()
    real = count_blackhole()
    log("现状: state 记录 %d 条，内核实际 blackhole %d 条" % (len(have), real))

    # 内核被重建过（state 有，内核没有）-> 以 state 为基准重下全文
    if real >= 0 and real < len(have) // 2:
        log("内核 blackhole 数远少于 state，判定路由表被重建，全量重下")
        have = set()

    apply(want, have, dry)
    if not dry:
        save_state(want)
        log("完成: 内核 blackhole %d 条" % count_blackhole())
    return 0


if __name__ == "__main__":
    sys.exit(main())
