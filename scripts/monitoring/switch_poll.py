# -*- coding: utf-8 -*-
"""Core Switch (Dell OS6) 只读采集（宿主 python2.7 + telnetlib）。

用法:
  /usr/bin/python2 switch_poll.py <cred_file> <out_json>           单次采集后退出
  /usr/bin/python2 switch_poll.py <cred_file> <out_json> loop [sec] 常驻采集（默认 60s）
凭据文件两行: 用户名 / 密码 (600)，避免出现在命令行与 ps。

输出 JSON:
  {"online":true,"ts":epoch,"model":..,"serial":..,"firmware":..,
   "ports":[{"name","desc","duplex","speed","neg","link","vlan"}],
   "macs":[{"vlan","mac","type","port"}],
   "vlans":[{"id","name","ports"}],
   "error":null}
采不到时 online=false 并带 error；文件用 .new + rename 原子替换。

=== 2026-11-04 常驻会话（修 P1-2：交换机日志环被采集噪声冲满） ===
此前每 60s 建一次 telnet 会话、跑 5 条 show、再退出，交换机侧每次留下
4 条与业务无关的审计记录（TRAPMGR 会话建立 + CLI 登录 + enable + 登出）。
实测 53 分钟内缓冲环里 540 条**全部**是这类噪声，任何 flap / 端口事件都
被立刻冲掉，事故后无从追溯。交换机 `logging buffered` 只接受严重级别、
不接受容量参数，而 %LINK 事件本身就是 informational 级 —— 调级别会把
真正要留的记录一起丢掉。

所以改为**保持一条 telnet 会话**跑多轮采集：整段只登录一次，噪声从
约 10 条/分钟降到 0。会话层面的失效（交换机重启、空闲超时、半开连接）
靠"本轮输出不完整就判失败 -> 关会话 -> 下轮重连"兜住，语义与原来的
"每轮新会话"一致，只是把重连从常态变成异常路径。
"""

import json
import os
import re
import socket
import sys
import telnetlib
import time

HOST = os.environ.get("SWITCH_HOST", "192.168.10.2")
PORT = 23
PROMPT = re.compile(r"(?:console|switch)[#>]\s*$")
MORE = re.compile(r"--More--")

CMDS = [
    ("version", "show version"),
    ("ifstatus", "show interfaces status"),
    ("transceiver", "show interfaces transceiver"),
    ("vlan", "show vlan"),
    ("macs", "show mac address-table"),
]


def run_cmd(tn, cmd):
    tn.write(cmd + "\r\n")
    out = []
    deadline = time.time() + 25
    while time.time() < deadline:
        try:
            idx, _m, data = tn.expect([PROMPT, MORE], 10)
        except EOFError:
            break
        out.append(data)
        if idx == 1:          # --More-- / (q)uit：发空格翻页
            tn.write(" ")
            continue
        break
    return "".join(out)


def parse_version(text):
    d = {}
    m = re.search(r"System Model ID\.+\s*(\S+)", text)
    if m:
        d["model"] = m.group(1)
    m = re.search(r"Serial Number\.+\s*(\S+)", text)
    if m:
        d["serial"] = m.group(1)
    m = re.search(r"Image File\.+\s*(\S+)", text)
    if m:
        d["firmware"] = m.group(1)
    m = re.search(r"^1\s+(\S+)\s+(\S+)", text, re.M)
    if m:
        d["firmware"] = m.group(1)
        d["firmware_backup"] = m.group(2)
    return d


PORT_RE = re.compile(
    r"^(\S+)\s+(.{0,15}?)\s+(Full|N/A)\s+(\S+)\s+(Auto|Off)\s+(Up|Down)\s+(\S+)\s+(\S)\s+(\d+)\s*$",
    re.M)
MAC_RE = re.compile(
    r"^(\d+)\s+([0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4})\s+(\S+)\s+(\S+)\s*$",
    re.M)
VLAN_RE = re.compile(r"^(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s*$", re.M)


def clean_paging(text):
    """--More-- 提示会插在行中间（翻页时残留 " or (q)uit <接续内容>"），
    变成换行后再按行首解析，否则跨页那一行会漏掉。
    设备回显里还夹 \r（重打印当前行），一并归一成换行。"""
    text = text.replace("\r", "\n")
    return re.sub(r"--More--[ \t]*or[ \t]*\(q\)uit[ \t]*", "\n", text)


def parse_ports(text):
    ports = []
    for m in PORT_RE.finditer(clean_paging(text)):
        ports.append({
            "name": m.group(1), "desc": m.group(2).strip(),
            "duplex": m.group(3), "speed": m.group(4),
            "neg": m.group(5), "link": m.group(6), "vlan": m.group(9),
        })
    return ports


def parse_macs(text):
    out = []
    for m in MAC_RE.finditer(clean_paging(text)):
        if m.group(1) == "Vlan":
            continue
        out.append({"vlan": m.group(1), "mac": m.group(2).lower().replace(".", ""),
                    "type": m.group(3), "port": m.group(4)})
    return out


def note(msg):
    """诊断输出：进程 stdout 被 switch_poll.sh 重定向到 $DATA/logs/switch.log。
    只记会话建立/失败，正常轮次保持静默，否则日志自己也会涨。"""
    try:
        sys.stdout.write("%s %s\n" % (time.strftime("%F %T"), msg))
        sys.stdout.flush()
    except Exception:
        pass


def write_json(path, obj):
    tmp = path + ".new"
    f = open(tmp, "w")
    json.dump(obj, f)
    f.close()
    os.rename(tmp, path)


class Collector(object):
    """持有并复用一条 telnet 会话。连接失败/输出不完整时由调用方 close()。"""

    def __init__(self, user, pwd):
        self.user = user
        self.pwd = pwd
        self.tn = None

    def close(self):
        if self.tn is not None:
            try:
                self.tn.write("exit\r\n")
                time.sleep(0.2)
                self.tn.close()
            except Exception:
                pass
            self.tn = None

    def connect(self):
        self.close()
        note("建立 telnet 会话")
        tn = telnetlib.Telnet(HOST, PORT, timeout=10)
        tn.read_until("User:", 10)
        tn.write(self.user + "\r\n")
        tn.read_until("Password:", 10)
        tn.write(self.pwd + "\r\n")
        time.sleep(1.5)
        tn.read_very_eager()
        # root 已是 privilege 15，console> 即可执行 show；不再 enable（enable 口令未必相同）
        self.tn = tn

    def collect(self):
        """返回本轮的解析结果。会话不可用时抛异常，由调用方关会话重连。"""
        if self.tn is None:
            self.connect()
        raw = {}
        for key, cmd in CMDS:
            raw[key] = run_cmd(self.tn, cmd)
            time.sleep(0.3)
        # 常驻会话最大的新风险是"假活"：TCP 还在、交换机侧会话已死，
        # 5 条命令全返回空但流程不报错 -> 写出 ports=[] 的 online=true。
        # 用 show version 的固定字段做正判据，拿不到就当作会话失效。
        if "System Model ID" not in raw["version"] and "Serial Number" not in raw["version"]:
            raise EOFError("show version 输出不完整，判定会话失效")

        res = {}
        res.update(parse_version(raw["version"]))
        res["ports"] = parse_ports(raw["ifstatus"])
        res["macs"] = parse_macs(raw["macs"])
        if "Invalid input" in raw["vlan"]:
            res["vlans_note"] = "show vlan 在本版本不可用"
        else:
            res["vlans_raw_ok"] = True
        return res


def one_round(col, out_f):
    res = {"online": False, "ts": int(time.time()), "host": HOST, "error": None}
    try:
        res.update(col.collect())
        res["online"] = True
    # telnetlib.TelnetException 是 Python 2 的符号，Python 3 里已不存在，引用它会
    # 在异常处理路径上抛 AttributeError，直接终结守护循环。这里只捕获真实存在的异常。
    except (socket.error, EOFError) as e:
        res["error"] = "%s: %s" % (type(e).__name__, e)
        note("本轮失败(会话关闭，下轮重连): %s" % res["error"])
        col.close()
    except Exception as e:  # 采集失败不能让守护循环退出
        res["error"] = "%s: %s" % (type(e).__name__, e)
        note("本轮失败(会话关闭，下轮重连): %s" % res["error"])
        col.close()
    write_json(out_f, res)
    return res["online"]


def main():
    cred_f, out_f = sys.argv[1], sys.argv[2]
    lines = [l.strip() for l in open(cred_f).read().splitlines() if l.strip()]
    col = Collector(lines[0], lines[1])

    mode = sys.argv[3] if len(sys.argv) > 3 else "once"
    if mode != "loop":
        one_round(col, out_f)
        col.close()
        return

    interval = 60
    if len(sys.argv) > 4:
        try:
            interval = int(sys.argv[4])
        except ValueError:
            pass
    if interval < 10:
        interval = 10
    while True:
        ok = one_round(col, out_f)   # 失败时 one_round 内部已关会话，下轮重连
        # 失败时 15s 重试，别等满一个周期；成功时按周期走。
        time.sleep(interval if ok else 15)


if __name__ == "__main__":
    main()
