#!/usr/bin/ucode
// 最小 system ubus 对象 —— 替代 procd 的 board/info 只读接口
//
// 背景: 本容器按隔离基线不运行 procd, ubus 上不存在 system 对象,
//       LuCI 概览页的 Hostname/Model/Kernel/Uptime/Load/Memory 全部显示 "?".
// 做法: 用 ucode 注册 system 对象, 数据全部来自 /proc、/etc 与 df, 只读.
// 依赖: uloop 模块 (/usr/lib/ucode/uloop.so), 由 startup.sh 安装并拉起.
//
// 关键点:
// - uhttpd 的 /ubus 代理会给目标方法追加 ubus_rpc_session 参数,
//   发布方法时未声明的参数会被 ucode 判为 INVALID_ARGUMENT -> 必须声明 args
// - LuCI 前端把 load 除以 65535 (procd 用定点数), 这里需乘回 65535
// - LuCI 的 "Local Time" 用 getUTC* 渲染, 因此 localtime = epoch + 时区偏移
// - 本版 ucode 无 double() 内建, 数值强转用 *1
// 用法: TZ=CST-8 ucode /data/bin/system-stub.uc   (前台常驻)

let fs = require('fs');
let ubus = require('ubus');
let uloop = require('uloop');

function readfile(path) {
    try {
        return fs.readfile(path) ?? '';
    } catch (e) {
        return '';
    }
}

// 解析 KEY=VALUE 形式的配置文件 (/etc/openwrt_release)
function kvfile(path) {
    let rv = {};
    for (let line in split(readfile(path), '\n')) {
        let m = match(line, /^([A-Za-z_][A-Za-z0-9_]*)=(.*)$/);
        if (!m)
            continue;
        let v = m[2];
        let q = substr(v, 0, 1);
        if ((q == '"' || q == "'") && substr(v, length(v) - 1) == q)
            v = substr(v, 1, length(v) - 2);
        rv[m[1]] = v;
    }
    return rv;
}

function meminfo() {
    let rv = {};
    for (let line in split(readfile('/proc/meminfo'), '\n')) {
        let m = match(line, /^([A-Za-z_()0-9]+):\s+([0-9]+)/);
        if (m)
            rv[m[1]] = int(m[2]);
    }
    return rv;
}

// 文件系统用量 (KB), 供 LuCI 的 "Disk space"/"Temp space" 两行使用
function df_kb(path) {
    let p = null, out = '';
    try {
        p = fs.popen('df -kP ' + path);
        out = p ? (p.read('all') ?? '') : '';
    } catch (e) {
        out = '';
    }
    try { if (p) p.close(); } catch (e) { }

    let lines = split(trim(out), '\n');
    if (length(lines) < 2)
        return null;
    let f = split(trim(lines[1]), /[ \t]+/);
    if (length(f) < 4)
        return null;
    return { total: int(f[1]), used: int(f[2]) };
}

// 时区偏移(秒): TZ 环境变量由 startup.sh 注入, 用 date +%z 读取一次
function tz_offset() {
    let p = null, s = '';
    try {
        p = fs.popen('date +%z');
        s = p ? (p.read('all') ?? '') : '';
    } catch (e) {
        s = '';
    }
    try { if (p) p.close(); } catch (e) { }

    let m = match(trim(s), /^([+-])([0-9][0-9])([0-9][0-9])$/);
    if (!m)
        return 0;
    let v = int(m[2]) * 3600 + int(m[3]) * 60;
    return m[1] == '-' ? -v : v;
}

const release = kvfile('/etc/openwrt_release');
const TZ_OFFSET = tz_offset();
const KB = 1024;
const LOAD_SCALE = 65535;

function board_info() {
    return {
        kernel: trim(readfile('/proc/sys/kernel/osrelease')),
        // 容器 hostname 是 Docker ID, 这里固定为可读名称
        hostname: 'V9200-OpenWrt',
        model: 'ZTE V9200 (OpenWrt container)',
        system: 'x86_64',
        release: {
            distribution: release.DISTRIB_ID ?? 'OpenWrt',
            version: release.DISTRIB_RELEASE ?? '',
            revision: release.DISTRIB_REVISION ?? '',
            target: release.DISTRIB_TARGET ?? '',
            description: release.DISTRIB_DESCRIPTION ?? ''
        }
    };
}

function system_info() {
    let up = split(trim(readfile('/proc/uptime')), ' ');
    let la = split(trim(readfile('/proc/loadavg')), ' ');
    let mi = meminfo();
    let root = df_kb('/');
    let tmp = df_kb('/tmp');

    return {
        uptime: int((up[0] ?? 0) * 1),
        localtime: time() + TZ_OFFSET,
        load: [
            (la[0] ?? 0) * 1 * LOAD_SCALE,
            (la[1] ?? 0) * 1 * LOAD_SCALE,
            (la[2] ?? 0) * 1 * LOAD_SCALE
        ],
        memory: {
            total: (mi.MemTotal ?? 0) * KB,
            free: (mi.MemFree ?? 0) * KB,
            shared: (mi.Shmem ?? 0) * KB,
            buffered: (mi.Buffers ?? 0) * KB,
            cached: (mi.Cached ?? 0) * KB,
            available: (mi.MemAvailable ?? mi.MemFree ?? 0) * KB
        },
        swap: {
            total: (mi.SwapTotal ?? 0) * KB,
            free: (mi.SwapFree ?? 0) * KB
        },
        root: root ?? {},
        tmp: tmp ?? {}
    };
}

// uhttpd 的 /ubus 代理会追加 ubus_rpc_session, 必须声明, 否则 INVALID_ARGUMENT
const ARGS = { ubus_rpc_session: 'string' };

let conn = ubus.connect();

conn.publish('system', {
    board: { call: function(req) { return board_info(); }, args: ARGS },
    info:  { call: function(req) { return system_info(); }, args: ARGS }
});

printf('system-stub: published (kernel=%s tz_offset=%d)\n',
       trim(readfile('/proc/sys/kernel/osrelease')), TZ_OFFSET);

uloop.init();
uloop.run();
