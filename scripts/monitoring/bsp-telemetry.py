#!/usr/bin/env python2
# -*- coding: utf-8 -*-
"""V9200 BSP 只读遥测导出器 (供 WebUI /api/ocxo 与 /api/optical 读取)。

只读解析宿主机 /var/lib/logs/BSP/ 下的现成日志，按文件 (mtime, size) 缓存，
无变化时不重复解析；原子写入:
  - /var/lib/docker/volumes/openwrt-data/_data/run/ocxo.json    (OCXO 最近 48h DAC/温度)
  - /var/lib/docker/volumes/openwrt-data/_data/run/optical.json (ETH1-ETH4 光模块 DDM 与 SerDes)
"""
import calendar
import math
import os
import re
import sys
import time

DATA = "/var/lib/docker/volumes/openwrt-data/_data"
BSP_DIR = "/var/lib/logs/BSP"
OCXO_LOG = BSP_DIR + "/clockocxolog.txt"
OPT_LOG = BSP_DIR + "/OptMoni.log"
SW_LOG = BSP_DIR + "/BspMoni.log"

OUT_OCXO = DATA + "/run/ocxo.json"
OUT_OPT = DATA + "/run/optical.json"
STATE_FILE = "/tmp/bsp-telemetry.mtime"

try:
    _INT = (int, long)
except NameError:
    _INT = (int,)


def to_json(o):
    if isinstance(o, dict):
        return "{" + ",".join('"%s":%s' % (k, to_json(v)) for k, v in sorted(o.items())) + "}"
    if isinstance(o, (list, tuple)):
        return "[" + ",".join(to_json(v) for v in o) + "]"
    if isinstance(o, bool):
        return "true" if o else "false"
    if isinstance(o, _INT):
        return str(o)
    if isinstance(o, float):
        if math.isnan(o) or math.isinf(o):
            return "null"
        s = ("%.3f" % o).rstrip("0").rstrip(".")
        return s if s not in ("", "-0") else "0"
    if o is None:
        return "null"
    s = str(o).replace("\\", "\\\\").replace('"', '\\"')
    s = s.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return '"%s"' % s


def atomic_write(path, content):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(content)
    os.rename(tmp, path)


def file_sig(path):
    try:
        st = os.stat(path)
        return "%d:%d" % (int(st.st_mtime), int(st.st_size))
    except Exception:
        return "none"


def load_state():
    st = {}
    try:
        for line in open(STATE_FILE, "r"):
            if "=" in line:
                k, v = line.strip().split("=", 1)
                st[k] = v
    except Exception:
        pass
    return st


def save_state(st):
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            for k, v in sorted(st.items()):
                f.write("%s=%s\n" % (k, v))
        os.rename(tmp, STATE_FILE)
    except Exception:
        pass


def parse_ocxo():
    # Format: Clk[100]2027-01-01,07:33:39    5.22   -0.37    5.25 2  1   37.12
    # Timestamps in clockocxolog.txt are UTC -> convert to CST-8 (+8h) for UI display
    rx = re.compile(
        r"^Clk\[100\](\d{4})-(\d{2})-(\d{2}),(\d{2}):(\d{2}):(\d{2})\s+"
        r"([-0-9.]+)\s+([-0-9.]+)\s+([-0-9.]+)\s+(\d+)\s+(\d+)\s+([-0-9.]+)"
    )
    pts = []
    if not os.path.isfile(OCXO_LOG):
        return {"available": False, "ts": int(time.time()), "points": []}
    try:
        with open(OCXO_LOG, "rb") as f:
            # Read last 64 KB (plenty for hundreds of hourly rows)
            f.seek(0, os.SEEK_END)
            sz = f.tell()
            f.seek(max(0, sz - 65536))
            raw = f.read().decode("utf-8", "ignore")
    except Exception:
        return {"available": False, "ts": int(time.time()), "points": []}

    for line in raw.splitlines():
        m = rx.match(line.strip())
        if not m:
            continue
        yr, mo, dy, hh, mm, ss = [int(x) for x in m.groups()[:6]]
        dac = float(m.group(7))
        delta = float(m.group(8))
        avg = float(m.group(9))
        state = int(m.group(10))
        mode = int(m.group(11))
        temp = float(m.group(12))
        # Skip invalid cold-boot rows (avg=9999.99 or year < 2024)
        if avg >= 9000.0 or yr < 2024:
            continue
        utc_ep = calendar.timegm((yr, mo, dy, hh, mm, ss, 0, 0, 0))
        cst_tm = time.gmtime(utc_ep + 8 * 3600)
        label = "%02d-%02d %02d:%02d" % (cst_tm.tm_mon, cst_tm.tm_mday, cst_tm.tm_hour, cst_tm.tm_min)
        pts.append({
            "t": label,
            "ts": int(utc_ep),
            "dac": round(dac, 3),
            "delta": round(delta, 3),
            "avg": round(avg, 3),
            "state": state,
            "mode": mode,
            "temp": round(temp, 2),
        })

    pts = pts[-48:]
    if not pts:
        return {"available": False, "ts": int(time.time()), "points": []}

    dacs = [p["dac"] for p in pts]
    temps = [p["temp"] for p in pts]
    cur = pts[-1]
    return {
        "available": True,
        "ts": int(time.time()),
        "count": len(pts),
        "current": cur,
        "dac_min": round(min(dacs), 3),
        "dac_max": round(max(dacs), 3),
        "temp_min": round(min(temps), 2),
        "temp_max": round(max(temps), 2),
        "points": pts,
    }


def parse_bsp_switch():
    """Extract latest SWITCH INFO table + Serdes Signal Detect from BspMoni.log."""
    sw_ports = {}
    serdes = {}
    if not os.path.isfile(SW_LOG):
        return sw_ports, serdes
    try:
        with open(SW_LOG, "rb") as f:
            f.seek(0, os.SEEK_END)
            sz = f.tell()
            f.seek(max(0, sz - 24576))
            raw = f.read().decode("utf-8", "ignore")
    except Exception:
        return sw_ports, serdes

    idx = raw.rfind("SWITCH INFO  BEGIN")
    snap = raw[idx:] if idx >= 0 else raw

    # Example line:
    # 10  (0 , 0, 19) ABIS1_0            -     -     10G       10G       8192      UP    Open    -  -  SFI     -       -
    # Fields after Description: Name Auto Speed SpeedCfg MTU Link Enable Tx Rx IFMode LoopBack FEC
    rx_port = re.compile(r"^\s*(\d+)\s*\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)\s+(\S+)\s+(.+)$")
    for line in snap.splitlines():
        m = rx_port.match(line)
        if m:
            desc = m.group(5)
            toks = m.group(6).split()
            if len(toks) >= 12:
                sw_ports[desc] = {
                    "dev": int(m.group(2)),
                    "phy_port": int(m.group(4)),
                    "speed": "" if toks[2] == "-" else toks[2],
                    "speed_cfg": "" if toks[3] == "-" else toks[3],
                    "mtu": int(toks[4]) if toks[4].isdigit() else 0,
                    "link": toks[5],
                    "admin": toks[6],
                    "ifmode": "" if toks[9] == "-" else toks[9],
                    "fec": "" if toks[11] == "-" else toks[11],
                }
        else:
            m2 = re.match(r"^\s*opt(\d+)_([a-z0-9_]+)\s*:\s*(\S+)", line)
            if m2:
                idx_n = int(m2.group(1))
                serdes.setdefault(idx_n, {})[m2.group(2)] = m2.group(3)
    return sw_ports, serdes


def parse_opt_moni():
    """Extract latest transceiver record per opt[N] from OptMoni.log."""
    by_opt = {}
    if not os.path.isfile(OPT_LOG):
        return by_opt
    try:
        with open(OPT_LOG, "rb") as f:
            raw = f.read().decode("utf-8", "ignore")
    except Exception:
        return by_opt

    blocks = raw.split("OPT(Sfp) INFO  BEGIN")
    for b in blocks[1:]:
        m_id = re.search(r"Begin to Record opt\[(\d+)\]:\s*Current time:\s*([0-9.]+)", b)
        if not m_id:
            continue
        opt_id = int(m_id.group(1))
        rec_ts = int(float(m_id.group(2)))

        def grab(pat):
            mm = re.search(pat, b)
            return mm.group(1).strip() if mm else ""

        vendor = grab(r"Sfp acVendorName:\s*(.+)")
        pn = grab(r"Sfp acVendorPN:\s*(.+)")
        sn = grab(r"Sfp acVendorSN:\s*(.+)")
        date_code = grab(r"Sfp acDateCode:\s*(.+)")
        rate_m = re.search(r"Sfp signalling rate\s+(\d+)\*100MBd", b)
        rate_gbps = round(int(rate_m.group(1)) * 0.1, 1) if rate_m else 0.0

        bias_m = re.search(r"ulTxBiasCurrent:\s*(\d+)\*2uA", b)
        txp_m = re.search(r"ulTxPower:\s*(\d+)\*0\.1uW", b)
        rxp_m = re.search(r"ulRxPower:\s*(\d+)\*0\.1uW", b)
        tmp_m = re.search(r"lTransceiverTemp:\s*\((-?\d+)\+(-?\d+)/256\)", b)

        bias_raw = int(bias_m.group(1)) if bias_m else 0
        txp_raw = int(txp_m.group(1)) if txp_m else 0
        rxp_raw = int(rxp_m.group(1)) if rxp_m else 0
        t_int = int(tmp_m.group(1)) if tmp_m else 0
        t_frac = int(tmp_m.group(2)) if tmp_m else 0

        bias_ma = round(bias_raw * 0.002, 2) if bias_raw > 0 else None
        tx_dbm = round(10.0 * math.log10(txp_raw * 0.0001), 2) if txp_raw > 0 else None
        rx_dbm = round(10.0 * math.log10(rxp_raw * 0.0001), 2) if rxp_raw > 0 else None
        temp_c = round(t_int + (t_frac / 256.0), 1) if (t_int != 0 or t_frac != 0) else None
        has_ddm = (tx_dbm is not None or rx_dbm is not None or temp_c is not None or bias_ma is not None)

        def grab_int(pat):
            mm = re.search(pat, b)
            return int(mm.group(1)) if mm else 0

        smf_km = grab_int(r"\(single mode fiber\):\s*(\d+)\*km")
        smf_100m = grab_int(r"\(single mode Fiber\):\s*(\d+)\*100m")
        om4_cu = grab_int(r"\(50 um OM4 or copper\):\s*(\d+)\*m")
        om3_10m = grab_int(r"\(50 um OM3 fiber\):\s*(\d+)\*10m")
        om2_10m = grab_int(r"\(50 um OM2\s+fiber\):\s*(\d+)\*10m")

        media = ""
        if smf_km > 0:
            media = "%d km SMF" % smf_km
        elif smf_100m > 0:
            media = "%d m SMF" % (smf_100m * 100)
        elif om4_cu > 0 and not has_ddm:
            media = "%d m DAC 铜缆" % om4_cu
        elif om4_cu > 0:
            media = "%d m OM4" % om4_cu
        elif om3_10m > 0:
            media = "%d m OM3" % (om3_10m * 10)
        elif om2_10m > 0:
            media = "%d m OM2" % (om2_10m * 10)

        by_opt[opt_id] = {
            "ts": rec_ts,
            "vendor": vendor,
            "pn": pn,
            "sn": sn,
            "date_code": date_code,
            "rate_gbps": rate_gbps,
            "has_ddm": has_ddm,
            "temp_c": temp_c,
            "bias_ma": bias_ma,
            "tx_dbm": tx_dbm,
            "rx_dbm": rx_dbm,
            "media": media,
        }
    return by_opt


def parse_optical():
    sw_ports, serdes = parse_bsp_switch()
    opt_rec = parse_opt_moni()

    panel_spec = [
        (1, "ETH1", "eth19",  "ABIS1_0", "SFP28 (25G/10G)", "PHY2 · Lane 19"),
        (2, "ETH2", "eth18",  "ABIS2_0", "SFP28 (25G/10G)", "PHY2 · Lane 18"),
        (3, "ETH3", "eth7",   "ABIS3_3", "QSFP28 (100G)",   "PHY0 · Lane 4-7"),
        (4, "ETH4", "eth100", "ABIS4_0", "QSFP28 (100G)",   "PHY0 · Lane 0-3"),
    ]
    ports = []
    for opt_id, name, iface, abis, cage, phy_lane in panel_spec:
        sw = sw_ports.get(abis, {})
        sd = serdes.get(opt_id, {})
        link_up = (sw.get("link", "").upper() == "UP")
        sd_ins = (sd.get("inserted", "").lower() == "true")
        inserted = sd_ins or link_up

        rec = opt_rec.get(opt_id) if inserted else None
        ports.append({
            "opt_id": opt_id,
            "name": name,
            "iface": iface,
            "cage": cage,
            "phy_lane": phy_lane,
            "link": sw.get("link", "Down"),
            "speed": sw.get("speed", ""),
            "speed_cfg": sw.get("speed_cfg", ""),
            "ifmode": sw.get("ifmode", ""),
            "fec": sw.get("fec", ""),
            "inserted": inserted,
            "vendor": rec["vendor"] if rec else "",
            "pn": rec["pn"] if rec else "",
            "sn": rec["sn"] if rec else "",
            "date_code": rec["date_code"] if rec else "",
            "rate_gbps": rec["rate_gbps"] if rec else 0.0,
            "media": rec["media"] if rec else "",
            "has_ddm": rec["has_ddm"] if rec else False,
            "temp_c": rec["temp_c"] if rec else None,
            "bias_ma": rec["bias_ma"] if rec else None,
            "tx_dbm": rec["tx_dbm"] if rec else None,
            "rx_dbm": rec["rx_dbm"] if rec else None,
        })

    return {
        "available": True,
        "ts": int(time.time()),
        "ports": ports,
    }


def main():
    force = ("--force" in sys.argv)
    st = load_state()
    changed = False

    sig_ocxo = file_sig(OCXO_LOG)
    if force or st.get("ocxo") != sig_ocxo or not os.path.isfile(OUT_OCXO):
        atomic_write(OUT_OCXO, to_json(parse_ocxo()) + "\n")
        st["ocxo"] = sig_ocxo
        changed = True

    sig_opt = file_sig(OPT_LOG) + "|" + file_sig(SW_LOG)
    if force or st.get("opt") != sig_opt or not os.path.isfile(OUT_OPT):
        atomic_write(OUT_OPT, to_json(parse_optical()) + "\n")
        st["opt"] = sig_opt
        changed = True

    if changed:
        save_state(st)
    return 0


if __name__ == "__main__":
    sys.exit(main())
