# -*- coding: utf-8 -*-
"""用 HTTP Date 逐站点求交，测本机时钟相对真值的偏差（只读）。

HTTP Date 只到秒，单次只能给出 [D, D+1) 的区间。对同一站点多次采样，
每次请求落在秒内不同相位，区间求交后会收窄到 RTT 量级。

输出 offset = 真值 - 本机；正值表示本机落后。
"""
import calendar
import socket
import sys
import time

HOSTS = [
    ("www.baidu.com", "/"),
    ("www.qq.com", "/"),
    ("connect.rom.miui.com", "/generate_204"),
]
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
N = int(ARGS[0]) if ARGS else 25
TIMEOUT = 5

MINSTEP = 0.5
for _a in sys.argv[1:]:
    if _a.startswith("--min="):
        MINSTEP = float(_a.split("=", 1)[1])


def sample(host, path):
    t0 = time.time()
    s = socket.create_connection((host, 80), TIMEOUT)
    s.settimeout(TIMEOUT)
    s.sendall("GET %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: probe/1.0\r\n"
              "Connection: close\r\n\r\n" % (path, host))
    buf = ""
    while "\r\n" not in buf and len(buf) < 4096:
        d = s.recv(2048)
        if not d:
            break
        buf += d
    t1 = time.time()
    s.close()
    date = ""
    for line in buf.split("\r\n"):
        if line.lower().startswith("date:"):
            date = line.split(":", 1)[1].strip()
            break
    if not date:
        return None
    # "Sun, 01 Nov 2026 11:48:36 GMT"
    tm = time.strptime(date, "%a, %d %b %Y %H:%M:%S GMT")
    return calendar.timegm(tm), t0, t1


def main():
    centers = []
    for host, path in HOSTS:
        lo, hi = -1e9, 1e9
        ok = 0
        rtts = []
        for _ in range(N):
            try:
                r = sample(host, path)
            except Exception:
                continue
            if not r:
                continue
            d, t0, t1 = r
            tmid = (t0 + t1) / 2.0
            rtts.append(t1 - t0)
            lo = max(lo, d - tmid)
            hi = min(hi, d + 1.0 - tmid)
            ok += 1
        if ok == 0:
            print("%-24s 全部失败" % host)
            continue
        if lo > hi:                       # 不该发生：说明有时钟跳变
            print("%-24s 区间为空 (lo=%.3f hi=%.3f) 丢弃" % (host, lo, hi))
            continue
        c = (lo + hi) / 2.0
        centers.append(c)
        print("%-24s n=%-3d rtt_med=%.3fs  区间宽=%.3fs  offset=%+.3f s"
              % (host, ok, sorted(rtts)[len(rtts) // 2], hi - lo, c))
    if not centers:
        print("无有效结果")
        return 1
    centers.sort()
    m = centers[len(centers) // 2] if len(centers) % 2 else \
        (centers[len(centers) // 2 - 1] + centers[len(centers) // 2]) / 2.0
    print("\n中位 offset = %+.3f s  (正=本机落后, 负=本机超前)" % m)
    print("本机时间     = %s" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()))
    print("SETEPOCH=%.2f  # true_epoch = local + offset" % (time.time() + m))

    if "--step" in sys.argv:
        if abs(m) < MINSTEP:
            print("偏差 %.3f s 小于阈值 %.2f s, 不步进" % (m, MINSTEP))
            return 0
        tgt = time.time() + m
        import ctypes
        tv = (ctypes.c_long * 2)(int(tgt), int(round((tgt - int(tgt)) * 1e6)))
        r = ctypes.CDLL("libc.so.6").settimeofday(tv, None)
        print("settimeofday -> %s  步进 %+.3f s" % (r, m))
        print("新时间 = %s" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
