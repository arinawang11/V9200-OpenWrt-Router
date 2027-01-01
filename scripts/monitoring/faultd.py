#!/usr/bin/python2
# -*- coding: utf-8 -*-
"""faultd —— V9200 故障检测 / 广播守护（宿主 python2，单进程）

采集:
  快循环 5s : docker 容器、WAN 线缆 carrier、核心服务、上游网关、外网、
              natd 守护进程
  慢循环 60s: Core Switch (Dell OS6) telnet（只读）—— 上联端口链路、STP 状态、
              环网 / err-disable / BPDU 日志
  慢循环 60s: 面板口 ETH3/ETH4（ushell 只读）—— 链路状态、是否接入网桥

落地:
  $DATA/run/faults.json    -> /api/faults -> 网页顶部故障条
  $DATA/etc/fault-banner   -> dropbear -b  -> ssh 192.168.10.1 登录 banner
  UDP 192.168.10.255:514    -> 局域网 syslog 广播（状态变化时）

故障模拟: $DATA/run/faults.sim 每行 "code|until_epoch"，由 faultctl 写入。
"""
import calendar
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback

try:
    TEXT = unicode          # py2
except NameError:           # pragma: no cover  (py3 语法检查用)
    TEXT = str

DATA = "/var/lib/docker/volumes/openwrt-data/_data"
RUN = DATA + "/run"
LOGDIR = DATA + "/logs"
FAULTS_JSON = RUN + "/faults.json"
BANNER = DATA + "/etc/fault-banner"
SIM = RUN + "/faults.sim"
PIDF = RUN + "/faultd.pid"
FAULTLOG = LOGDIR + "/faults.log"
# LPM 自救保活：每 10 分钟 POST 三条，成功才重置 isle 阈值（12h）；
# 失败时只写日志，没有任何告警 —— 设备会静默倒计时到自重启。
KEEPALIVE_PID = "/var/run/lpm_keepalive.pid"
KEEPALIVE_LOG = "/mnt/flash/litedata/lpm_keepalive.log"
# watchdog 每天核对两份 flash 备份后写此文件：空=一致，非空=有差异
BACKUP_DRIFT = "/mnt/flash/autotest/backup-drift.txt"

CONTAINER = "openwrt"
# 面板 100G 口：丝印 -> lgport -> netdev。block 号与 netdev MAC 末字节互证
# （ETH3 (0,0,7) -> eth7 MAC ...0x18 = 0x11+7；ETH4 (0,0,0) -> eth100 ...0x11）。
PANEL_PORTS = [("ETH3", 30, "eth7"), ("ETH4", 40, "eth100")]
# /sys/class/net 按**挂载时的 netns** 过滤，而 nsenter --net 不换 mount ns，
# 所以 readlink 会读到错误视图；必须用 netlink（ip link show）判断 master。
PANEL_SCRIPT = r'''
for D in eth7 eth100; do
  L=$(ip -o link show dev $D 2>/dev/null)
  if [ -n "$L" ]; then P=1; else P=0; fi
  M=$(echo "$L" | sed -n "s/.* master \([^ ]*\).*/\1/p")
  echo "DEV_$D=$P|$M"
done
'''
SW_HOST = os.environ.get("SWITCH_HOST", "192.168.10.2")
SW_PORT = int(os.environ.get("SWITCH_PORT", "23"))
SW_UPLINK = os.environ.get("SWITCH_UPLINK", "Te1/0/1")
SW_CRED = DATA + "/etc/switch.cred"   # 2 lines (user / password, chmod 600); optional


def _load_switch_cred():
    try:
        lines = [l.strip() for l in open(SW_CRED).read().splitlines() if l.strip()]
        if len(lines) >= 2:
            return lines[0], lines[1]
    except Exception:
        pass
    return None, None

FAST = 5
SW_EVERY = 60
BANNER_EVERY = 15
REMIND = 300          # 故障未恢复时每 5 分钟重复广播一次
BROADCAST = ("192.168.10.255", 514)

SEV_ORDER = {"critical": 0, "warning": 1, "info": 2}
SEV_TEXT = {"critical": "严重", "warning": "警告", "info": "提示"}

SIM_FAULTS = {
    "auth":   ("critical", "上游外网不可达（模拟）"),
    "cable":  ("critical", "WAN 线缆断开（模拟）"),
    "loop":   ("warning",  "交换机检测到环网 / STP 拓扑变更（模拟）"),
    "swdown": ("warning",  "交换机管理面不可达（模拟）"),
    "svc":    ("critical", "核心服务缺失（模拟）"),
}


def log(msg):
    try:
        with open(FAULTLOG, "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def sh(cmd, timeout=20):
    """返回 (rc, stdout)。绝不抛异常。"""
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT)
        out, _ = p.communicate()
        return p.returncode, out or ""
    except Exception as e:
        return 127, str(e)


def cfg_get(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return ""


def pid_alive(pidfile):
    pid = cfg_get(pidfile)
    if not pid.isdigit():
        return None
    try:
        os.kill(int(pid), 0)
        return int(pid)
    except Exception:
        return None


def probe_keepalive():
    """返回 (ok, msg)。判据：进程在 + 日志 30 分钟内更新 + 最近一轮 isleRescueTime 返回 201。
    isle 重置失败时其它两条即使成功也无用，计时器照样会走到阈值。"""
    if pid_alive(KEEPALIVE_PID) is None:
        return False, "LPM 保活进程未运行（自救援倒计时未被重置）"
    try:
        age = time.time() - os.stat(KEEPALIVE_LOG).st_mtime
        if age > 1800:
            return False, "LPM 保活日志 %d 分钟未更新" % int(age / 60)
        with open(KEEPALIVE_LOG) as f:
            tail = f.read()[-2000:].splitlines()
    except Exception as e:
        return False, "LPM 保活日志不可读：%s" % e
    isle = None
    for line in tail[-9:]:
        if "isleRescueTime" in line:
            isle = line
    if isle is None or "201" not in isle:
        return False, "LPM isle 自救计时未重置（最近一轮失败）"
    return True, ""


def write_atomic(path, text):
    tmp = path + ".tmp"
    if isinstance(text, TEXT) and not isinstance(text, str):
        text = text.encode("utf-8")
    try:
        with open(tmp, "w") as f:
            f.write(text)
        os.rename(tmp, path)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 容器探测
CONTAINER_SCRIPT = r'''
echo "CARRIER=$(cat /sys/class/net/eth16/carrier 2>/dev/null)"
# 2026-11-04: WAN 已从 eth16.16(VLAN16) 迁到 macvlan wan100。
# 旧判据探的是已被 nat-up.sh 主动删除的 eth16.16, 于是每轮都判"未就绪",
# 网页顶栏/ssh banner/UDP 广播长期带一条假告警, 把真故障淹没。
echo "VOPER=$(cat /sys/class/net/wan100/operstate 2>/dev/null)"
echo "VADDR=$(ip -4 addr show dev wan100 2>/dev/null | grep -c 'inet ')"
echo "SVC=$(for s in uhttpd dnsmasq ntpd dropbear; do pidof $s >/dev/null 2>&1 || printf '%s ' $s; done)"
if ping -c1 -W1 203.0.113.1 >/dev/null 2>&1; then echo GW=1; else echo GW=0; fi
if ping -c1 -W2 223.5.5.5 >/dev/null 2>&1; then echo INET=1; else echo INET=0; fi
'''


def probe_container():
    """返回 dict；容器不可用时返回 {}。"""
    rc, out = sh(["docker", "exec", CONTAINER, "sh", "-c", CONTAINER_SCRIPT],
                 timeout=15)
    if rc != 0:
        return {}
    d = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d


def container_running():
    rc, out = sh(["docker", "inspect", "-f", "{{.State.Running}}", CONTAINER],
                 timeout=10)
    return rc == 0 and out.strip() == "true"


# ---------------------------------------------------------------- 交换机
IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240


def _telnet_clean(data):
    out = []
    i, n = 0, len(data)
    while i < n:
        b = ord(data[i])
        if b == IAC and i + 1 < n:
            c = ord(data[i + 1])
            if c in (DO, DONT, WILL, WONT):
                i += 3
            elif c == IAC:
                out.append(data[i])
                i += 2
            elif c == SB:
                j = data.find(chr(IAC) + chr(SE), i)
                i = (j + 2) if j >= 0 else n
            else:
                i += 2
            continue
        out.append(data[i])
        i += 1
    return "".join(out)


class Switch(object):
    def __init__(self, timeout=6):
        self.s = socket.create_connection((SW_HOST, SW_PORT), timeout)
        self.s.settimeout(0.4)
        self.buf = ""
        try:
            self.s.sendall(chr(IAC) + chr(WILL) + chr(1) +
                           chr(IAC) + chr(WILL) + chr(3))
        except Exception:
            pass

    def read_until(self, token, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if token in self.buf:
                self.buf = ""
                return True
            try:
                d = self.s.recv(4096)
            except socket.timeout:
                continue
            except Exception:
                return False
            if not d:
                return False
            self.buf += _telnet_clean(d)
        ok = token in self.buf
        self.buf = ""
        return ok

    def send(self, line):
        self.s.sendall(line + "\r\n")

    def run(self, cmd, wait=1.0, total=15):
        self.buf = ""
        self.send(cmd)
        end = time.time() + total
        last = time.time()
        while time.time() < end:
            try:
                d = self.s.recv(8192)
            except socket.timeout:
                if time.time() - last > wait:
                    break
                continue
            except Exception:
                break
            if not d:
                break
            last = time.time()
            self.buf += _telnet_clean(d)
        out, self.buf = self.buf, ""
        return out

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


RE_INTF = re.compile(r"^(Gi1/0/\d+|Te1/0/\d+|Po\d+)\s+(.*)$")
RE_STP = re.compile(r"^(Gi1/0/\d+|Te1/0/\d+|Po\d+)\s+\S+\s+\S+\s+\S+\s+"
                    r"(\w+)\s+(\w+)")
LOOP_WORDS = ("err-disable", "ERR-DISABLE", "BPDU", "Loop", "LOOP",
              "loopback", "duplicate", "ROOT GUARD", "root-guard")


def _sw_time(line):
    """'<189>Nov  1 15:43:14 ...' -> epoch (交换机时钟按 UTC)。"""
    m = re.search(r"([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d\d):(\d\d):(\d\d)", line)
    if not m:
        return 0
    try:
        mon = time.strptime(m.group(1), "%b").tm_mon
        t = (time.gmtime().tm_year, mon, int(m.group(2)),
             int(m.group(3)), int(m.group(4)), int(m.group(5)), 0, 0, 0)
        return calendar.timegm(t)
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# STP 拓扑变更：只认交换机自己的累计计数。
# show logging 里的 "transitioned from" 每次链路恢复会连打三条
# (Blocking -> Learning -> Forwarding)，把它当拓扑变更必然误报
# (2026-11-10 报出 39/41 次"疑似环路"，而交换机计数一直是 0)。
# ---------------------------------------------------------------------------
RE_ANY_PORT = re.compile(r"(Gi1/0/\d+|Te1/0/\d+|Po\d+)")
_TOPO_HIST = []          # [(ts, 交换机累计拓扑变更次数)]


def _parse_topology(dtail):
    """'Number of topology changes: 0 Last Change Occurred: 2d10h28m9s ago'
    -> (累计次数, "2d10h28m9s")；解析不到返回 (None, None)。"""
    total = age = None
    m = re.search(r"Number of topology changes:\s*(\d+)", dtail)
    if m:
        total = int(m.group(1))
    m = re.search(r"Last Change Occurred:\s*(\S+)", dtail)
    if m:
        age = m.group(1)
    return total, age


def _topo_delta(total, now):
    """最近 10 分钟的真实拓扑变更次数 = 累计计数的时间差分。"""
    if total is None:
        return 0
    if _TOPO_HIST and total < _TOPO_HIST[-1][1]:
        del _TOPO_HIST[:]                   # 计数归零 => 交换机重启过
    _TOPO_HIST.append((now, total))
    cutoff = now - 600
    base = _TOPO_HIST[0][1]
    for ts, n in _TOPO_HIST:                # 取窗口外最新的样本作基线
        if ts >= cutoff:
            break
        base = n
    while len(_TOPO_HIST) > 1 and _TOPO_HIST[1][0] < now - 1200:
        _TOPO_HIST.pop(0)
    return total - base


_SESS = {"sw": None}


def _switch_login():
    """建立并登录一条 telnet 会话（含 enable）。失败抛异常。"""
    sw_user, sw_pass = _load_switch_cred()
    if not sw_user or not sw_pass:
        return None
    sw = Switch()
    sw.buf = ""
    # 逐段等待提示符, 不能用固定 sleep: 少了会串行错位
    if not sw.read_until("User:", 10):
        raise IOError("no user prompt")
    sw.send(sw_user)
    if not sw.read_until("Password:", 8):
        raise IOError("no password prompt")
    sw.send(sw_pass)
    if not sw.read_until("console>", 10):
        raise IOError("login failed")
    sw.send("enable")
    sw.read_until("Password:", 8)
    sw.send(sw_pass)
    if not sw.read_until("console#", 10):
        raise IOError("enable failed")
    sw.run("terminal length 0")
    return sw


def _switch_drop():
    sw = _SESS.get("sw")
    _SESS["sw"] = None
    if sw is not None:
        try:
            sw.close()
        except Exception:
            pass


def probe_switch():
    """返回 dict；不可达返回 {"reachable": False}。

    2026-11-04: 改为**复用一条常驻会话**。原来是每次巡检都新建 telnet 会话
    （登录 + enable + 登出），交换机侧每 60s 留下 4 条审计记录；实测缓冲环里
    540 条记录 53 分钟就被这类噪声洗完，真正要留的 Link Up/Down、STP 变更全被
    冲掉 —— 而本函数恰恰要靠 `show logging` 数这 10 分钟内的链路事件。
    复用后只在会话失效时重连（交换机重启、半开连接、输出为空）。
    """
    try:
        sw = _SESS.get("sw")
        if sw is None:
            sw = _switch_login()
            if sw is None:
                return {"reachable": False, "disabled": True}
            _SESS["sw"] = sw

        intf = sw.run("show interfaces status", total=25)
        stp = sw.run("show spanning-tree", total=25)
        logtxt = sw.run("show logging", total=25)
        # 交换机自维护的 STP 变更计数（权威），用于替代数日志
        dtail = sw.run("show spanning-tree detail | include Number", total=25)
        # 会话"假活"（TCP 在、交换机侧已死）时三条命令全返回空且不报错，
        # 会把 uplink_state 报成 None。用两条必有多行输出的 show 做正判据。
        if not intf.strip() or not stp.strip():
            raise IOError("session output empty")

        res = {"reachable": True, "uplink_state": None, "stp": None,
               "loop_events": [], "link_events": 0, "topo_events": 0,
               "flaps": {}, "uplink_flaps": 0,
               "topo_total": None, "topo_age": None}
        for line in intf.splitlines():
            m = RE_INTF.match(line)
            if not m or m.group(1) != SW_UPLINK:
                continue
            for t in m.group(2).split()[:8]:
                if t in ("Up", "Down", "Not Present"):
                    res["uplink_state"] = t
                    break
        for line in stp.splitlines():
            m = RE_STP.match(line)
            if m and m.group(1) == SW_UPLINK:
                res["stp"] = m.group(2)

        now = time.time()
        flaps = {}
        for line in logtxt.splitlines():
            # 链路翻转按端口分别统计（原来只看 SW_UPLINK 一个口，
            # Gi1/0/10 这类接入口的抖动完全看不见）
            if "Link Up" in line or "Link Down" in line:
                m = RE_ANY_PORT.search(line)
                ts = _sw_time(line)
                if m and ts and now - ts < 600:
                    p = m.group(1)
                    flaps[p] = flaps.get(p, 0) + 1
            for w in LOOP_WORDS:
                if w in line:
                    ts = _sw_time(line)
                    if ts and now - ts < 1800:
                        res["loop_events"].append(line.strip()[-160:])
                    break
        res["flaps"] = flaps
        res["link_events"] = sum(flaps.values())
        res["uplink_flaps"] = flaps.get(SW_UPLINK, 0)
        total, age = _parse_topology(dtail)
        res["topo_total"] = total
        res["topo_age"] = age
        res["topo_events"] = _topo_delta(total, now)
        return res
    except Exception as e:
        _switch_drop()
        log("交换机巡检失败，会话已关闭: %s" % e)
        return {"reachable": False, "error": str(e)}


def probe_panel():
    """只读探测面板 100G 口，返回 {"link": {dev: True/False/None},
    "master": {dev: "br-lan" 或 ""}}。

    链路状态的权威来源是芯片 `esw_port_linkstatus_get`（`esw_port_show`
    在本固件上有已知缺陷：常返回 page0/page3 same, error! 且只打一行）。
    netdev 是否已桥接要在**容器 netns** 里读，因为这两个口目前挂在宿主，
    将来若移入容器，宿主的 /sys/class/net 就看不到了。
    """
    res = {"link": {}, "master": {}}
    rc, out = sh(["docker", "inspect", "-f", "{{.State.Pid}}", CONTAINER],
                 timeout=10)
    cpid = out.strip() if rc == 0 else ""

    def _masters(prefix):
        rc, o = sh(prefix + ["sh", "-c", PANEL_SCRIPT], timeout=8)
        m = {}
        if rc == 0:
            for line in o.splitlines():
                if not (line.startswith("DEV_") and "=" in line):
                    continue
                k, v = line[4:].split("=", 1)
                present, _, master = v.partition("|")
                if present.strip() == "1":
                    m[k.strip()] = master.strip()
        return m

    # 容器 netns 优先（这些口最终要移进去），宿主兜底（目前在此）
    found = {}
    if cpid.isdigit() and cpid != "0":
        # BusyBox nsenter 会把 sh 的 -c 当自己的选项，必须用 -- 终止解析
        found.update(_masters(["nsenter", "--net=/proc/%s/ns/net" % cpid, "--"]))
    for k, v in _masters([]).items():
        found.setdefault(k, v)
    res["master"] = found

    rc, out = sh(["pidof", "HWM.EXE"], timeout=5)
    hwm = out.split()[0] if rc == 0 and out.strip() else ""
    if not hwm or not os.path.exists(DATA + "/bin/ushell_client.py"):
        for _n, _lg, dev in PANEL_PORTS:
            res["link"][dev] = None
        return res

    args = ["timeout", "-t", "25", "python2",
            DATA + "/bin/ushell_client.py", hwm, "print_fifo", "debug"]
    args += ["esw_port_linkstatus_get %d" % lg for _n, lg, _d in PANEL_PORTS]
    args += ["not_debug", "not_print_fifo"]
    rc, out = sh(args, timeout=30)
    for _n, lg, dev in PANEL_PORTS:
        m = re.search(r"esw_port_linkstatus_get\s+%d\b.*?value\s*=\s*(\d+)"
                      % lg, out, re.S)
        res["link"][dev] = (m.group(1) == "1") if m else None
    return res


class SwitchPoller(threading.Thread):
    """交换机 telnet 巡检很慢（登录 ~10s + 3 条 show），放到独立线程，
    主循环的 5s 节奏与 webpage/banner 刷新不能被它拖住。"""

    def __init__(self):
        threading.Thread.__init__(self)
        self.daemon = True
        self._lock = threading.Lock()
        self._result = {"reachable": None}
        self._stop = False

    def run(self):
        while not self._stop:
            r = probe_switch()
            with self._lock:
                self._result = r
            for _ in range(SW_EVERY):
                if self._stop:
                    return
                time.sleep(1)

    def snapshot(self):
        with self._lock:
            return dict(self._result)


class PanelPoller(threading.Thread):
    """ushell 注入一次要 2-3 s，同样不能放在 5s 主循环里。"""

    def __init__(self):
        threading.Thread.__init__(self)
        self.daemon = True
        self._lock = threading.Lock()
        self._result = {"link": {}, "master": {}}
        self._stop = False

    def run(self):
        while not self._stop:
            try:
                r = probe_panel()
            except Exception:
                log("面板口探测异常:\n" + traceback.format_exc())
                r = {"link": {}, "master": {}}
            with self._lock:
                self._result = r
            for _ in range(SW_EVERY):
                if self._stop:
                    return
                time.sleep(1)

    def snapshot(self):
        with self._lock:
            return {"link": dict(self._result.get("link", {})),
                    "master": dict(self._result.get("master", {}))}


# ---------------------------------------------------------------- 故障集合
class Faults(object):
    def __init__(self):
        self.active = {}     # code -> dict(sev, msg, since)
        self.prev = {}
        self.streak = {}     # key -> {"fail": n, "ok": n}
        self.flags = {}      # key -> 已确认异常

    def debounce(self, key, ok, fail_n=3, ok_n=2):
        """延迟判决：连续 fail_n 次失败才报，连续 ok_n 次恢复才清。
        ping 单包丢失在上游网络上很常见，不能直接触发告警。"""
        s = self.streak.setdefault(key, {"fail": 0, "ok": 0})
        if ok:
            s["fail"] = 0
            s["ok"] += 1
        else:
            s["ok"] = 0
            s["fail"] += 1
        cur = self.flags.get(key, False)
        if not cur and s["fail"] >= fail_n:
            cur = True
        elif cur and s["ok"] >= ok_n:
            cur = False
        self.flags[key] = cur
        return cur

    def add(self, code, sev, msg):
        # since 取自上一轮已发布的状态，保证故障持续期间计时不重置
        old = self.prev.get(code)
        since = old["since"] if old and old["sev"] == sev else time.time()
        self.active[code] = {"sev": sev, "msg": msg, "since": since}

    def load_sim(self):
        """合并 $DATA/run/faults.sim（faultctl 写入）。"""
        txt = cfg_get(SIM)
        now = time.time()
        stale = False
        for line in txt.splitlines():
            line = line.strip()
            if not line or "|" not in line:
                continue
            code, until = line.split("|", 1)[:2]
            try:
                until = float(until)
            except ValueError:
                stale = True
                continue
            if until < now:
                stale = True
                continue
            if code in SIM_FAULTS:
                sev, msg = SIM_FAULTS[code]
                self.add("sim_" + code, sev, msg)
        if stale:
            # 过期条目清掉, 避免 sim 故障永久驻留
            keep = []
            for line in txt.splitlines():
                parts = line.strip().split("|")
                if len(parts) >= 2:
                    try:
                        if float(parts[1]) >= now:
                            keep.append(line.strip())
                    except ValueError:
                        pass
            write_atomic(SIM, "\n".join(keep) + ("\n" if keep else ""))


def collect(f):
    """跑一轮采集并填充 f.active。"""
    if not container_running():
        f.add("container", "critical", "Docker 容器 openwrt 未运行")
        return {"container": False}

    c = probe_container()
    if not c:
        f.add("container_exec", "critical", "容器在运行但 docker exec 无响应")
        return {"container": True, "exec": False}

    checks = {"container": True, "exec": True}

    carrier = c.get("CARRIER", "?")
    checks["wan_carrier"] = carrier
    link_bad = f.debounce("wan_link", carrier == "1", fail_n=2, ok_n=2)
    if link_bad and carrier == "0":
        f.add("wan_link", "critical", "WAN 线缆断开：eth16 carrier=0")
    elif link_bad:
        f.add("wan_link", "warning", "WAN 口 eth16 状态未知（carrier=%s）" % carrier)

    vaddr = c.get("VADDR", "0")
    voper = c.get("VOPER", "?")
    # 故障码保持 wan_vlan 不变(去重/恢复逻辑依赖它), 只把探测目标与文案换成 wan100。
    checks["wan100"] = voper
    if carrier == "1" and (vaddr == "0" or voper != "up"):
        f.add("wan_vlan", "warning",
              "WAN 口 wan100 未就绪（oper=%s addr=%s）" % (voper, vaddr))

    svc = c.get("SVC", "").split()
    checks["services_missing"] = svc
    if svc:
        f.add("service", "critical", "核心服务缺失：%s" % " ".join(svc))

    gw = c.get("GW", "0")
    inet = c.get("INET", "0")
    checks["gw"] = gw
    checks["inet"] = inet
    gw_bad = f.debounce("gateway", gw == "1")
    inet_bad = f.debounce("inet", inet == "1")
    if carrier == "1" and gw_bad:
        f.add("gateway", "critical", "上游网关 203.0.113.1 不可达")
    elif carrier == "1" and inet_bad:
        f.add("upstream", "critical",
              "网关可达但外网不可达：请检查上游出口链路")

    ka_ok, ka_msg = probe_keepalive()
    checks["keepalive"] = ka_ok
    if f.debounce("keepalive", ka_ok, fail_n=2, ok_n=2):
        f.add("keepalive", "warning", ka_msg)

    try:
        drift = os.path.getsize(BACKUP_DRIFT)
    except Exception:
        drift = 0
    checks["backup_drift"] = drift
    if drift > 0:
        f.add("backup_drift", "warning",
              "两份 flash 备份内容不一致（见 backup-drift.txt）")

    if not pid_alive(DATA + "/logs/nat.pid"):
        f.add("natd", "critical", "NAT 守护 natd 未运行（LAN 无出口）")
    return checks


TI = DATA + "/ti"
TI_STATUS = TI + "/status.json"
TI_STALE = 120          # 引擎每 10s 刷 status.json，120s 无更新视为停摆
TI_RECENT = 900         # 故障条只统计最近 15 分钟的高危命中
TI_TAIL = 512 * 1024    # 只读 hits 文件尾部，避免每轮全量解析
_TI_CACHE = {"key": None, "rows": []}


def _ti_recent(now):
    """最近 TI_RECENT 秒内的高危命中次数与最后一条（按文件大小缓存解析结果，每轮按 now 过滤 15 分钟窗口）。"""
    path = os.path.join(TI, "hits-%s.jsonl" % time.strftime("%Y%m%d",
                                                            time.localtime(now)))
    try:
        size = os.path.getsize(path)
    except OSError:
        _TI_CACHE.update({"key": None, "rows": []})
        return 0, None
    key = (path, size)
    if _TI_CACHE["key"] != key:
        rows = []
        try:
            with open(path, "rb") as fp:
                if size > TI_TAIL:
                    fp.seek(size - TI_TAIL)
                    fp.readline()          # 丢弃可能被截断的首行
                for line in fp:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    lvl = r.get("level")
                    if lvl != u"高" and lvl != "高":
                        continue
                    rows.append(r)
        except Exception:
            return 0, None
        _TI_CACHE.update({"key": key, "rows": rows})
    cutoff = now - TI_RECENT
    n, last = 0, None
    for r in _TI_CACHE["rows"]:
        if r.get("ts", 0) >= cutoff:
            n += 1
            last = r
    return n, last


def apply_ti(f, checks):
    """威胁情报引擎健康度 + 高危命中（2026-11-13）。只读文件，不写盘。"""
    now = time.time()
    try:
        age = now - os.path.getmtime(TI_STATUS)
    except OSError:
        age = 1e9
    alive = age <= TI_STALE
    checks["ti_engine"] = alive
    if f.debounce("ti_engine", alive, fail_n=3, ok_n=2):
        f.add("ti_engine", "warning",
              "威胁情报引擎停摆（status.json 已 %ds 未更新）" % int(age))

    n, last = _ti_recent(now)
    checks["ti_hits_15m"] = n
    if n and last:
        f.add("ti_hits", "info",
              "威胁情报 15 分钟内高危命中 %d 次，最近 %s -> %s（%s）"
              % (n, last.get("src") or "?",
                 last.get("ioc") or last.get("dst") or "?",
                 last.get("family") or last.get("type") or "?"))

def apply_switch(f, sw, checks):
    if sw.get("reachable") is None:
        return              # 首次巡检尚未完成
    if not sw.get("reachable"):
        f.add("switch", "warning",
              "交换机 192.168.10.2 管理面不可达（telnet）")
        return
    up = sw.get("uplink_state")
    stp = sw.get("stp")
    checks["sw_uplink"] = up
    checks["sw_stp"] = stp
    if up not in ("Up", None):
        f.add("sw_uplink", "critical", "交换机上联 %s 链路 %s" % (SW_UPLINK, up))
    if up == "Up" and stp and stp != "FWD":
        f.add("sw_stp", "warning",
              "%s STP 状态 %s（非转发，可能环形收敛）" % (SW_UPLINK, stp))
    if sw.get("loop_events"):
        f.add("sw_loop", "warning",
              "交换机环网/链路告警：%s" % sw["loop_events"][-1])
    flaps = dict((p, n) for p, n in (sw.get("flaps") or {}).items() if n > 0)
    # 单口 3 次沿用原有口径; 多口各 2 次合计 6 次同样说明线缆/模块不稳
    # (2026-11-10 实测 Gi1/0/10 + Gi1/0/11 + Te1/0/2 一起抖, 单口口径全漏)
    if flaps and (max(flaps.values()) >= 3 or sum(flaps.values()) >= 6):
        bad = sorted(flaps.items(), key=lambda kv: (-kv[1], kv[0]))
        f.add("sw_flap", "warning",
              "链路翻转 10 分钟内 %d 次：%s（光模块/线缆不稳）"
              % (sum(flaps.values()),
                 "、".join("%s×%d" % kv for kv in bad[:4])))
    topo = sw.get("topo_events", 0)
    if topo >= 6:
        f.add("sw_topo", "warning",
              "STP 拓扑变更 10 分钟内 %d 次（交换机自计，疑似环路）" % topo)


def apply_panel(f, panel, checks):
    """面板口 100G：只看"链路已起但没接入任何网桥"这一种状态。
    该状态最可能是 QSFP 直连环回（实测 05:25 插环线即触发），本身无害，
    因为两口 pvid=0、只做 [15:untag] 成员，无标签帧被芯片丢弃；
    但接入 br-lan 前必须先拔线，否则桥内成环。故定级为提示。"""
    links = panel.get("link") or {}
    if not links or all(v is None for v in links.values()):
        return
    masters = panel.get("master") or {}
    checks["panel"] = {}
    for name, lg, dev in PANEL_PORTS:
        up = links.get(dev)
        if up is None:
            continue
        br = masters.get(dev, "")
        checks["panel"][name] = ("up" if up else "down") + \
                                ("/" + br if br else
                                 ("/unbridged" if dev in masters else "/?"))
        if up and dev in masters and not br:
            f.add("panel_%s" % name.lower(), "info",
                  "面板口 %s (lgport%d/%s) 链路已起但未接入网桥"
                  "（直连环回可忽略；接入 br-lan 前须先拔线）"
                  % (name, lg, dev))


# ---------------------------------------------------------------- 输出
def hms(sec):
    sec = int(max(0, sec))
    return "%02d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60)


def render_banner(items, now):
    line = "=" * 62
    out = [line]
    if not items:
        out.append(" V9200 网关：全部检查正常 (%s)" %
                   time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)))
    else:
        out.append(" V9200 故障告警 %d 项  (%s)" %
                   (len(items), time.strftime("%Y-%m-%d %H:%M:%S",
                                              time.localtime(now))))
        for it in items[:8]:
            out.append(" [%s] %s  (%s)" % (SEV_TEXT[it["sev"]], it["msg"],
                                           hms(now - it["since"])))
        if len(items) > 8:
            out.append(" ... 另有 %d 项，见 http://192.168.10.1/" % (len(items) - 8))
    out.append(line)
    return "\n".join(out) + "\n"


# 必须在容器 netns 里发：宿主 eth0 的地址不属于 192.168.10.0/24，
# 192.168.10.255 从宿主发出会被丢弃（实测 LAN 收不到）；容器 br-lan 是
# 192.168.10.1/24，广播能正常出到交换机。
BCAST_CODE = ("import socket,sys\n"
              "s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)\n"
              "s.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1)\n"
              "s.sendto(sys.stdin.read(),%r)\n") % (BROADCAST,)


def container_pid():
    rc, out = sh(["docker", "inspect", "-f", "{{.State.Pid}}", CONTAINER],
                 timeout=10)
    p = out.strip()
    return p if rc == 0 and p.isdigit() and p != "0" else ""


def _send_udp(text):
    pid = container_pid()
    if pid:
        try:
            p = subprocess.Popen(
                ["nsenter", "--net=/proc/%s/ns/net" % pid, "--",
                 "/usr/bin/python2", "-c", BCAST_CODE],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE)
            _o, err = p.communicate(text)
            if p.returncode == 0:
                return True, ""
            log("容器内广播失败: %s" % err.strip())
        except Exception as e:
            log("容器内广播异常: %s" % e)
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(text, BROADCAST)
        sock.close()
        return True, "回落宿主"
    except Exception as e:
        return False, str(e)


def broadcast(items, now, reason):
    if not items:
        return
    top = items[0]
    text = "V9200[%s] %d 项故障: %s" % (
        SEV_TEXT[top["sev"]], len(items),
        " | ".join(i["msg"] for i in items[:4]))
    ok, note = _send_udp(text)
    log("广播(%s%s%s): %s" % (reason, "" if ok else "/失败",
                             "" if not note else "/" + note, text))


def publish(f, checks, sw, now, last_remind):
    items = sorted(f.active.items(),
                   key=lambda kv: (SEV_ORDER.get(kv[1]["sev"], 9),
                                   kv[1]["since"]))
    out_items = [{"code": k, "sev": v["sev"], "msg": v["msg"],
                  "since": int(v["since"]), "age": int(now - v["since"])}
                 for k, v in items]
    # 状态变化 -> 写日志 + 广播
    cur = set(f.active.keys())
    prev = set(f.prev.keys())
    added, removed = cur - prev, prev - cur
    for k in sorted(added):
        log("[新增/%s] %s" % (SEV_TEXT.get(f.active[k]["sev"], "?"),
                             f.active[k]["msg"]))
    for k in sorted(removed):
        log("[恢复] %s" % f.prev[k]["msg"])
    overall = "ok"
    if any(i["sev"] == "critical" for i in out_items):
        overall = "critical"
    elif any(i["sev"] == "warning" for i in out_items):
        overall = "warning"
    elif out_items:
        overall = "info"

    doc = {"ts": int(now), "time": time.strftime("%Y-%m-%d %H:%M:%S",
                                                 time.localtime(now)),
           "overall": overall, "count": len(out_items),
           "items": out_items, "checks": checks,
           "switch": {"reachable": bool(sw.get("reachable")),
                      "uplink": sw.get("uplink_state"),
                      "stp": sw.get("stp"),
                      "link_events": sw.get("link_events", 0),
                      "flaps": sw.get("flaps") or {},
                      "topo_events": sw.get("topo_events", 0),
                      "topo_total": sw.get("topo_total"),
                      "topo_age": sw.get("topo_age")}}
    write_atomic(FAULTS_JSON, json.dumps(doc, ensure_ascii=False,
                                         sort_keys=True))

    # 提示级（如面板口直连）只在网页/banner 显示，不占 UDP 广播
    loud = [i for i in out_items if i["sev"] != "info"]
    if (added or removed) and loud:
        broadcast(loud, now, "变化")
        last_remind = now
    elif loud and now - last_remind >= REMIND:
        broadcast(loud, now, "周期性提醒")
        last_remind = now

    f.prev = dict((k, dict(v)) for k, v in f.active.items())
    return out_items, last_remind


def _mkdir(path):
    if not os.path.isdir(path):
        try:
            os.makedirs(path)
        except OSError:
            pass


def cycle(f, sw, panel, now, last_remind):
    """跑一轮；返回 (items, sw, checks, last_remind)。"""
    f.active = {}          # active 是每轮重建的快照，持久的是 prev
    checks = collect(f)
    if sw.get("reachable"):
        checks["switch_uplink"] = sw.get("uplink_state")
    apply_switch(f, sw, checks)
    apply_ti(f, checks)
    apply_panel(f, panel, checks)
    f.load_sim()
    items, last_remind = publish(f, checks, sw, now, last_remind)
    return items, sw, checks, last_remind


def main():
    _mkdir(RUN)
    _mkdir(LOGDIR)
    once = "--once" in sys.argv
    log("faultd 启动 pid=%d%s" % (os.getpid(), " (once)" if once else ""))

    f = Faults()
    if once:
        sw = probe_switch()
        panel = probe_panel()
        cycle(f, sw, panel, time.time(), 0)
        print(open(FAULTS_JSON).read())
        return

    # 单实例：pidfile 存在竞态（kill 后 watchdog 可能抢先拉起），用 flock 兜底。
    # 进程死亡时内核自动释放，不会留下"假占用"。
    lock_fd = os.open(RUN + "/faultd.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except IOError:
        log("已有实例持有锁，本实例退出 pid=%d" % os.getpid())
        sys.exit(0)
    write_atomic(PIDF, str(os.getpid()))

    poller = SwitchPoller()
    poller.start()
    panel_poller = PanelPoller()
    panel_poller.start()
    last_banner = 0
    last_remind = 0
    banner_text = None

    while True:
        try:
            now = time.time()
            items, sw, checks, last_remind = cycle(
                f, poller.snapshot(), panel_poller.snapshot(), now, last_remind)

            if now - last_banner >= BANNER_EVERY:
                txt = render_banner(items, now)
                if txt != banner_text:
                    write_atomic(BANNER, txt)
                    banner_text = txt
                last_banner = now
        except Exception:
            log("循环异常:\n" + traceback.format_exc())
        time.sleep(FAST)


if __name__ == "__main__":
    main()
