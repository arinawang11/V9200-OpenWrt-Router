#!/usr/bin/env python2
# -*- coding: utf-8 -*-
"""V9200 (Snow Ridge P5962B 24C) 隔离核分流脚本 (CPU 21-23)。

硬件现状:
  - CGEL 内核将 CPU 16-23 设为 isolated，默认 3900+ 个基站线程全挤在 CPU 0-15，
    CPU 16-17 偶有 1 条平台线程，CPU 18-23 共 6 颗物理核 100% 空闲。
  - 宿主机原厂守护会周期性维持网卡硬中断在 CPU 1-5 (eth19=1, eth16=2, eth18=3,
    eth7=4, eth100=5)，为避免与其拉锯抖动，本脚本只读取 IRQ 状态，不改写 IRQ 亲和性；
  - 仅将 OpenWrt 路由关键用户态进程稳定绑定到零干扰隔离物理核 (CGEL 单核绑定，
    避免 CGEL 过滤多核孤立掩码导致 actual 亲和列表为空):
      CPU 21 : natd 用户态 NAT 引擎 (独占核心，零业务线程竞争)
      CPU 22 : 实时授时专核 (ptpgm.py / ptp4l / ptp2sys.py / ntpd，零网络抖动)
      CPU 23 : 控制面与 WebUI (uhttpd / dnsmasq / faultd / gnss-sync / tid / switch_poll)

全程幂等、随时可回退，由 watchdog.sh 周期性无感调用。
"""
import ctypes
import os
import sys
import time

DATA = "/var/lib/docker/volumes/openwrt-data/_data"
OUT_JSON = DATA + "/run/cpu-offload.json"
LOG_FILE = DATA + "/logs/cpu-offload.log"

try:
    _INT = (int, long)
except NameError:
    _INT = (int,)

IRQ_NAMES = (
    "ice_sw-eth16-TxRx-0",
    "ice_sw-eth19-TxRx-0",
    "ice_sw-eth100-TxRx-0",
    "ice_sw-eth18-TxRx-0",
    "ice_sw-eth7-TxRx-0",
)

PROC_PLAN = [
    ("natd",        [21], lambda comm, cmd: "/bin/natd" in cmd),
    ("ptp4l",       [22], lambda comm, cmd: comm == "ptp4l" or "/bin/ptp4l" in cmd),
    ("ptpgm",       [22], lambda comm, cmd: "ptpgm.py" in cmd),
    ("ptp2sys",     [22], lambda comm, cmd: "ptp2sys.py" in cmd),
    ("ntpd",        [22], lambda comm, cmd: comm == "ntpd" and ("/usr/sbin/ntpd" in cmd or "ntpd" in cmd)),
    ("uhttpd",      [23], lambda comm, cmd: comm == "uhttpd" and "/www2" in cmd),
    ("dnsmasq",     [23], lambda comm, cmd: comm == "dnsmasq"),
    ("faultd",      [23], lambda comm, cmd: "faultd.py" in cmd),
    ("gnss-sync",   [23], lambda comm, cmd: "gnss-sync.py" in cmd),
    ("tid",         [23], lambda comm, cmd: "tid.py" in cmd),
    ("switch_poll", [23], lambda comm, cmd: "switch_poll.py" in cmd),
]

_libc = ctypes.CDLL("libc.so.6", use_errno=True)


def cpus_to_mask(cpus):
    m = 0
    for c in cpus:
        m |= (1 << c)
    return m


def cpus_to_list_str(cpus):
    cpus = sorted(set(cpus))
    if not cpus:
        return ""
    ranges = []
    start = prev = cpus[0]
    for c in cpus[1:]:
        if c == prev + 1:
            prev = c
        else:
            ranges.append("%d-%d" % (start, prev) if prev > start else "%d" % start)
            start = prev = c
    ranges.append("%d-%d" % (start, prev) if prev > start else "%d" % start)
    return ",".join(ranges)


def set_tid_affinity(tid, cpus):
    mask = ctypes.c_ulonglong(cpus_to_mask(cpus))
    rc = _libc.sched_setaffinity(int(tid), ctypes.sizeof(mask), ctypes.byref(mask))
    return rc == 0


def get_tid_allowed(tid):
    try:
        with open("/proc/%d/status" % int(tid), "r") as f:
            for line in f:
                if line.startswith("Cpus_allowed_list:"):
                    val = line.split(":", 1)[1].strip()
                    # CGEL format: "21(actual)\t21(original)"
                    return val.split("(")[0].strip()
    except Exception:
        pass
    return ""


def read_irqs():
    """Read-only snapshot of ice_sw IRQ affinity (do not fight host IRQ manager)."""
    state = {}
    try:
        lines = open("/proc/interrupts", "r").read().splitlines()
    except Exception:
        return state
    for line in lines:
        parts = line.split()
        if len(parts) < 3 or not parts[0].endswith(":"):
            continue
        irq = parts[0][:-1]
        if not irq.isdigit():
            continue
        name = parts[-1]
        if name not in IRQ_NAMES:
            continue
        try:
            cur = open("/proc/irq/%s/smp_affinity_list" % irq, "r").read().strip()
        except Exception:
            cur = ""
        state[name] = {"irq": int(irq), "cpu": cur}
    return state


def apply_procs():
    changed = []
    state = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            comm = open("/proc/%s/comm" % pid, "r").read().strip()
            cmd = open("/proc/%s/cmdline" % pid, "rb").read().replace(b"\x00", b" ").decode("utf-8", "ignore").strip()
        except Exception:
            continue
        for label, cpus, pred in PROC_PLAN:
            if not pred(comm, cmd):
                continue
            want = cpus_to_list_str(cpus)
            tdir = "/proc/%s/task" % pid
            try:
                tids = os.listdir(tdir)
            except Exception:
                tids = [pid]
            moved = 0
            for tid in tids:
                if not tid.isdigit():
                    continue
                cur = get_tid_allowed(tid)
                if cur != want:
                    if set_tid_affinity(tid, cpus):
                        moved += 1
            if moved > 0:
                changed.append("%s(pid=%s,%dt):->%s" % (label, pid, moved, want))
            state.setdefault(label, []).append({"pid": int(pid), "cpus": want, "threads": len(tids)})
            break
    return changed, state


def to_json(o):
    if isinstance(o, dict):
        return "{" + ",".join('"%s":%s' % (k, to_json(v)) for k, v in sorted(o.items())) + "}"
    if isinstance(o, (list, tuple)):
        return "[" + ",".join(to_json(v) for v in o) + "]"
    if isinstance(o, bool):
        return "true" if o else "false"
    if isinstance(o, _INT):
        return str(o)
    s = str(o).replace("\\", "\\\\").replace('"', '\\"')
    return '"%s"' % s


def log_msg(msg):
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        with open(LOG_FILE, "a") as f:
            f.write("[%s] %s\n" % (ts, msg))
    except Exception:
        pass


def main():
    verbose = ("-v" in sys.argv or "--verbose" in sys.argv)
    irq_st = read_irqs()
    changes, proc_st = apply_procs()

    if changes:
        msg = "offload updated: " + ", ".join(changes)
        log_msg(msg)
        if verbose:
            print(msg)
    elif verbose:
        print("offload ok (no changes)")

    snap = {
        "ts": int(time.time()),
        "isolated_pool": "21-23",
        "irqs": irq_st,
        "procs": proc_st,
    }
    try:
        tmp = OUT_JSON + ".tmp"
        with open(tmp, "w") as f:
            f.write(to_json(snap) + "\n")
        os.rename(tmp, OUT_JSON)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
