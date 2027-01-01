#!/usr/bin/python2
# -*- coding: utf-8 -*-
"""ptp2sys.py —— V9200 离线 GNSS + OCXO 硬件时钟同步守护 (2026-12-27)

原理:
  HWM.EXE 持续用板载 u-blox M8 GNSS + AD9516 + OCXO 驯服 /dev/ptp0 (Intel E800 PHC)，
  时钟基准为 TAI (= UTC + 37 s)。本守护直接从 /dev/ptp0 读取纳秒级硬件时间，
  通过 PI 伺服 + Linux adjtimex() 平滑校准 CLOCK_REALTIME，零公网依赖即可让
  V9200 对内网提供亚毫秒级 Stratum-1 GPS+OCXO NTP 服务。

安全护栏:
  1. 校验 /board/clk/state: 仅在 LOCKED(3) 或 OCXO HOLDOVER(2) 时同步
  2. 校验 PHC 合理性: epoch >= 2025-01-01 且单次读 RTT < 5 ms
  3. 偏差 > 0.5s 时 settimeofday 步进；<= 0.5s 时用 adjtimex 平滑拉齐（零跳变）
"""
import ctypes, json, os, signal, sys, time, urllib2

DATA = os.environ.get("DATA", "/var/lib/docker/volumes/openwrt-data/_data")
LOG_FILE = os.path.join(DATA, "logs/ptp2sys.log")
STAT_FILE = os.path.join(DATA, "logs/ptp2sys.json")
PID_FILE = "/var/run/ptp2sys.pid"
PTP_DEV = "/dev/ptp0"
TAI_OFFSET = 37.0          # TAI - UTC (seconds, since 2017-01-01)
MIN_VALID_EPOCH = 1735689600.0  # 2025-01-01 UTC
INTERVAL = 10.0            # seconds
STEP_THRESH = 0.5          # step if |offset| > 0.5s

ADJ_STATUS    = 0x0001
ADJ_FREQUENCY = 0x0002
ADJ_MAXERROR  = 0x0004
ADJ_ESTERROR  = 0x0008
ADJ_TAI       = 0x0080


class timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


class timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


class timex(ctypes.Structure):
    _fields_ = [
        ("modes", ctypes.c_uint), ("offset", ctypes.c_long),
        ("freq", ctypes.c_long), ("maxerror", ctypes.c_long),
        ("esterror", ctypes.c_long), ("status", ctypes.c_int),
        ("constant", ctypes.c_long), ("precision", ctypes.c_long),
        ("tolerance", ctypes.c_long), ("time", timeval),
        ("tick", ctypes.c_long), ("ppsfreq", ctypes.c_long),
        ("jitter", ctypes.c_long), ("shift", ctypes.c_int),
        ("stabil", ctypes.c_long), ("jitcnt", ctypes.c_long),
        ("calcnt", ctypes.c_long), ("errcnt", ctypes.c_long),
        ("stbcnt", ctypes.c_long), ("tai", ctypes.c_int),
        ("pad", ctypes.c_int * 11),
    ]


librt = ctypes.CDLL("librt.so.1")
libc = ctypes.CDLL("libc.so.6")
RUNNING = True


def _stop(signum, frame):
    global RUNNING
    RUNNING = False


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)


def log(msg):
    try:
        d = os.path.dirname(LOG_FILE)
        if not os.path.isdir(d):
            os.makedirs(d)
        line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        with open(LOG_FILE, "a") as f:
            f.write(line)
        # Keep log bounded (~200KB)
        if os.path.getsize(LOG_FILE) > 250000:
            lines = open(LOG_FILE).readlines()[-1000:]
            with open(LOG_FILE + ".new", "w") as f:
                f.writelines(lines)
            os.rename(LOG_FILE + ".new", LOG_FILE)
    except Exception:
        pass


def check_clk_locked():
    """读取 HWM 8068 /board/clk/state: byte[5]=3(LOCKED) 或 2(HOLDOVER) 返回 True。"""
    try:
        d = urllib2.urlopen("http://127.0.0.1:8068/board/clk/state", timeout=2).read()
        if len(d) >= 6:
            st = ord(d[5])
            # 3=LOCKED (GNSS+OCXO), 2=HOLDOVER (OCXO 保持)
            return st in (2, 3), st
    except Exception:
        pass
    return False, -1


def sample_offset(clkid, n=5):
    """5 次夹逼采样取最小 RTT，消除调度抖动，返回 (offset_s, ptp_utc, rtt_us)。
    offset_s = (ptp_tai - 37.0) - sys_utc，正值表示系统时钟偏慢。"""
    best = None
    t1 = timespec()
    tp = timespec()
    t2 = timespec()
    for _ in range(n):
        if librt.clock_gettime(0, ctypes.byref(t1)) != 0:
            continue
        if librt.clock_gettime(ctypes.c_int(clkid), ctypes.byref(tp)) != 0:
            continue
        if librt.clock_gettime(0, ctypes.byref(t2)) != 0:
            continue
        s1 = t1.tv_sec + t1.tv_nsec * 1e-9
        s2 = t2.tv_sec + t2.tv_nsec * 1e-9
        rtt = s2 - s1
        if rtt < 0 or rtt > 0.005:
            continue
        ptp_utc = (tp.tv_sec + tp.tv_nsec * 1e-9) - TAI_OFFSET
        s_mid = 0.5 * (s1 + s2)
        off = ptp_utc - s_mid
        if best is None or rtt < best[2]:
            best = (off, ptp_utc, rtt * 1e6)
    return best


def step_clock(target_utc):
    tv = timeval()
    sec = int(target_utc)
    usec = int((target_utc - sec) * 1e6)
    if usec < 0:
        sec -= 1
        usec += 1000000
    tv.tv_sec = sec
    tv.tv_usec = usec
    return libc.settimeofday(ctypes.byref(tv), None)


def set_adjtimex(freq_ppm, off_s):
    tx = timex()
    tx.modes = ADJ_FREQUENCY | ADJ_STATUS | ADJ_MAXERROR | ADJ_ESTERROR | ADJ_TAI
    tx.freq = int(round(freq_ppm * 65536.0))
    tx.status = 0  # Clear STA_UNSYNC -> ntpd reports synced Stratum 1
    est_us = int(min(abs(off_s) * 1e6 + 50, 16000000))
    tx.esterror = est_us
    tx.maxerror = min(est_us + 1000, 16000000)
    tx.constant = int(TAI_OFFSET)
    return libc.adjtimex(ctypes.byref(tx))


def get_current_freq_ppm():
    tx = timex()
    tx.modes = 0
    if libc.adjtimex(ctypes.byref(tx)) >= 0:
        return tx.freq / 65536.0
    return 0.0


def write_stat(st):
    try:
        tmp = STAT_FILE + ".new"
        with open(tmp, "w") as f:
            json.dump(st, f, sort_keys=True)
        os.rename(tmp, STAT_FILE)
    except Exception:
        pass


def main():
    # Single-instance pidfile
    try:
        if os.path.exists(PID_FILE):
            old = int(open(PID_FILE).read().strip())
            if old != os.getpid() and os.path.exists("/proc/%d" % old):
                cmd = open("/proc/%d/cmdline" % old).read()
                if "ptp2sys.py" in cmd:
                    return 0
    except Exception:
        pass
    with open(PID_FILE, "w") as f:
        f.write("%d\n" % os.getpid())

    fd = os.open(PTP_DEV, os.O_RDONLY)
    clkid = ((~fd) << 3) | 3

    # Start integral term from current kernel freq (or seed ~+44.5 ppm if zero on fresh boot)
    cur_f = get_current_freq_ppm()
    i_ppm = cur_f if abs(cur_f) > 1.0 else 44.5
    log("ptp2sys 启动 (pid=%d, init_freq=%.2f ppm, TAI=%.0fs)" % (os.getpid(), i_ppm, TAI_OFFSET))

    tick_cnt = 0
    try:
        while RUNNING:
            ok_clk, clk_st = check_clk_locked()
            samp = sample_offset(clkid) if ok_clk else None
            if not ok_clk or samp is None:
                write_stat({"ts": int(time.time()), "locked": False, "clk_state": clk_st})
                if tick_cnt % 30 == 0:
                    log("等待时钟锁相 (clk_state=%d, samp=%s)" % (clk_st, "ok" if samp else "none"))
                tick_cnt += 1
                time.sleep(INTERVAL)
                continue

            off, ptp_utc, rtt_us = samp
            if ptp_utc < MIN_VALID_EPOCH:
                log("PHC 时间异常 (%.3f < 2025), 跳过" % ptp_utc)
                time.sleep(INTERVAL)
                continue

            action = "slew"
            if abs(off) > STEP_THRESH:
                rc = step_clock(ptp_utc)
                action = "step(rc=%d)" % rc
                log("步进校准 %+.6f s -> rc=%d (clk_state=%d, rtt=%.1fus)" % (off, rc, clk_st, rtt_us))
                # Apply current integral freq immediately after step
                set_adjtimex(i_ppm, 0.0)
            else:
                # Damped PI servo: Kp cancels error in ~20s, Ki tracks crystal drift slowly
                p_ppm = max(-250.0, min(250.0, (off / 20.0) * 1e6))
                i_ppm = max(-300.0, min(300.0, i_ppm + (off / 180.0) * 1e6))
                total_ppm = max(-450.0, min(450.0, i_ppm + p_ppm))
                set_adjtimex(total_ppm, off)
                if tick_cnt % 60 == 0 or tick_cnt < 5:
                    log("锁相 offset=%+.6fs (%+.1fus) freq=%+.3fppm (I=%+.3f P=%+.3f) clk_st=%d rtt=%.1fus"
                        % (off, off * 1e6, total_ppm, i_ppm, p_ppm, clk_st, rtt_us))

            write_stat({
                "ts": int(time.time()),
                "built": time.strftime("%Y-%m-%d %H:%M:%S"),
                "locked": True,
                "clk_state": clk_st,
                "offset_us": round(off * 1e6, 2),
                "freq_ppm": round(i_ppm, 3),
                "rtt_us": round(rtt_us, 1),
                "action": action,
                "source": "GNSS+OCXO /dev/ptp0 (TAI-37)",
            })
            tick_cnt += 1
            time.sleep(INTERVAL)
    finally:
        try:
            os.close(fd)
        except Exception:
            pass
        try:
            if os.path.exists(PID_FILE) and open(PID_FILE).read().strip() == str(os.getpid()):
                os.unlink(PID_FILE)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())