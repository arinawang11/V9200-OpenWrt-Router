#!/usr/bin/python2
# -*- coding: utf-8 -*-
"""ptpgm.py —— V9200 IEEE 1588v2 PTP Grandmaster 宿主守护

原理:
  HWM.EXE 用板载 u-blox M8 GNSS + OCXO + Si5381/AD9516 硬件驯服 /dev/ptp0 (TAI)，
  ptp2sys.py 将宿主 CLOCK_REALTIME/CLOCK_TAI 锁相至 /dev/ptp0 亚微秒级。
  本守护以 preexec_fn setns() 将 linuxptp ptp4l 拉入 openwrt 容器网络命名空间，
  在 br-lan（覆盖全部 ETH1-ETH4 LAN 口）上以只读 free_running + serverOnly + nullf
  模式提供 IEEE 1588v2 UDPv4 E2E Grandmaster（绝对不写入 /dev/ptp0 频偏，
  避免与 HWM.EXE 争抢锁相环），并通过 UDS pmc 根据 HWM 8068 /board/clk/state
  动态切换 clockClass（GNSS 锁相=6 / OCXO Holdover=7 / 未锁=248）。
"""
import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib2

DATA = os.environ.get("DATA", "/var/lib/docker/volumes/openwrt-data/_data")
CONTAINER = os.environ.get("OPENWRT_CONTAINER", "openwrt")
PTP4L_BIN = os.path.join(DATA, "bin/ptp4l")
PMC_BIN = os.path.join(DATA, "bin/pmc")
PTP4L_CFG = os.path.join(DATA, "etc/ptp4l.conf")
STAT_FILE = os.path.join(DATA, "run/ptpgm.json")
LOG_FILE = os.path.join(DATA, "logs/ptpgm.log")
PID_FILE = "/var/run/ptpgm.pid"
UDS_ADDR = "/var/run/ptp4l"
UDS_RO = "/var/run/ptp4lro"
TAI_OFFSET = 37
INTERVAL = 10.0
CLONE_NEWNET = 0x40000000

libc = ctypes.CDLL("libc.so.6", use_errno=True)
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
        if os.path.getsize(LOG_FILE) > 250000:
            lines = open(LOG_FILE).readlines()[-800:]
            with open(LOG_FILE + ".new", "w") as f:
                f.writelines(lines)
            os.rename(LOG_FILE + ".new", LOG_FILE)
    except Exception:
        pass


def write_stat(st):
    try:
        d = os.path.dirname(STAT_FILE)
        if not os.path.isdir(d):
            os.makedirs(d)
        tmp = STAT_FILE + ".new"
        with open(tmp, "w") as f:
            json.dump(st, f, sort_keys=True)
        os.rename(tmp, STAT_FILE)
    except Exception:
        pass


def get_container_netns():
    """返回 (pid, netns_inode) 或 (None, None)。"""
    try:
        out = subprocess.check_output(
            ["docker", "inspect", "-f", "{{.State.Pid}}", CONTAINER],
            stderr=open(os.devnull, "w"),
        ).strip()
        pid = int(out)
        if pid <= 0:
            return None, None
        ns_path = "/proc/%d/ns/net" % pid
        ino = os.stat(ns_path).st_ino
        return pid, ino
    except Exception:
        return None, None


def get_clk_state():
    """读取 HWM 8068 /board/clk/state: 3=GNSS+OCXO LOCKED, 2=OCXO HOLDOVER, 其他=未锁。"""
    try:
        d = urllib2.urlopen("http://127.0.0.1:8068/board/clk/state", timeout=2).read()
        if len(d) >= 6:
            return ord(d[5])
    except Exception:
        pass
    return -1


def quality_for_state(clk_st):
    """按 IEEE 1588-2008/2019 映射 clockClass / clockAccuracy / traceable / timeSource。"""
    if clk_st == 3:
        # GNSS + OCXO 锁相: Primary Reference (Class 6), Accuracy <= 10 us (0x25), GPS (0x20)
        return 6, "0x25", 1, 1, "0x20", "GNSS+OCXO"
    if clk_st == 2:
        # OCXO Holdover: Class 7, Accuracy <= 25 us (0x26), GPS (0x20)
        return 7, "0x26", 1, 1, "0x20", "OCXO Holdover"
    # 未锁相降级: Default (Class 248), Unknown (0xfe), Internal Osc (0xa0)
    return 248, "0xfe", 0, 0, "0xa0", "Freerun"


def apply_gm_settings(clk_st):
    cls, acc, t_tr, f_tr, tsrc, _ = quality_for_state(clk_st)
    cmd = (
        "SET GRANDMASTER_SETTINGS_NP "
        "clockClass %d clockAccuracy %s offsetScaledLogVariance 0xffff "
        "currentUtcOffset %d leap61 0 leap59 0 currentUtcOffsetValid 1 "
        "ptpTimescale 1 timeTraceable %d frequencyTraceable %d timeSource %s"
        % (cls, acc, TAI_OFFSET, t_tr, f_tr, tsrc)
    )
    try:
        p = subprocess.Popen(
            [PMC_BIN, "-u", "-b", "0", "-s", UDS_ADDR, cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        out, _ = p.communicate()
        return p.returncode == 0, out
    except Exception as e:
        return False, str(e)


def query_gm_id():
    try:
        p = subprocess.Popen(
            [PMC_BIN, "-u", "-b", "0", "-s", UDS_ADDR, "GET DEFAULT_DATA_SET"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        out, _ = p.communicate()
        m_id = re.search(r"clockIdentity\s+([0-9a-fA-F.]+)", out)
        m_dom = re.search(r"domainNumber\s+(\d+)", out)
        return (m_id.group(1) if m_id else ""), (int(m_dom.group(1)) if m_dom else 0)
    except Exception:
        return "", 0


def launch_ptp4l(cpid):
    ns_path = "/proc/%d/ns/net" % cpid
    ns_fd = os.open(ns_path, os.O_RDONLY)

    def _enter():
        rc = libc.setns(ns_fd, CLONE_NEWNET)
        os.close(ns_fd)
        if rc != 0:
            os._exit(127)

    for sock in (UDS_ADDR, UDS_RO):
        try:
            if os.path.exists(sock):
                os.unlink(sock)
        except Exception:
            pass

    env = os.environ.copy()
    env["PTP4L_ALLOW_BRIDGE_SW"] = "1"
    env["PTP4L_SW_TAI_OFFSET"] = str(TAI_OFFSET)

    log_fd = open(LOG_FILE, "a")
    try:
        proc = subprocess.Popen(
            [PTP4L_BIN, "-f", PTP4L_CFG, "-m"],
            env=env,
            preexec_fn=_enter,
            stdout=log_fd,
            stderr=subprocess.STDOUT,
            close_fds=False,
        )
    finally:
        os.close(ns_fd)
        log_fd.close()
    return proc


def stop_proc(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            for _ in range(20):
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    except Exception:
        pass


def main():
    # Single-instance pidfile
    try:
        if os.path.exists(PID_FILE):
            old = int(open(PID_FILE).read().strip())
            if old != os.getpid() and os.path.exists("/proc/%d" % old):
                if "ptpgm.py" in open("/proc/%d/cmdline" % old).read():
                    return 0
    except Exception:
        pass
    with open(PID_FILE, "w") as f:
        f.write("%d\n" % os.getpid())

    log("ptpgm 启动 (pid=%d, cfg=%s)" % (os.getpid(), PTP4L_CFG))
    proc = None
    cur_ino = None
    last_clk_st = None
    gm_id = ""
    domain = 0

    try:
        while RUNNING:
            cpid, ino = get_container_netns()
            clk_st = get_clk_state()

            if not cpid or not os.path.isfile(PTP4L_CFG) or not os.path.isfile(PTP4L_BIN):
                stop_proc(proc)
                proc = None
                cur_ino = None
                last_clk_st = None
                write_stat({
                    "ts": int(time.time()),
                    "running": False,
                    "clk_state": clk_st,
                    "error": "container or ptp4l missing",
                })
                time.sleep(INTERVAL)
                continue

            # 容器重建或 ptp4l 异常退出时自动拉起
            if proc is None or proc.poll() is not None or ino != cur_ino:
                if proc is not None:
                    log("检测到容器 netns 变化或 ptp4l 退出，重启 ptp4l (ino %s -> %s)" % (cur_ino, ino))
                    stop_proc(proc)
                proc = launch_ptp4l(cpid)
                cur_ino = ino
                last_clk_st = None
                gm_id = ""
                log("ptp4l 已拉起 (pid=%d, netns=%s)" % (proc.pid, ino))
                # 等待 UDS 就绪（最多 5s）
                for _ in range(25):
                    if os.path.exists(UDS_ADDR) or proc.poll() is not None:
                        break
                    time.sleep(0.2)

            if proc.poll() is None:
                if clk_st != last_clk_st:
                    ok, out = apply_gm_settings(clk_st)
                    cls, acc, t_tr, f_tr, tsrc, label = quality_for_state(clk_st)
                    if ok:
                        last_clk_st = clk_st
                        log("GM 质量更新: clk_state=%d (%s) -> Class=%d Acc=%s Traceable=%d"
                            % (clk_st, label, cls, acc, t_tr))
                    else:
                        log("pmc 更新 GM 质量失败: %s" % out.strip().replace("\n", " "))
                if not gm_id:
                    gm_id, domain = query_gm_id()

                cls, acc, t_tr, f_tr, tsrc, label = quality_for_state(clk_st)
                write_stat({
                    "ts": int(time.time()),
                    "running": True,
                    "pid": proc.pid,
                    "gm_id": gm_id,
                    "domain": domain,
                    "iface": "br-lan",
                    "transport": "UDPv4 E2E",
                    "mcast": "224.0.1.129",
                    "clk_state": clk_st,
                    "state_label": label,
                    "clock_class": cls,
                    "clock_accuracy": acc,
                    "time_source": tsrc,
                    "traceable": bool(t_tr),
                    "utc_offset": TAI_OFFSET,
                })
            else:
                write_stat({"ts": int(time.time()), "running": False, "clk_state": clk_st})

            time.sleep(INTERVAL)
    finally:
        stop_proc(proc)
        write_stat({"ts": int(time.time()), "running": False})
        try:
            if os.path.exists(PID_FILE) and open(PID_FILE).read().strip() == str(os.getpid()):
                os.unlink(PID_FILE)
        except Exception:
            pass
        log("ptpgm 退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
