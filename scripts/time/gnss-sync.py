# -*- coding: utf-8 -*-
"""V9200 宿主侧 GNSS 状态采集 / 对时守护

数据源: /var/lib/logs/BSP/gnsssvinfo.txt

【失效安全设计 —— 默认不步进】
gnsssvinfo.txt 由写进程用 stdio 缓冲落盘, 一条行的行首时间戳可能比它
"出现在文件里" 的时刻早 9 s 甚至更多。也就是说单看本文件无法区分:
    (a) 系统时钟比 GNSS 快了 9 s
    (b) 这条行是 9 s 之前写的, 只是刚刚被 flush 出来
历史事故: 守护把 (b) 当成 (a), 把系统时钟一次拨慢了 9.31 s。

因此本守护**默认只采集状态, 永不修改系统时钟**。
只有当管理员显式创建使能文件时, 才允许步进, 且仍要过三重新鲜度校验:
    1. 文件尺寸单次增长 <= LINE_MAX       (拒绝批量 flush)
    2. 文件 mtime 与行时间相差 <= FRESH_GAP (拒绝缓冲滞后)
    3. 行时间与当前时间相差 <= MAX_AGE      (拒绝陈旧末行)
默认状态下使能文件不存在, 设备重启后依旧是"不步进", 无需任何恢复动作。

【开机对表】本机 CMOS RTC 停在 2021 年, 每次重启系统时钟固定落后约 165 s。
该误差不由本守护处理, 而是启动时拉起 bootclock.sh —— 它用 HTTP Date 多站点
求交（clock_probe.py）拿到真值后步进一次, 精度 0.03–0.07 s。
"""
import calendar
import ctypes
import errno
import os
import re
import subprocess
import sys
import struct
import time
import urllib2

LOG_SRC = "/var/lib/logs/BSP/gnsssvinfo.txt"
DATA = "/var/lib/docker/volumes/openwrt-data/_data"
OUT_JSON = DATA + "/run/gnss.json"
LOG = DATA + "/logs/gnss-sync.log"
PIDFILE = "/var/run/gnss-sync.pid"

# 使能文件: 存在才允许步进。默认不存在 == 失效安全。
ALLOW_STEP = [DATA + "/etc/gnss-allow-step",
              "/mnt/flash/autotest/openwrt-backup/etc/gnss-allow-step"]

POLL = 5.0            # 轮询周期 (s)
STEP_MIN = 1.5        # 偏差超过此值才动时钟 (s)
STEP_MAX = 3600.0     # 偏差超过此值判为异常行, 拒绝校正
# 开机对表交给 bootclock.sh（HTTP Date 求交），本守护自己仍然只采集、不拨钟。
BOOTCLOCK = DATA + "/bin/bootclock.sh"
HALF = 0.5            # 整秒量化补偿
LINE_MAX = 2048       # 单次轮询允许的最大文件增长 (约 2 行)
FRESH_GAP = 3.0       # 文件 mtime 与行时间允许的最大差 (s)
MAX_AGE = 90.0        # 行时间与当前时间允许的最大差 (s)

PAT = re.compile(r"^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2}) ")
FIX_TEXT = {0: "无定位", 3: "2D", 4: "3D", 5: "仅授时"}

_libc = ctypes.CDLL("libc.so.6", use_errno=True)

try:
    _INT = (int, long)
except NameError:
    _INT = (int,)


class Timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


def set_system_time(t):
    """以 epoch 秒 t 设置系统时钟"""
    tv = Timeval(int(t), int(round((t - int(t)) * 1000000)))
    if _libc.settimeofday(ctypes.byref(tv), None) != 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))


def log(msg):
    try:
        d = os.path.dirname(LOG)
        if not os.path.isdir(d):
            os.makedirs(d)
        with open(LOG, "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def allow_step_path():
    """返回使能文件路径; 未使能返回 None"""
    for p in ALLOW_STEP:
        if os.path.exists(p):
            return p
    return None


def read_tail():
    """返回 (epoch, 原始行, 文件尺寸, 文件 mtime)"""
    try:
        stt = os.stat(LOG_SRC)
        with open(LOG_SRC, "rb") as f:
            try:
                f.seek(-16384, os.SEEK_END)
            except IOError:
                f.seek(0)
            tail = f.read()
    except (IOError, OSError):
        return None, None, None, None
    for line in reversed(tail.split("\n")):
        m = PAT.match(line)
        if not m:
            continue
        try:
            st = time.strptime(m.group(0).strip(), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        return calendar.timegm(st), line.rstrip("\r"), stt.st_size, stt.st_mtime
    return None, None, stt.st_size, stt.st_mtime


def parse_line(line):
    """解析表头与星表, 返回 dict (解析失败返回最小信息)"""
    out = {"raw": line[:400]}
    parts = [p.strip() for p in line.split(",")]
    if not parts:
        return out
    head = parts[0].split()
    if len(head) >= 3:
        vals = []
        for tok in head[2:]:
            try:
                vals.append(int(tok))
            except ValueError:
                vals.append(None)
        keys = ["ant", "gps_num", "bg_num", "fix", "fix_flg", "agc", "sat_type", "x1", "x2"]
        for k, v in zip(keys, vals):
            out[k] = v
    sats = []
    for p in parts[1:]:
        t = p.split()
        if len(t) != 5:
            continue
        try:
            prn, state, elev, azim, cno = [int(x) for x in t]
        except ValueError:
            continue
        if prn == 0 and elev == 0 and azim == 0:
            continue
        sats.append([prn, state, elev, azim, cno])
    gps = [s for s in sats if s[0] < 64]
    bds = [s for s in sats if s[0] >= 64]
    out["sats"] = sats
    out["gps_count"] = len(gps)
    out["bds_count"] = len(bds)
    out["sat_count"] = len(sats)
    cnos = [s[4] for s in sats if s[4] > 0]
    out["cno_avg"] = round(sum(cnos) / float(len(cnos)), 1) if cnos else 0
    out["cno_max"] = max(cnos) if cnos else 0
    return out



GNSS_API = "http://127.0.0.1:8068/board/gnss_drv_stat_get?ulRcvBabyId=1"


def read_live_8068():
    """直读宿主 BspHttpd 8068 实时 GNSS 接收机状态（零 stdio 落盘延迟）。"""
    try:
        raw = urllib2.urlopen(GNSS_API, timeout=2).read()
    except Exception:
        return None
    if len(raw) < 260:
        return None
    st_word = struct.unpack("<I", raw[:4])[0]
    if st_word != 0:
        return None
    body = raw[4:]
    ant = ord(body[202])
    sat_type = ord(body[205])
    fix = ord(body[238])
    sats = []
    off = 248
    while off + 7 <= len(body):
        state, prn, elev, azim, cno = struct.unpack("<BBHHB", body[off:off + 7])
        if prn == 0 and state == 0 and elev == 0 and azim == 0 and cno == 0:
            break
        if prn > 0:
            sats.append([prn, state, elev, azim, cno])
        off += 7
    if not sats:
        return None
    gps = [s for s in sats if 1 <= s[0] <= 32]
    bds = [s for s in sats if (33 <= s[0] <= 64) or (159 <= s[0] <= 163)]
    qzss = [s for s in sats if 193 <= s[0] <= 197]
    used = [s for s in sats if s[1] == 2]
    cnos = [s[4] for s in sats if s[4] > 0]
    return {
        "source": "8068-live",
        "ant": ant,
        "sat_type": sat_type,
        "fix": fix if fix > 0 else None,
        "sats": sats,
        "sat_count": len(sats),
        "used_count": len(used),
        "gps_count": len(gps),
        "bds_count": len(bds),
        "qzss_count": len(qzss),
        "cno_avg": round(sum(cnos) / float(len(cnos)), 1) if cnos else 0,
        "cno_max": max(cnos) if cnos else 0,
    }


def write_status(st, line_epoch, now):
    """原子写状态 JSON (容器内 LuCI 读 /data/run/gnss.json)"""
    d = os.path.dirname(OUT_JSON)
    if not os.path.isdir(d):
        try:
            os.makedirs(d)
        except OSError as e:
            if e.errno != errno.EEXIST:
                return
    tmp = OUT_JSON + ".tmp"
    st["sys_epoch"] = int(now)
    st["sys_utc"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now))
    st["sys_cst"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    if line_epoch:
        st["line_utc"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(line_epoch))
        st["line_cst"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(line_epoch))
        st["age"] = int(now - line_epoch)
    try:
        with open(tmp, "w") as f:
            f.write(to_json(st))
        os.rename(tmp, OUT_JSON)
    except Exception:
        pass


def to_json(o):
    """极简 JSON 序列化 (设备无 json 模块的旧 python2 环境也安全)"""
    if isinstance(o, dict):
        return "{" + ",".join('"%s":%s' % (k, to_json(v)) for k, v in o.items()) + "}"
    if isinstance(o, (list, tuple)):
        return "[" + ",".join(to_json(v) for v in o) + "]"
    if isinstance(o, bool):
        return "true" if o else "false"
    if isinstance(o, _INT):
        return str(o)
    if isinstance(o, float):
        return ("%.3f" % o).rstrip("0").rstrip(".")
    if o is None:
        return "null"
    s = str(o).replace("\\", "\\\\").replace('"', '\\"')
    s = s.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return '"%s"' % s


def verdict(epoch, now, size, mtime, prev_size):
    """判断新出现的行能否作为步进依据; 返回 (是否可步进, 原因)"""
    if epoch is None:
        return False, "无可用行"
    if prev_size is not None and size is not None and (size - prev_size) > LINE_MAX:
        return False, "批量落盘 %d B" % (size - prev_size)
    if mtime is not None and (mtime - epoch) > FRESH_GAP:
        return False, "缓冲滞后 %.1f s" % (mtime - epoch)
    age = now - epoch
    if age > MAX_AGE:
        return False, "行陈旧 %d s" % int(age)
    if epoch < 1600000000 or abs(epoch - now) > STEP_MAX:
        return False, "行时间异常"
    return True, ""


def main():
    if os.path.exists(PIDFILE):
        try:
            old = int(open(PIDFILE).read().strip())
            os.kill(old, 0)
            print("已有实例 pid=%d, 退出" % old)
            return 0
        except Exception:
            pass
    open(PIDFILE, "w").write(str(os.getpid()))

    ap = allow_step_path()
    log("gnss-sync 启动 pid=%d 步进=%s" % (os.getpid(), ap if ap else "禁用(默认)"))

    # 启动时把现有末行当作基线: 它可能是几分钟前写的, 拿它校正会算错
    seen, _, prev_size, _ = read_tail()
    status = {"online": False, "sync_count": 0,
              "step_mode": "enabled" if ap else "readonly",
              "allow_step": ap or ""}
    last_sync = None

    # 开机对表: 本机 RTC 停在 2021 年, 每次重启系统时钟固定落后约 165 s。
    # 交给 bootclock.sh 用 HTTP Date 求交, 后台重试直到容器就绪。
    try:
        devnull = open(os.devnull, "w")
        subprocess.Popen(["/bin/sh", BOOTCLOCK], stdin=devnull,
                         stdout=devnull, stderr=subprocess.STDOUT)
        log("已拉起 bootclock.sh 做开机对表")
    except Exception as e:
        log("bootclock.sh 拉起失败: %s" % e)

    while True:
        now = time.time()
        epoch, line, size, mtime = read_tail()
        if epoch and line != seen:
            seen = line
            st = parse_line(line)
            st["measured_offset"] = round(epoch - now, 2)
            ok, why = verdict(epoch, now, size, mtime, prev_size)
            ap = allow_step_path()
            status["step_mode"] = "enabled" if ap else "readonly"
            status["allow_step"] = ap or ""

            if not ok:
                log("跳过校正: %s (offset=%.2f s)" % (why, epoch - now))
            elif not ap:
                log("只读模式, 偏差 %.2f s 不校正 (如需步进请创建 %s)"
                    % (epoch - now, ALLOW_STEP[0]))
            elif abs(epoch - now) >= STEP_MIN:
                delta = (epoch - now) + HALF
                try:
                    set_system_time(now + delta)
                    last_sync = time.strftime("%Y-%m-%d %H:%M:%S",
                                              time.localtime(now + delta))
                    status["sync_count"] = status.get("sync_count", 0) + 1
                    status["last_sync_delta"] = round(delta, 2)
                    log("校正 %.2f s (行 %s)" % (delta, time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.gmtime(epoch))))
                except OSError as e:
                    log("settimeofday 失败: %s" % e)
            else:
                log("偏差 %.2f s 在容差内, 不动时钟" % (epoch - now))
            status.update(st)
            status["last_sync"] = last_sync
        if size is not None:
            prev_size = size

        live = read_live_8068()
        now2 = time.time()
        if live:
            if live.get("fix") is None and status.get("fix"):
                live["fix"] = status.get("fix")
            status.update(live)
            status["online"] = True
            status["measured_offset"] = 0.0
            write_status(status, int(now2), now2)
        elif epoch:
            status["source"] = "log"
            status["online"] = (now - epoch) < 900
            write_status(status, epoch, now2)
        else:
            status["source"] = "none"
            status["online"] = False
            write_status(status, None, now2)
        time.sleep(POLL)


if __name__ == "__main__":
    sys.exit(main())
