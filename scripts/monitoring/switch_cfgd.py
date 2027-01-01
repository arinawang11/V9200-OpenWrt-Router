# -*- coding: utf-8 -*-
"""Core Switch (Dell OS6) 配置执行器（宿主 python2.7 + telnetlib，一次一个请求）。

用法: /usr/bin/python2 switch_cfgd.py <cred_file> <req_file> <out_json> <backup_dir>
      req_file 是"一行一个 key=value"的纯文本（见 read_req）。

设计约束（按"配置下发不可撤销"的风险来定）:
  1. **不接受原始 CLI**。请求里只有结构化参数，命令由本文件按白名单拼装，
     参数全部经过正则/范围校验，前端拿不到也注入不了 shell 或 CLI 语法。
  2. **写前必备份**。任何写操作先把 show running-config 落到 backup_dir，
     失败即放弃，不带着"没有回退点"的配置去改交换机。
  3. **上行口保护**。Te1/0/1 是 V9200 与交换机的唯一业务链路，对它 shutdown
     会立刻断管理面，必须显式 force=1 才放行。
  4. **结果可核验**。写完重新跑一条 show 并把原始回显带回去，页面显示的是
     交换机自己的回答，不是本脚本的"我以为"。

支持的 op:
  vlan_create  {vlan, name}
  vlan_delete  {vlan}
  vlan_access  {vlan, ports[]}              # 端口设为该 VLAN 的 access
  vlan_trunk   {vlan, ports[], action}      # add/remove，端口设为 trunk
  port_desc    {ports[], text}
  port_state   {ports[], state}             # up/down
  save                                      # copy running-config startup-config
  backup                                    # 仅备份
"""
import json
import os
import re
import shutil
import sys
import telnetlib
import time

HOST = os.environ.get("SWITCH_HOST", "192.168.10.2")
UPLINK = os.environ.get("SWITCH_UPLINK", "Te1/0/1")          # V9200 上行口，禁止误关
PORT_RE = re.compile(r"^(?:Gi|Te|Fo|Po)\d+/\d+(?:/\d+)?$")
VLAN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
DESC_RE = re.compile(r"^[\x20-\x7e]{1,64}$")
# 交互确认提示。Dell OS6 的 copy 命令问 "Are you sure you want to save? (y/n)"
CONFIRM_RE = re.compile(r"\((?:y/n|Y/N)\)|\[confirm\]|Are you sure", re.I)
# 交换机的拒绝标记。% Incomplete 是命令被截断（例如上一行确认提示吃掉了前缀）
FAIL_RE = re.compile(r"% Invalid input|% Error|% Incomplete|% Unknown|Configuration Not Saved", re.I)
# 提示符必须落在缓冲区末尾（console> / console# / console(config-if-Gi1/0/5)#）
PROMPT_TAIL_RE = re.compile(r"[^\r\n]*[>#]\s*$")
# 末尾提示符是 console> 表示已经掉出特权模式（例如某条 exit 多退了一层），
# 之后的 configure 全部会变成 % Invalid input，必须立刻止损。
PRIV_LOST_RE = re.compile(r"[^\r\n#]*>\s*$")


class Sw(object):
    """最小 telnet 会话：登录 -> enable -> 逐条下发。"""

    def __init__(self, user, pwd):
        self.pages = 0                  # 累计翻页次数，用于诊断"分页是否还开着"
        self.tn = telnetlib.Telnet(HOST, 23, timeout=10)
        self.tn.read_until("User:", 10)
        self.tn.write(user + "\r\n")
        self.tn.read_until("Password:", 10)
        self.tn.write(pwd + "\r\n")
        time.sleep(1.5)
        self.read()
        # enable 的回显全收在 cmd() 的返回值里；旧写法随后再 read() 一次拿到的
        # 是空串，于是"要口令"的分支永远进不去，直接误判成提权失败。
        tail = self.cmd("enable", exit_on="assword")
        if "assword" in tail:
            self.tn.write(pwd + "\r\n")
            time.sleep(1.0)
            # 空行回车把会话同步到 console#；空命令在 EXEC 下无副作用
            tail += self.cmd("", wait=4)
        if "#" not in tail:
            raise RuntimeError("enable 失败（权限仍为 user EXEC）: %r" % tail[-120:])
        self.cmd("", wait=3)                 # 空行同步，别让首字符被上一条输出吞掉
        # 关分页。2026-11-04 实测 6.7.1.28：`terminal datadump` 是无效命令
        # （% Invalid input），真正生效的是 `terminal length 0`。分页没关掉时，
        # 分页器会把下一条命令的首字符吃掉（configure -> onfigure），
        # 于是一串命令全部错位 —— 这正是删除 VLAN 静默失败的原因。
        r = self.cmd("terminal length 0", wait=3)
        if "Invalid input" in r or "% Error" in r:
            self.cmd("terminal datadump", wait=3)

    def read(self, wait=2.0):
        end = time.time() + wait
        buf = ""
        while time.time() < end:
            try:
                d = self.tn.read_very_eager()
            except EOFError:
                break
            if d:
                buf += d
                end = time.time() + 0.6      # 有数据就再等一会儿，收满为止
            else:
                time.sleep(0.1)
        return buf

    def sync(self, quiet=1.2, cap=4.0):
        """把"上一条命令迟到的回显"读干净再发下一条。内容直接丢弃。"""
        end = time.time() + cap
        last = time.time()
        while time.time() < end and time.time() - last < quiet:
            try:
                d = self.tn.read_very_eager()
            except EOFError:
                break
            if d:
                last = time.time()
                # 迟到回显里若还有分页标记，也要应答，否则又会吃掉下一个字符
                n = d.count("--More--")
                if n:
                    self.tn.write(" " * n)
            else:
                time.sleep(0.1)

    def cmd(self, line, wait=2.5, answer="y", exit_on=None):
        """下发一行，返回到提示符（或 exit_on 匹配）为止的输出。

        2026-11-04 实测教训：旧版用"最近 200 字符里出现 #"判断结束，
        `show running-config` 分页到一半时就命中了 `console#` 字样提前返回，
        下一条 `configure` 的第一个字符被分页器吃掉，于是发出 `onfigure`，
        后续每条命令都错位（`no vlan 999` 变成 EXEC 级无效命令），删除静默失败。
        现在的判据是"**缓冲区结尾**是提示符"，并且持续应答分页与交互确认。

        发命令前先 sync()：交换机的 `show running-config` 要 6 秒以上才开始
        吐数据，迟到的回显会挂到下一条命令的缓冲区上，把两段输出搅在一起。
        """
        self.sync()
        self.tn.write(line + "\r\n")
        end = time.time() + max(wait, 6)
        buf = ""
        answered = False
        pages = 0
        while time.time() < end:
            try:
                d = self.tn.read_very_eager()
            except EOFError:
                break
            if d:
                buf += d
                end = time.time() + 2.0      # 收到数据就续期，等它收完
            else:
                time.sleep(0.1)

            # 分页: 一个 chunk 里可能堆了多个 --More--（交换机一次吐多页）。
            # 每个都要答一个字符，否则剩下的页还在等键，下一条命令的首字符
            # 就会被分页器吃掉（实测 `configure` 变成 `onfigure`）。
            n = buf.count("--More--")
            if n:
                pages += n
                self.pages += n
                if pages > 400:              # 病态输出兜底，别无限翻页
                    break
                self.tn.write(" " * n)
                buf = re.sub(r"--More--[^\r\n]*", "", buf)
                continue

            m = CONFIRM_RE.search(buf[-300:])
            if m and not answered:
                self.tn.write(answer + "\r\n")
                answered = True
                end = time.time() + max(wait, 6)
                buf = buf[:buf.rfind(m.group(0))] + "\x00"   # 标记已答，避免重复
                continue

            if exit_on and re.search(exit_on, buf[-300:]):
                break
            # 提示符必须出现在缓冲末尾。光看到还不够：Dell 的分页器在最后一页
            # 之后仍会把下一个输入字符当翻页键，所以这里补一个空行把会话彻底
            # 打回命令行，再静默观察；若又冒出数据/分页标记就继续收。
            if PROMPT_TAIL_RE.search(buf):
                self.tn.write("\r\n")
                time.sleep(0.5)
                try:
                    d2 = self.tn.read_very_eager()
                except EOFError:
                    d2 = ""
                if "--More--" in d2:      # 还有页没翻完，继续保持循环
                    buf += d2
                    continue
                buf += d2
                break

        # 超时也没等到提示符：这台设备有时把整段输出压到"下一次输入"才吐
        # （实测 show running-config，25 s 内一个字节都没有，之后全冒出来）。
        # 敲一个空行促发，再收一轮；空命令在 EXEC 与 config 模式下都无副作用。
        # 注意不能对 exit_on 结束的命令做促发：那个场景是故意停在 "Password:"
        # 这类非提示符上，回车等于替用户提交空口令（enable 会直接认证失败）。
        if not PROMPT_TAIL_RE.search(buf) and not (exit_on and re.search(exit_on, buf[-300:])):
            self.tn.write("\r\n")
            time.sleep(0.3)
            buf += self.read(wait=8)
        return buf.replace("\x00", "")

    def close(self):
        try:
            self.tn.write("exit\r\n")
            time.sleep(0.3)
            self.tn.close()
        except Exception:
            pass


# 写前备份要活过一次重启: 持久卷每次开机都会被平台 rm -fr 后从 /mnt/flash
# 整卷恢复, 只写 $DATA 的东西不会回来（2026-11-04 冷启动实测 15 份全丢）。
BACKUP_MIRRORS = ("/mnt/flash/autotest/openwrt-backup",
                  "/mnt/flash/autotest/openwrt-backup-b")
KEEP_BACKUPS = 100          # USB DOM 空间有限, 每个方向留最近 100 份


def prune_backups(dirpath, keep=KEEP_BACKUPS):
    try:
        names = sorted(n for n in os.listdir(dirpath) if n.startswith("running-"))
    except OSError:
        return
    for n in names[:-keep]:
        try:
            os.unlink(os.path.join(dirpath, n))
        except OSError:
            pass


def mirror_backup(bpath):
    """把写前备份复制到两处 flash 备份卷, 返回成功镜像的目录数。

    镜像失败不影响本次下发（备份本身已经落在 $DATA）, 但结果里要如实回报,
    否则会让人以为重启后还有回退点。
    """
    name = os.path.basename(bpath)
    done = 0
    for bk in BACKUP_MIRRORS:
        d = os.path.join(bk, "etc", "switch-backup")
        try:
            if not os.path.isdir(d):
                os.makedirs(d)
            dst = os.path.join(d, name)
            if not os.path.exists(dst):
                shutil.copy2(bpath, dst)
            prune_backups(d)
            done += 1
        except Exception:
            pass
    prune_backups(os.path.dirname(bpath))
    return done


def valid_ports(ports):
    out = []
    for p in ports:
        p = str(p).strip()
        if not PORT_RE.match(p):
            raise ValueError("非法端口名: %s" % p)
        out.append(p)
    if not out:
        raise ValueError("未指定端口")
    return out


def read_req(path):
    """请求是一行一个 key=value 的纯文本（不用 JSON：CGI 侧是 shell，
    拼 JSON 容易出转义错误；纯文本只要拒绝换行就不会注入多余字段）。"""
    d = {}
    for line in open(path):
        line = line.rstrip("\r\n")
        if not line or "=" not in line:
            continue
        k, v = line.split("=", 1)
        d[k.strip()] = v.strip()
    if "ports" in d:
        d["ports"] = [p.strip() for p in d["ports"].split(",") if p.strip()]
    return d


def build(req):
    """把结构化请求翻译成 CLI 行。

    返回 (commands, verify_cmd, save_needed, in_config)：
      in_config=False 表示这是 EXEC 级命令（copy 不能在 configure 里发）。
    """
    op = req.get("op")
    a = req

    if op == "vlan_create":
        v = int(a.get("vlan"))
        if not 2 <= v <= 4093:
            raise ValueError("VLAN 号必须 2-4093")
        name = str(a.get("name") or "").strip()
        if name and not VLAN_NAME_RE.match(name):
            raise ValueError("VLAN 名称只允许字母/数字/_.-，最长 32")
        cmds = ["vlan %d" % v]
        if name:
            cmds.append("name %s" % name)
        cmds.append("exit")
        return cmds, "show vlan", True, True

    if op == "vlan_delete":
        v = int(a.get("vlan"))
        if not 2 <= v <= 4093:
            raise ValueError("默认 VLAN 1 不能删除")
        return ["no vlan %d" % v], "show vlan", True, True

    if op == "vlan_access":
        v = int(a.get("vlan"))
        if not 1 <= v <= 4093:
            raise ValueError("VLAN 号必须 1-4093")
        ports = valid_ports(a.get("ports") or [])
        cmds = []
        for p in ports:
            cmds += ["interface %s" % p, "switchport mode access",
                     "switchport access vlan %d" % v, "exit"]
        return cmds, "show interfaces switchport %s" % ports[0], True, True

    if op == "vlan_trunk":
        v = int(a.get("vlan"))
        act = a.get("action")
        if act not in ("add", "remove"):
            raise ValueError("action 必须是 add/remove")
        if not 2 <= v <= 4093:
            raise ValueError("VLAN 号必须 2-4093")
        ports = valid_ports(a.get("ports") or [])
        cmds = []
        for p in ports:
            cmds += ["interface %s" % p, "switchport mode trunk",
                     "switchport trunk allowed vlan %s %d" % (act, v), "exit"]
        return cmds, "show interfaces switchport %s" % ports[0], True, True

    if op == "port_desc":
        ports = valid_ports(a.get("ports") or [])
        text = str(a.get("text") or "")
        if text and not DESC_RE.match(text):
            raise ValueError("描述只允许可打印 ASCII，最长 64")
        cmds = []
        for p in ports:
            cmds += ["interface %s" % p,
                     (("description %s" % text) if text else "no description"), "exit"]
        return cmds, "show interfaces status", True, True

    if op == "port_state":
        ports = valid_ports(a.get("ports") or [])
        st = a.get("state")
        if st not in ("up", "down"):
            raise ValueError("state 必须是 up/down")
        if st == "down" and UPLINK in ports and str(a.get("force")) != "1":
            raise ValueError("%s 是 V9200 上行链路，关闭会立即断管理面；"
                             "确需关闭请在界面勾选强制" % UPLINK)
        cmds = []
        for p in ports:
            cmds += ["interface %s" % p, ("shutdown" if st == "down" else "no shutdown"), "exit"]
        return cmds, "show interfaces status", True, True

    if op == "save":
        return ["copy running-config startup-config"], "", False, False

    if op == "backup":
        return [], "", False, False

    raise ValueError("不支持的操作: %s" % op)


def main():
    cred_f, req_f, out_f, backup_dir = sys.argv[1:5]
    res = {"ok": False, "op": "", "cmds": [], "output": "", "error": None,
           "backup": None, "backup_persisted": None, "ts": int(time.time())}
    parts = []
    try:
        req = read_req(req_f)
        res["op"] = req.get("op") or ""
        cmds, verify, save_needed, in_config = build(req)
        res["cmds"] = ((["configure"] + cmds + ["exit"]) if in_config else cmds) if cmds else []

        lines = [l.strip() for l in open(cred_f).read().splitlines() if l.strip()]
        sw = Sw(lines[0], lines[1])
        try:
            # 写前备份：拿不到 running-config 就不动交换机
            # 输出可能压到下一次输入才吐，cmd() 末尾有空行促发的兜底
            running = sw.cmd("show running-config", wait=8)
            # 备份必须是真配置：没有回退点就不许改交换机（本文件的设计前提）。
            # 之前空备份也照写，事后回滚会拿到一个空文件。
            if "Current Configuration" not in running or running.count("\n") < 3:
                raise RuntimeError("拿不到完整的 running-config（备份内容为空/残缺），"
                                   "按约定不下发任何命令")
            stamp = time.strftime("%Y%m%d-%H%M%S")
            if not os.path.isdir(backup_dir):
                os.makedirs(backup_dir)
            bpath = os.path.join(backup_dir, "running-%s.txt" % stamp)
            f = open(bpath, "w")
            f.write(running)
            f.close()
            res["backup"] = os.path.basename(bpath)
            res["backup_persisted"] = mirror_backup(bpath) == len(BACKUP_MIRRORS)

            # 备份内容含口令哈希，不往响应里贴；只报行数与是否翻过页
            parts.append("=== 写前备份: %s (%d 行，累计翻页 %d%s) ===\n" % (
                os.path.basename(bpath), running.count("\n"), sw.pages,
                "" if res["backup_persisted"] else "，镜像失败，重启后会丢"))
            if cmds:
                if in_config:
                    parts.append(sw.cmd("configure", wait=2))
                for c in cmds:
                    o = sw.cmd(c, wait=2)
                    parts.append(o)
                    if PRIV_LOST_RE.search(o):
                        raise RuntimeError("会话掉出特权模式（末尾提示符为 console>），"
                                           "后续命令未下发；已执行部分见输出")
                if in_config:
                    parts.append(sw.cmd("exit"))
                # 不自动写 startup-config：那是覆盖设备既存启动配置的操作，
                # 必须由用户显式点「保存到 startup-config」。save_needed 只做
                # 提示，不在这里执行。
            if verify:
                parts.append("\n=== 复核: %s ===\n%s" % (
                    verify, sw.cmd(verify, wait=10).strip()[-2500:]))

            combined = "".join(parts)
            # 判错要覆盖全部输出：旧写法只看 configure 段，于是复核阶段的
            # % Invalid input 被吞掉，ok 仍为 True（假成功）。
            bad = FAIL_RE.findall(combined)
            if bad:
                res["error"] = "交换机拒绝了命令: " + ", ".join(sorted(set(bad)))
            res["output"] = combined.strip()[-4000:]
            res["saved"] = not save_needed          # False = 还需要点保存
            res["ok"] = res["error"] is None
        finally:
            sw.close()
    except Exception as e:  # 任何失败都要回一份结果，否则 CGI 会空等到超时
        res["error"] = "%s: %s" % (type(e).__name__, e)
        if parts:   # 失败时更要把已经收到的回显带回去，否则无从判断从哪一步开始错位
            res["output"] = "".join(parts).strip()[-4000:]
    try:
        f = open(out_f + ".new", "w")
        json.dump(res, f)
        f.close()
        os.rename(out_f + ".new", out_f)
    except Exception:
        pass


if __name__ == "__main__":
    main()
