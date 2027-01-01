/**
 * V9200 统一网关管理界面
 * 视觉采用经典工业 BMC/交换机风格，页面与数据按 V9200 实际能力建模。
 */
var currentPage = 'dashboard';
var refreshTimer = null;

// ---------- 主机表排序 ----------
// 排序只在前端做，不改后端顺序。选择存 localStorage：自动刷新会整页
// 重绘（REFRESH_MS 一次），状态必须活在模块变量里才能扛过重绘。
var HOST_SORT_KEY = 'v9200.hostSort';
var hostSort = 'default';
try { var _hs = localStorage.getItem(HOST_SORT_KEY); if (_hs) hostSort = _hs; } catch (e) {}

function setHostSort(v) {
    hostSort = v;
    try { localStorage.setItem(HOST_SORT_KEY, v); } catch (e) {}
    loadDashboard();
}

// IP 转 32 位整数，非法值排到最后
function ipNum(s) {
    var p = String(s || '').split('.');
    if (p.length !== 4) return 4294967295;
    var n = 0;
    for (var i = 0; i < 4; i++) {
        var v = parseInt(p[i], 10);
        if (isNaN(v) || v < 0 || v > 255) return 4294967295;
        n = n * 256 + v;
    }
    return n;
}

// 角色优先级：BMC 最前（最常用），未标注角色排最后
var ROLE_RANK = { bmc: 0, router: 1, ap: 2, server: 3, pc: 4 };
function roleRank(r) {
    var k = ROLE_RANK[r];
    return k === undefined ? 9 : k;
}

function hostSortCmp(a, b) {
    if (hostSort === 'ip') return ipNum(a.ip) - ipNum(b.ip);
    if (hostSort === 'host') {
        var ha = a.host ? a.host.toLowerCase() : '';
        var hb = b.host ? b.host.toLowerCase() : '';
        if (!ha !== !hb) return ha ? -1 : 1;      // 有主机名的在前
        return ha < hb ? -1 : ha > hb ? 1 : ipNum(a.ip) - ipNum(b.ip);
    }
    if (hostSort === 'online') {
        var oa = a.online ? 0 : 1, ob = b.online ? 0 : 1;
        return oa - ob || ipNum(a.ip) - ipNum(b.ip);
    }
    if (hostSort === 'role') {
        return roleRank(a.role) - roleRank(b.role) || ipNum(a.ip) - ipNum(b.ip);
    }
    return 0;   // default：保留后端顺序（在线优先 + IP）
}

var HOST_SORT_OPTS = [
    ['default', '默认（在线优先）'],
    ['ip',      'IP 升序'],
    ['host',    '主机名 A→Z'],
    ['role',    '角色优先（BMC→路由→AP→服务→PC）'],
    ['online',  '在线优先']
];

function hostSortBar() {
    var opts = HOST_SORT_OPTS.map(function(o) {
        return '<option value="' + o[0] + '"' +
               (hostSort === o[0] ? ' selected' : '') + '>' + esc(o[1]) + '</option>';
    }).join('');
    return '<div class="host-toolbar">' +
           '<label class="arp-form-label" for="host-sort">排序：</label>' +
           '<select id="host-sort" class="host-sort" onchange="setHostSort(this.value)">' +
           opts + '</select></div>';
}

var MENU = [
    {id: 'dashboard', label: 'Dashboard'},
    {id: 'ports',     label: 'Ports'},
    {id: 'switch',    label: 'Switch'},
    {id: 'network',   label: 'Network'},
    {id: 'dhcp',      label: 'DHCP'},
    {id: 'time',      label: 'Time / GNSS'},
    {id: 'services',  label: 'Services'},
    {id: 'security', label: 'Security'},
    {id: 'system',    label: 'System'}
];

var SIDEBAR = {
    dashboard: [
        {label: 'Overview'},
        {label: 'Port Summary', page: 'ports'},
        {label: 'Services', page: 'services'}
    ],
    ports:     [{label: 'All Interfaces'}],
    switch:    [{label: 'Core Switch Status'}, {label: 'MAC Table'}],
    network:   [{label: 'Interfaces'}, {label: 'Routes'}],
    dhcp:      [{label: 'Leases'}],
    time:      [{label: 'NTP Service'}, {label: 'Satellites'}],
    services:  [{label: 'Process Status'}],
    security:  [{label: '威胁情报 命中日志'}, {label: '命中用户'}],
    system:    [{label: 'Firmware'}, {label: 'Security'}]
};

// ---------- 基础 ----------
// 数据层约定:
//   api()     只读 GET; 失败返回 null, 原因写进 lastErr 供页面呈现
//   postApi() 写操作; 统一处理「会话过期 / 网络故障 / 业务错误」三类失败
// 旧实现把三类失败全压成 null, POST 侧更是各写一遍 fetch —— 会话过期时用户只
// 看到一句裸 "unauthorized", 不知道要重新登录。
var lastErr = null;
var redirecting = false;

function redirectLogin() {
    if (redirecting) return;            // 并发请求会同时失败, 只跳一次
    redirecting = true;
    showToast('登录已过期，正在跳转到登录页…', 'error');
    setTimeout(function() { window.location.href = '/login.html'; }, 800);
}

// 认证失败有两种表现: HTTP 401/403, 或 HTTP 200 + {"error":"unauthorized"}
// （CGI 侧 die_json 一律返回 200, 所以不能只看状态码）
function authFailed(r, d) {
    return r.status === 401 || r.status === 403 ||
           (d && d.error === 'unauthorized');
}

function api(url) {
    return fetch(url, {credentials: 'same-origin', cache: 'no-store'})
        .then(function(r) {
            return r.json().catch(function() { return {__badjson: 1}; })
                .then(function(d) {
                    if (authFailed(r, d)) { redirectLogin(); return null; }
                    // 非 200 且不是认证问题: 明确记下状态码, 别当成"没数据"
                    // 任何非 2xx 都算失败。旧写法只在响应不是 JSON 时才失败,
                    // 于是 500 + {"error":"..."} 会被当成正常数据往下传,
                    // 页面拿一个没有字段的对象去渲染 —— 表现为白屏或"全空",
                    // 而不是"取数失败"。
                    if (!r.ok) {
                        lastErr = 'HTTP ' + r.status + (d && d.error ? ' (' + d.error + ')' : '');
                        return null;
                    }
                    if (d && d.__badjson) {
                        // 网关重启中 uhttpd 可能返回 HTML 错误页
                        lastErr = '响应不是有效 JSON';
                        return null;
                    }
                    lastErr = null;
                    return d;
                });
        })
        .catch(function(e) {
            lastErr = '网络错误' + (e && e.message ? ': ' + e.message : '');
            return null;
        });
}

// POST 统一封装: params 为对象, 自动编码成 x-www-form-urlencoded。
// 返回 Promise<{ok:boolean, error?:string}> —— 调用方只需判断 d.ok。
function postApi(url, params) {
    var body = [];
    for (var k in params) {
        if (Object.prototype.hasOwnProperty.call(params, k)) {
            body.push(encodeURIComponent(k) + '=' + encodeURIComponent(params[k]));
        }
    }
    return fetch(url, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {'Content-Type': 'application/x-www-form-urlencoded'},
        body: body.join('&')
    }).then(function(r) {
        return r.json().catch(function() { return {__badjson: 1}; })
            .then(function(d) {
                if (authFailed(r, d)) {
                    redirectLogin();
                    return {ok: false, error: '登录已过期，请重新登录'};
                }
                if (d && d.__badjson) {
                    return {ok: false, error: '服务器返回了非 JSON 响应 (HTTP ' + r.status + ')'};
                }
                if (!d) return {ok: false, error: '服务器无响应'};
                // CGI 契约: 失败一律 {"error":"..."}, 成功各不相同
                //   /api/arp|dhcp -> {"ok":true,...}   /api/password -> {"status":"..."}
                // 故成功判据只能是"没有 error", 不能依赖 ok 字段存在。
                return {ok: !d.error, error: d.error || null, data: d};
            });
    }).catch(function() {
        return {ok: false, error: '网络错误，操作未生效'};
    });
}

function esc(s) {
    if (s === null || s === undefined) return '';
    var d = document.createElement('div');
    d.textContent = String(s);
    // textContent->innerHTML 只转 < > &，不转引号；本文件会把 esc() 结果
    // 放进 value="..." 这类属性里，必须补上引号转义（存储型 XSS）。
    return d.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// ---------- ARP 静态绑定 ----------
// POST /api/arp: bind|unbind。绑定 = 内核 NUD_PERMANENT 条目 + $DATA 持久化,
// 由 $DATA/bin/arp-static.sh 在启动时重放（容器 netns 重建后条目会丢）。
function arpAction(action, ip, mac) {
    var msg = action === 'bind'
        ? '将 ' + ip + ' 永久绑定到 ' + mac + '？\n（该地址的 ARP 应答将只认这个 MAC）'
        : action === 'del'
            ? '从 ARP 表删除 ' + ip + '？\n（条目会被清空，下次通信时重新学习）'
            : '解除 ' + ip + ' 的静态绑定？\n（条目恢复为普通动态 ARP）';
    if (!window.confirm(msg)) return;
    postApi('/api/arp', {action: action, ip: ip, mac: mac || ''})
      .then(function(d) {
          if (d.ok) {
              showToast((action === 'bind' ? '已绑定 ' : (action === 'del' ? '已删除 ' : '已解绑 ')) + ip, 'success');
          } else {
              showToast(d.error || '操作失败', 'error');
          }
          // 失败也重绘: 后台可能已经改了状态, 让界面回到真实值
          loadPage(currentPage);
      });
}

function arpManualBind() {
    var ipEl = document.getElementById('arp-ip');
    var macEl = document.getElementById('arp-mac');
    if (!ipEl || !macEl) return;
    var ip = ipEl.value.trim();
    var mac = macEl.value.trim();
    if (!/^192\.168\.10\.([1-9]|[1-9][0-9]|1[0-9][0-9]|2[0-4][0-9]|25[0-4])$/.test(ip)) {
        showToast('IP 必须是 192.168.10.1-254', 'error');
        return;
    }
    if (!/^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$/.test(mac)) {
        showToast('MAC 格式应为 xx:xx:xx:xx:xx:xx', 'error');
        return;
    }
    arpAction('bind', ip, mac.toLowerCase());
}

// ---------- DHCP 静态租约 ----------
// 静态租约存在 $DATA/etc/dhcp-hosts.conf，改完由 /api/dhcp 重启 dnsmasq。
// 生效时机是设备下次续租/重连，不是立即 —— 界面上要写明，别让用户以为没生效。
function dhcpStaticAction(mac, ip) {
    if (!window.confirm('删除 ' + mac + ' -> ' + ip + ' 的静态租约？\n（该设备下次请求时会重新落入动态地址池）')) return;
    postApi('/api/dhcp', {action: 'del', mac: mac})
      .then(function(d) {
          showToast(d.ok ? '已删除 ' + mac : (d.error || '操作失败'),
                    d.ok ? 'success' : 'error');
          loadPage(currentPage);
      });
}

function dhcpStaticAdd() {
    var ipEl = document.getElementById('dhcp-ip');
    var macEl = document.getElementById('dhcp-mac');
    var nameEl = document.getElementById('dhcp-name');
    if (!ipEl || !macEl || !nameEl) return;
    var ip = ipEl.value.trim();
    var mac = macEl.value.trim().toLowerCase();
    var name = nameEl.value.trim();

    if (!/^192\.168\.10\.([3-9]|[1-9][0-9]|1[0-9][0-9]|2[0-4][0-9]|25[0-4])$/.test(ip)) {
        showToast('IP 必须是 192.168.10.3-254（.1 是网关，.2 是交换机）', 'error');
        return;
    }
    if (!/^([0-9a-f]{2}:){5}[0-9a-f]{2}$/.test(mac)) {
        showToast('MAC 格式应为 xx:xx:xx:xx:xx:xx', 'error');
        return;
    }
    if (name && !/^[A-Za-z0-9._-]{1,32}$/.test(name)) {
        showToast('主机名只允许字母、数字、点、下划线和短横线（≤32）', 'error');
        return;
    }
    postApi('/api/dhcp', {action: 'add', ip: ip, mac: mac, name: name})
      .then(function(d) {
          showToast(d.ok ? '已添加静态租约 ' + ip : (d.error || '操作失败'),
                    d.ok ? 'success' : 'error');
          loadPage(currentPage);
      });
}

function showToast(msg, type) {
    var t = document.createElement('div');
    t.className = 'toast toast-' + (type || 'info');
    t.textContent = msg;
    document.body.appendChild(t);
    setTimeout(function() { t.remove(); }, 4000);
}

function closeModal() { document.getElementById('modal-overlay').style.display = 'none'; }

function modal(title, bodyHtml) {
    document.getElementById('modal-content').innerHTML =
        '<div class="modal-header">' + esc(title) +
        '<button class="modal-close" onclick="closeModal()">&times;</button></div>' +
        '<div class="modal-body">' + bodyHtml + '</div>';
    document.getElementById('modal-overlay').style.display = 'flex';
}

function title(icon, text) {
    return '<table border="0" cellpadding="0" cellspacing="0" style="width:100%"><tr>' +
        '<td width="16px"><span class="redarrow">&#9656;</span></td>' +
        '<td><div class="mtitle">' + esc(text) + '</div></td></tr>' +
        '<tr><td><br></td><td><br></td></tr><tr><td></td><td>';
}

function titleEnd() { return '</td></tr></table>'; }

function fieldset(legend, body) {
    return '<fieldset class="group"><legend class="legendcaption">' + esc(legend) + '</legend>' + body + '</fieldset><br>';
}

function kvRows(pairs) {
    return '<table class="port-table"><tbody>' + pairs.map(function(p) {
        return '<tr><td class="bold" style="width:150px"><label class="labelhead">' + esc(p[0]) + '</label></td>' +
               '<td><span class="labelhead">' + p[1] + '</span></td></tr>';
    }).join('') + '</tbody></table>';
}

function stateBadge(state) {
    var up = String(state).toUpperCase() === 'UP' || String(state).toUpperCase() === 'UNKNOWN';
    var cls = up ? 'badge-up' : 'badge-down';
    var dot = up ? 'status-up' : 'status-down';
    return '<span class="badge ' + cls + '"><span class="status-dot ' + dot + '"></span>' + esc(state) + '</span>';
}

function fmtRate(mbps) {
    var v = parseFloat(mbps);
    if (!v || v < 0.01) return '0';
    if (v >= 1000) return (v / 1000).toFixed(2) + ' Gbps';
    if (v >= 1) return v.toFixed(1) + ' Mbps';
    return (v * 1000).toFixed(0) + ' Kbps';
}

// 页面级失败占位。
// 旧行为: api() 失败返回 null, 各 loadX 直接 `if (!d) return;` —— 页面保持
// 上一次的画面(或留空), 用户看到的是"没变化"而不是"取数失败"。sensors 失败
// 会被渲染成空表, health 失败会被当成 status=ok, 都是**假状态**。
function renderError(page, what) {
    if (currentPage !== page) return;      // 迟到的失败响应不要抢新页面
    var el = document.getElementById('main-content');
    if (!el) return;
    el.innerHTML = title('', what) +
        '<table cellspacing="0" cellpadding="0" border="0" width="100%"><tr><td>' +
        fieldset('数据获取失败',
            '<p style="color:#cc0000;margin:4px 0"><b>' + esc(lastErr || '接口无响应') + '</b></p>' +
            '<p style="font-size:9px;color:#666;margin:4px 0">' +
            '自动刷新会在下一轮重试（10 秒）。若持续失败，请先确认到网关的连通性；' +
            '登录过期会自动跳转登录页。</p>' +
            '<div style="margin-top:8px">' +
            '<button class="btn btn-sm btn-primary" onclick="loadPage(\'' + page + '\')">立即重试</button></div>') +
        '</td></tr></table>' + titleEnd();
}

// 累计字节 (sysfs /statistics/rx_bytes|tx_bytes, 自开机起计数)
function fmtBytes(b) {
    b = Number(b) || 0;
    if (b < 1024) return b + ' B';
    var u = ['KB', 'MB', 'GB', 'TB', 'PB'], i = -1;
    do { b /= 1024; i++; } while (b >= 1024 && i < u.length - 1);
    return b.toFixed(b >= 100 ? 0 : (b >= 10 ? 1 : 2)) + ' ' + u[i];
}

// ---------- 流量行 ----------
// 当前速率由 /api/ports 服务端算 (两次采样差 / 时间差), 前端只负责显示。
// 累计量取 sysfs 计数器, 重启容器/重启设备会归零 (接口重建即归零)。
// 单独成函数是为了 5 秒局部刷新能只重绘这一行, 不重建整页 (否则正在填的表单会被清掉)。
function ioInner(map, iface) {
    var p = map && map[iface];
    if (!p) return '<span class="pm-io-na">无统计</span>';
    // 错/丢计数从主面板移走：累计丢弃量单调递增且常年非零（如 LMT 口 12 万），
    // 挂在首页只会变成一块常亮的红字噪声。需要时到 Interfaces / Ports 页看。
    return '<span class="pm-io-rate">↓ ' + fmtRate(p.rx_mbps) +
           ' &nbsp; ↑ ' + fmtRate(p.tx_mbps) + '</span>' +
           '<span class="pm-io-sum">RX ' + fmtBytes(p.rx) + ' · TX ' + fmtBytes(p.tx) +
           '</span>';
}

// ---------- 菜单 ----------
function buildMenubar() {
    var html = '';
    MENU.forEach(function(m) {
        html += '<div class="menubar-item" data-page="' + m.id + '" onclick="loadPage(\'' + m.id + '\')">' +
                '<span style="font-size:8px;opacity:.75">&#9642;</span> ' + m.label + '</div>';
    });
    html += '<div class="menubar-right">' +
        '<span class="topmenu_text" id="header-info">--</span>' +
        '<span style="color:#fff;margin:0 8px">|</span>' +
        '<a href="#" class="topmenu_text" onclick="doLogout();return false">' +
        '&#x23FB; 退出</a></div>';
    document.getElementById('menubar').innerHTML = html;
}

function buildSidebar(page) {
    var items = SIDEBAR[page] || [];
    var html = '';
    items.forEach(function(it, i) {
        var active = (i === 0) ? ' active' : '';
        var onclick = it.page ? 'loadPage(\'' + it.page + '\')' : 'loadPage(\'' + page + '\')';
        html += '<div class="sidebar-header' + active + '" onclick="' + onclick + '">' + esc(it.label) + '</div>';
    });
    document.getElementById('sidebar-menu').innerHTML = html;
}

function updateHeader() {
    api('/api/system').then(function(d) {
        if (!d) return;
        var el = document.getElementById('header-info');
        if (el) el.textContent = d.hostname + ' | ' + d.uptime + ' | ' + d.now;
    });
}

function doLogout() {
    fetch('/api/logout', {method: 'POST', credentials: 'same-origin'})
        .then(function() { window.location.href = '/login.html'; });
}

function loadPage(page) {
    currentPage = page;
    var items = document.querySelectorAll('.menubar-item');
    for (var i = 0; i < items.length; i++) {
        items[i].classList.toggle('active', items[i].dataset.page === page);
    }
    buildSidebar(page);
    switch (page) {
        case 'dashboard': loadDashboard(); break;
        case 'ports':     loadPorts(); break;
        case 'switch':    loadSwitch(); break;
        case 'network':   loadNetwork(); break;
        case 'dhcp':      loadDhcp(); break;
        case 'time':      loadTime(); break;
        case 'services':  loadServices(); break;
        case 'security': loadSecurity(); break;
        case 'system':    loadSystem(); break;
    }
}

// ---------- 自动刷新（带表单保护） ----------
// 旧实现每 10 s 调 loadPage(currentPage) 整页重绘, 正在填的 ARP/DHCP/上游网络
// 表单会被清空 —— 输入超过 10 秒就永远填不完。现在:
//   1) 页面里有未提交的输入(与渲染时的基线不同) -> 本轮跳过重绘, 顶栏提示暂停
//   2) 标签页不可见时不刷新(省 CPU, 也避免后台堆积请求)
//   3) 刷新只读取当前页, 且各页自身做 currentPage 守卫, 迟到的响应不会覆盖新页
var formBaseline = '';
var refreshPaused = false;
var REFRESH_MS = 10000;

// 只统计用户可编辑的控件; hidden 不参与(它们由程序写入, 会误判为脏)
function formSnapshot() {
    var els = document.querySelectorAll('#main-content input, #main-content select, #main-content textarea');
    var a = [];
    for (var i = 0; i < els.length; i++) {
        var e = els[i];
        if (e.type === 'hidden') continue;
        a.push(e.id + '|' + ((e.type === 'checkbox' || e.type === 'radio') ? (e.checked ? 1 : 0) : e.value));
    }
    return a.join('\u0001');
}

// 整页重绘后重置基线。用 MutationObserver 而不是在每个 loadX 里手工调用,
// 这样以后新增页面不会被漏掉。
function watchForms() {
    var root = document.getElementById('main-content');
    if (!root || root.getAttribute('data-watch') === '1') return;
    root.setAttribute('data-watch', '1');
    var mo = new MutationObserver(function() { formBaseline = formSnapshot(); });
    mo.observe(root, {childList: true, subtree: false});
    formBaseline = formSnapshot();
}

function setRefreshState(paused) {
    refreshPaused = paused;
    var el = document.getElementById('refresh-state');
    if (!el) return;
    el.className = 'refresh-state ' + (paused ? 'paused' : 'ok');
    el.textContent = paused ? '已暂停刷新（正在填写）' : '自动刷新 ' + (REFRESH_MS / 1000) + 's';
}

function refreshCurrentPage() {
    if (document.hidden) return;                 // 后台标签页不拉数据
    if (formBaseline && formSnapshot() !== formBaseline) {
        setRefreshState(true);
        return;
    }
    setRefreshState(false);
    loadPage(currentPage);
}

function startAutoRefresh() {
    if (refreshTimer) clearInterval(refreshTimer);
    watchForms();
    refreshTimer = setInterval(function() {
        refreshCurrentPage();
        updateHeader();
    }, REFRESH_MS);
}

// ---------- 流量 5 秒局部刷新 ----------
// 只重写 #pmio-* 这几行 (当前速率 + 累计), 不触碰整页 DOM, 因此即使有人正在
// 填表也不会被打断。速率由 /api/ports 的两次采样差得出, 前端无需保存基线。
function renderSensorRows(sen) {
    var sRows = '';
    if (sen && sen.sensors) {
        for (var k in sen.sensors) {
            var s = sen.sensors[k];
            if (!s || s.value === null || s.value === undefined) continue;
            var c = '#1f1f1f';
            if (s.unit === 'C') {
                if (k.indexOf('CPU') >= 0) {
                    c = s.value > 95 ? '#cc0000' : s.value > 88 ? '#ff9900' : '#009900';
                } else {
                    c = s.value > 70 ? '#cc0000' : s.value > 60 ? '#ff9900' : '#009900';
                }
            }
            if (s.unit === '%') c = s.value > 90 ? '#cc0000' : s.value > 75 ? '#ff9900' : '#009900';
            sRows += '<tr><td align="right" class="bold" style="padding-right:8px"><label class="labelhead">' + esc(k) + '</label></td>' +
                     '<td><span class="labelhead" style="color:' + c + ';font-weight:bold">' + s.value + ' ' + esc(s.unit) + '</span></td></tr>';
        }
    }
    return sRows;
}

function fmtWithPct(o) {
    if (!o || (!o.text && o.pct === undefined)) return '<span style="color:#888">未采集</span>';
    return esc(o.text || '—') + (o.pct === undefined ? '' : ' (' + o.pct + '%)');
}

var trafficTimer = null;
function startTrafficPoll() {
    if (trafficTimer) clearInterval(trafficTimer);
    trafficTimer = setInterval(function() {
        if (document.hidden || currentPage !== 'dashboard') return;
        api('/api/ports').then(function(d) {
            if (!d || !d.ports || currentPage !== 'dashboard') return;
            var m = {};
            d.ports.forEach(function(p) { m[p.iface] = p; });
            ['eth19', 'eth18', 'eth7', 'eth100', 'wan100', 'eth16', 'mv-ow'].forEach(function(f) {
                var el = document.getElementById('pmio-' + f);
                if (el) el.innerHTML = ioInner(m, f);
            });
        });
        api('/api/sensors').then(function(sen) {
            if (!sen || !sen.sensors || currentPage !== 'dashboard') return;
            var sb = document.getElementById('dash-sensors-body');
            if (sb) sb.innerHTML = renderSensorRows(sen);
        });
        api('/api/system').then(function(sys) {
            if (!sys || currentPage !== 'dashboard') return;
            var el;
            if ((el = document.getElementById('dash-sys-uptime'))) el.textContent = sys.uptime || '—';
            if ((el = document.getElementById('dash-sys-now'))) el.textContent = sys.now || '—';
            if ((el = document.getElementById('dash-res-load'))) el.textContent = sys.load || '—';
            if ((el = document.getElementById('dash-res-mem'))) el.innerHTML = fmtWithPct(sys.memory);
            if ((el = document.getElementById('dash-res-disk'))) el.innerHTML = fmtWithPct(sys.disk);
            if ((el = document.getElementById('dash-res-power'))) {
                el.textContent = sys.power_online ? (sys.voltage_v + ' V / ' + sys.power_w + ' W') : '未采集';
            }
        });
    }, 5000);
}

// ---------- Dashboard ----------
function loadDashboard() {
    Promise.all([api('/api/system'), api('/api/sensors'), api('/api/health'),
                 api('/api/ports'), api('/api/neigh'), api('/api/faults'), api('/api/gnss'),
                 api('/api/usb')])
    .then(function(r) {
        var sys = r[0], sen = r[1], health = r[2] || {}, ports = r[3] || {}, neigh = r[4] || {};
        var faults = r[5] || {}, gnss = r[6] || {}, usb = r[7] || {};
        if (!sys) { renderError('dashboard', 'System Information'); return; }
        if (currentPage !== 'dashboard') return;   // 页面已切换, 丢弃迟到响应

        var sRows = renderSensorRows(sen);

        var sysRows = [
            ['Hostname',    '<b>' + esc(sys.hostname) + '</b>'],
            ['Model',       esc(sys.model)],
            ['Firmware',    esc(sys.distribution) + ' ' + esc(sys.version)],
            ['Kernel',      esc(sys.kernel)],
            ['Uptime',      '<span id="dash-sys-uptime">' + esc(sys.uptime) + '</span>'],
            ['Current Time', '<span id="dash-sys-now">' + esc(sys.now) + '</span>']
        ];

        var mem = sys.memory || {}, dsk = sys.disk || {};
        var resRows = [
            ['CPU Load',  '<span id="dash-res-load">' + esc(sys.load || '—') + '</span>'],
            ['Memory',    '<span id="dash-res-mem">' + fmtWithPct(mem) + '</span>'],
            ['Disk /data', '<span id="dash-res-disk">' + fmtWithPct(dsk) + '</span>'],
            ['Power',     '<span id="dash-res-power">' + (sys.power_online ? sys.voltage_v + ' V / ' + sys.power_w + ' W' : '未采集') + '</span>']
        ];

        // ===== 状态灯映射 (2026-11-04 三次修正, 以肉眼验收为准) =====
        // 逐帧实测 (25x25, GDI+ SelectActiveFrame, 中心 5x5 均值):
        //   green_0 1 帧 (118,155,25) 深绿、无高光   amber_0 (198,162,13)
        //   green_1 2 帧 浅(184,211,117) <-> 深     blue_0  (60,146,181)
        //   green_2 1 帧 (184,211,117) 发白、带高光  blue_2  (144,203,235)
        // 实测用户观感: _0 是**暗**的，_2 才是**亮**的 —— 深色球是高光被
        // 吞掉的熄灭态, 发白带高光的才是点亮态。上一版按饱和度反推, 把
        // 常亮/常灭判反了, 用户看到的仍是"绿灯不亮"。
        // 本套图的编码因此是: 0 = 常灭, 1 = 闪烁动画, 2 = 常亮。
        //   ok       -> 绿常亮, 琥珀灭, 识别灭
        //   warning  -> 琥珀常亮, 绿灭
        //   critical -> 琥珀闪烁, 绿灭 (本套图没有红灯, 用闪烁区分严重度)
        //   unknown  -> 全灭, 只靠右侧文字 (取不到健康数据时不能假装健康)
        var st = health.status || 'unknown';   // 取不到状态时不能假装 ok
        var LED_ON = '2', LED_BLINK = '1', LED_OFF = '0';
        var green = st === 'ok' ? LED_ON : LED_OFF;
        var amber = st === 'warning' ? LED_ON
                  : st === 'critical' ? LED_BLINK : LED_OFF;
        var blue  = LED_OFF;                   // BMC 识别灯, 不表达健康度
        var healthTxt = st === 'ok' ? '正常'
                      : st === 'warning' ? '告警'
                      : st === 'critical' ? '严重' : '未知';
        var healthColor = st === 'ok' ? '#009900'
                        : st === 'warning' ? '#ff9900' : '#cc0000';

        // ---------- 面板口方格 (BMC 风格) ----------
        // 固定顺序: ETH1 ETH2 ETH3 ETH4 ETH5 LMT GNSS —— 与设备丝印一致。
        // 之前直接用 /api/ports 的枚举顺序, 会把 ETH2 排在 ETH1 前面, 且把
        // br-lan/tun0/veth 混进"接口"里; 这些是逻辑口, 不属于面板。
        // ETH3/ETH4 在宿主 netns, 容器 /sys 看不到, 链路状态取 faultd 的
        // PanelPoller 快照 (run/faults.json 的 checks.panel, 最长 60 s 旧)。
        var pm = {};
        (ports.ports || []).forEach(function(p) { pm[p.iface] = p; });
        function pmSpeed(iface, fallback) {
            var p = pm[iface];
            var v = (p && p.speed) || 0;
            if (!v && fallback) { var q = pm[fallback]; v = (q && q.speed) || 0; }
            return v;
        }
        function pmUp(iface) {
            var p = pm[iface];
            if (!p) return false;
            var s = String(p.state || '').toUpperCase();
            return s === 'UP' || s === 'UNKNOWN';
        }
        function gbps(v) {
            return v > 0 ? (v >= 1000 ? (v / 1000) + ' Gbps' : v + ' Mbps') : '—';
        }
        // BMC 风格: 状态只用方块 LED 表达 (绿=UP / 红=DOWN / 琥珀=注意),
        // 整块不染色; 标题条灰色渐变, 数值等宽字体。state='warn' 时用琥珀灯。
        function pmTile(name, cap, up, speedTxt, sub, state, io) {
            var cls = up ? 'pm-up' : 'pm-down';
            if (state === 'warn') cls = 'pm-warn';
            return '<div class="pm-tile ' + cls + '">' +
                '<div class="pm-head"><span>' + name + '</span><span>' + cap + '</span></div>' +
                '<div class="pm-body"><div class="pm-line"><span class="pm-led"></span>' +
                '<span class="pm-speed">' + speedTxt + '</span></div>' +
                (io ? '<div class="pm-io" id="pmio-' + io + '">' + ioInner(pm, io) + '</div>' : '') +
                '<div class="pm-sub" title="' + sub + '">' + sub + '</div></div></div>';
        }
        function panelState(v) {
            // faultd 的值形如 "up/br-lan" / "down/unbridged"
            var s = String(v || '');
            var br = s.split('/')[1] || '';
            if (br === 'unbridged') br = '未接入网桥';
            else if (br === '?') br = '状态未知';
            else if (!br) br = '未纳入检测';
            return { up: s.indexOf('up') === 0, bridge: br };
        }

        var p3 = panelState((faults.checks && faults.checks.panel || {}).ETH3);
        var p4 = panelState((faults.checks && faults.checks.panel || {}).ETH4);
        var e1 = pmUp('eth19'), e2 = pmUp('eth18');
        var e3 = pm['eth7'] ? pmUp('eth7') : p3.up;
        var e4 = pm['eth100'] ? pmUp('eth100') : p4.up;
        // WAN 已从 eth16.16(VLAN16) 迁到 macvlan wan100 (2026-11-04)。
        // 旧写法优先找 eth16.16, 该设备已被 nat-up.sh 主动删除, 于是永远落到
        // 父口 eth16 —— 父口在 macvlan 下不承载业务流量, 速率会恒为 0。
        var wanIf = pm['wan100'] ? 'wan100' : 'eth16';
        var e5 = pmUp(wanIf), lmt = pmUp('mv-ow');
        var gnssOk = gnss.online !== false && Number(gnss.ant) === 1;
        var gnssWarn = !gnssOk && gnss.online !== false;

        // USB-C: 外部设备 (内部 Virtium 启动盘已在后端排除)
        var usbOn = Number(usb.present) === 1;
        var usbMounted = Number(usb.mounted) === 1;
        var usbSpeedTxt = '—';
        if (usbOn) {
            var sm = Number(usb.speed_mbps) || 0;
            usbSpeedTxt = sm > 0 ? (sm >= 1000 ? (sm / 1000) + ' Gbps' : sm + ' Mbps') : '已连接';
        }
        var usbSub = '未接入';
        if (usbOn) {
            usbSub = (usb.product || usb.dev || 'USB 设备') +
                     (usb.size && usb.size !== '0 B' ? ' · ' + usb.size : '') +
                     (usbMounted ? ' · 已挂载' : ' · 未挂载');
        }

        // 第 7 参数 = 流量统计所依据的 netdev。ETH1-ETH4 均已接入容器 br-lan,
        // 统一显示标准 LAN 业务与实时速率 (若重启初期尚未迁入容器则回退 faultd 探测态)。
        var tiles =
            pmTile('ETH1', '25G/10G', e1, e1 ? gbps(pmSpeed('eth19')) : '—', 'LAN 业务', '', 'eth19') +
            pmTile('ETH2', '25G/10G', e2, e2 ? gbps(pmSpeed('eth18')) : '—', 'LAN 业务', '', 'eth18') +
            pmTile('ETH3', '100G', e3, e3 ? gbps(pmSpeed('eth7') || 100000) : '—',
                   pm['eth7'] ? 'LAN 业务' : (p3.bridge ? esc(p3.bridge) : '未接入网桥'),
                   '', pm['eth7'] ? 'eth7' : '') +
            pmTile('ETH4', '100G', e4, e4 ? gbps(pmSpeed('eth100') || 100000) : '—',
                   pm['eth100'] ? 'LAN 业务' : (p4.bridge ? esc(p4.bridge) : '未接入网桥'),
                   '', pm['eth100'] ? 'eth100' : '') +
            pmTile('ETH5', '1G', e5, e5 ? gbps(pmSpeed(wanIf, 'eth16')) : '—', 'WAN 上行', '', wanIf) +
            pmTile('LMT', '1G', lmt, lmt ? gbps(pmSpeed('mv-ow')) : '—', '管理口', '', 'mv-ow') +
            pmTile('GNSS', '天线', gnssOk, gnssOk ? '正常' : (gnss.online === false ? '无数据' : '异常'),
                   (gnss.sat_count || 0) + ' 星' +
                   (gnss.cno_avg ? ' · CNO ' + gnss.cno_avg : ''),
                   gnssWarn ? 'warn' : '') +
            pmTile('USB-C', 'USB 3.0', usbOn, usbSpeedTxt, esc(usbSub),
                   usbOn && !usbMounted ? 'warn' : '');

        var up = (e1 ? 1 : 0) + (e2 ? 1 : 0) + (e3 ? 1 : 0) + (e4 ? 1 : 0) +
                 (e5 ? 1 : 0) + (lmt ? 1 : 0);

        // 主机表 (ARP + DHCP): 主机名 / MAC / IP / 绑定 / 在线
        // "绑定"与"在线"是两个独立维度: 静态绑定 (NUD_PERMANENT) 只是
        // 把 IP 固定到某个 MAC, 内核永不探测它, 因此绑定与否不代表在线。
        // 绑定设备的在线由 arp_probe.sh 主动 ARP 探测得出; 非绑定设备
        // 仍依据 ARP 邻居表, 静默超过 60 秒条目被回收后显示离线,
        // STALE 标"是"但带"待确认"提示。
        var neighRows = '';
        (neigh.hosts || []).slice().sort(hostSortCmp).forEach(function(h) {
            var st = String(h.state || '').toUpperCase();
            var bound = (st === 'PERMANENT');
            // 绑定与在线分开两列：PERMANENT 条目本身不代表在线，
            // 其 online 由 arp_probe.sh 的主动 ARP 探测结果决定。
            var bindCell = bound
                ? '<span style="color:#009900;font-weight:bold">是</span>'
                : '<span style="color:#999">否</span>';
            var onlineCell = h.online
                ? (st === 'STALE'
                    ? '<span style="color:#b06f00;font-weight:bold" title="ARP 条目为 STALE，尚未复核">是</span>'
                    : '<span style="color:#009900;font-weight:bold">是</span>')
                : '<span style="color:#cc0000;font-weight:bold">否</span>';
            // 参数放进 data-*，避免在 onclick 里拼接用户可控字符串
            var opCell = bound
                ? '<button class="btn-mini" data-ip="' + esc(h.ip) + '" data-mac="' + esc(h.mac) +
                  '" onclick="arpAction(\'unbind\',this.dataset.ip,this.dataset.mac)">解绑</button>'
                : '<button class="btn-mini" data-ip="' + esc(h.ip) + '" data-mac="' + esc(h.mac) +
                  '" onclick="arpAction(\'bind\',this.dataset.ip,this.dataset.mac)">绑定</button>' +
                  ' <button class="btn-mini" data-ip="' + esc(h.ip) +
                  '" onclick="arpAction(\'del\',this.dataset.ip)">删除</button>';
            // 无线判定由后端给出 (拓扑判据: 是否经桥接 AP 上行), 前端只负责着色
            var ROLE_TAG = {
                bmc:    ['#b71c1c', 'BMC'],
                router: ['#0d47a1', '路由'],
                ap:     ['#00695c', 'AP'],
                server: ['#4a148c', '服务'],
                pc:     ['#37474f', 'PC']
            }[h.role] || null;

            var WIFI_TAG = {
                wifi:  ['#6a1b9a', '无线',     '判据: ' + (h.wifi_why || '经 AP 上行')],
                maybe: ['#b06f00', '疑似无线', '判据: ' + (h.wifi_why || '本地管理 MAC')],
                ap:    ['#00695c', 'AP',       '判据: ' + (h.wifi_why || '桥接型 AP 自身')],
                wired: ['#555555', '有线',     '']
            }[h.wifi] || ['#555555', '有线', ''];
            var wifiCell = '<span style="color:' + WIFI_TAG[0] + ';font-weight:bold"' +
                (WIFI_TAG[2] ? ' title="' + esc(WIFI_TAG[2]) + '"' : '') + '>' +
                WIFI_TAG[1] + '</span>';
            var rowStyle = (h.wifi === 'wifi')  ? ' style="background:#f6eefb"'
                         : (h.wifi === 'maybe') ? ' style="background:#fdf6e6"'
                         : (h.wifi === 'ap')    ? ' style="background:#e6f4f2"' : '';
            neighRows += '<tr' + rowStyle + '>' +
                '<td>' + (h.host ? esc(h.host) : '<span style="color:#999">-</span>') +
                    (ROLE_TAG ? ' <span style="background:' + ROLE_TAG[0] + ';color:#fff;' +
                        'font-size:9px;padding:1px 4px;border-radius:3px;font-weight:bold"' +
                        ' title="设备角色（来自 ARP 静态绑定表第三列）">' + ROLE_TAG[1] + '</span>' : '') + '</td>' +
                '<td>' + wifiCell + '</td>' +
                '<td style="font-size:9px">' + esc(h.mac) + '</td>' +
                '<td><b>' + esc(h.ip) + '</b></td>' +
                '<td>' + bindCell + '</td>' +
                '<td>' + onlineCell + '</td>' +
                '<td style="font-size:9px">' + esc(h.dev || '-') + '</td>' +
                '<td style="white-space:nowrap">' + opCell + '</td>' +
                '</tr>';
        });
        if (!neighRows) {
            neighRows = '<tr><td colspan="8" class="empty-hint">暂无主机条目</td></tr>';
        }

        var html = title('', 'System Information') +
            '<table cellspacing="0" cellpadding="0" border="0" width="100%"><tr><td>' +
            fieldset('System Information', kvRows(sysRows.concat([
                ['Overall Health', '<span style="cursor:pointer" onclick="showHealth()" title="点击查看明细">' +
                    '<span class="led-ind led-green-' + green + '" title="健康"></span>' +
                    '<span class="led-ind led-amber-' + amber + '" title="告警"></span>' +
                    '<span class="led-ind led-blue-' + blue + '" title="识别灯"></span>' +
                    '<b style="margin-left:8px;color:' + healthColor + '">' + healthTxt + '</b></span>']
            ]))) +
            fieldset('Resources', kvRows(resRows)) +
            fieldset('Sensors', '<table class="port-table"><tbody id="dash-sensors-body">' + sRows + '</tbody></table>') +
            fieldset('Interfaces (' + up + ' / 6 UP)',
                '<div class="pm-panel"><div class="pm-grid">' + tiles + '</div></div>' +
                '<p style="margin:6px 0 0 0;font-size:9px;color:#888">' +
                '按设备丝印顺序排列；ETH1–ETH4 均为标准 LAN 口（ASIC 硬件直通 + 网桥端口隔离防回灌）；' +
                'USB-C 需宿主挂载后才会显示“已挂载”。</p>') +
            fieldset('Hosts / ARP (' + (neigh.online || 0) + ' online / ' + (neigh.count || 0) + ' total)',
                hostSortBar() +
                '<table class="port-table"><thead><tr><th>Hostname</th><th>连接</th><th>MAC</th><th>IP</th><th>绑定</th><th>在线</th><th>Interface</th><th>操作</th></tr></thead><tbody>' +
                neighRows + '</tbody></table>' +
                '<div class="arp-form">' +
                '<span class="arp-form-label">静态绑定：</span>' +
                '<input id="arp-ip" type="text" maxlength="15" placeholder="192.168.10.x" autocomplete="off">' +
                '<input id="arp-mac" type="text" maxlength="17" placeholder="aa:bb:cc:dd:ee:ff" autocomplete="off">' +
                '<button class="btn-mini" onclick="arpManualBind()">绑定</button>' +
                '</div>' +
                '<p style="margin-top:6px;font-size:9px;color:#888">' +
                '「绑定」= 静态 ARP 条目，「在线」= 实际可达：非绑定设备依据 ARP 邻居表' +
                '（静默超过 60 秒条目会被内核回收，此时显示离线，STALE 表示条目尚在但未复核）；' +
                '绑定设备由后台每 30 秒主动发 ARP 探测判定。两者互不影响，绑定但离线的设备同样列出。' +
                '绑定后该 IP 的 ARP 应答只认指定 MAC，可用于防止 IP 冲突或 ARP 欺骗；' +
                '绑定关系在重启后自动恢复。「删除」只清掉当前邻居条目，下次通信时重新学习。</p>' +
                '<p style="margin-top:4px;font-size:9px;color:#888">' +
                '<b style="color:#6a1b9a">无线</b> = 经无线 AP 上行（硬判据：该 AP 用自身 MAC 代其应答 ARP，' +
                '或交换机端口上同时学到多台设备）；' +
                '<b style="color:#b06f00">疑似无线</b> = 使用本地管理（随机）MAC 但无端口证据；' +
                '<b style="color:#00695c">AP</b> = 桥接型 AP 自身；其余为<b style="color:#555">有线</b>。' +
                'V9200 无 802.11 接口，故按拓扑推断而非直接读无线帧。</p>') +
            '</td></tr></table>' + titleEnd();

        document.getElementById('main-content').innerHTML = html;
    });
}

function showHealth() {
    api('/api/health').then(function(h) {
        if (!h) return;
        var label = h.status === 'ok'
            ? '<span style="color:#009900;font-weight:bold">正常</span>'
            : h.status === 'warning'
                ? '<span style="color:#ff9900;font-weight:bold">告警</span>'
                : '<span style="color:#cc0000;font-weight:bold">严重</span>';
        var issues = (h.issues && h.issues.length)
            ? '<ul style="margin:4px 0;padding-left:18px">' + h.issues.map(function(i) { return '<li>' + esc(i) + '</li>'; }).join('') + '</ul>'
            : '<p style="color:#009900">未发现问题。</p>';
        modal('健康状态', kvRows([
            ['状态', label],
            ['CPU 温度', h.temp_c + ' °C'],
            ['物理口', h.ports_up + ' / ' + h.ports_total + ' UP'],
            ['检查时间', esc(h.timestamp)]
        ]) + '<div style="margin-top:8px">' + issues + '</div>');
    });
}

// ---------- Ports ----------
function renderOpticalPanel(opt) {
    if (!opt || !opt.ports || !opt.ports.length) return '';
    var rows = opt.ports.map(function(p) {
        var phy = (p.ifmode || '-') +
                  (p.speed ? ' · ' + p.speed : (p.speed_cfg ? ' · ' + p.speed_cfg : '')) +
                  (p.fec ? ' · ' + p.fec : '');
        var badge = p.inserted
            ? '<span class="opt-badge in">在位</span>'
            : '<span class="opt-badge out">未插模块</span>';
        var vend = p.inserted
            ? (esc(p.vendor || '-') + (p.pn ? ' · ' + esc(p.pn) : ''))
            : '<span style="color:#888">—</span>';
        var snMed = p.inserted
            ? ('<span class="mono-sm">' + esc(p.sn || '-') + '</span>' +
               (p.media ? ' <span style="color:#49535c">· ' + esc(p.media) + '</span>' : ''))
            : '<span style="color:#888">—</span>';
        var ddm;
        if (!p.inserted) {
            ddm = '<span style="color:#888">—</span>';
        } else if (p.has_ddm) {
            var parts = [];
            if (p.temp_c !== null && p.temp_c !== undefined) parts.push(Number(p.temp_c).toFixed(1) + ' °C');
            if (p.tx_dbm !== null && p.tx_dbm !== undefined) parts.push('TX ' + Number(p.tx_dbm).toFixed(1) + ' dBm');
            if (p.rx_dbm !== null && p.rx_dbm !== undefined) parts.push('RX ' + Number(p.rx_dbm).toFixed(1) + ' dBm');
            if (p.bias_ma !== null && p.bias_ma !== undefined) parts.push(Number(p.bias_ma).toFixed(1) + ' mA');
            ddm = '<span class="mono-sm">' + esc(parts.join(' · ') || '-') + '</span>';
        } else {
            ddm = '<span style="color:#6c7680">无源铜缆 (无 DDM)</span>';
        }
        return '<tr>' +
            '<td><b>' + esc(p.name) + '</b></td>' +
            '<td class="mono-sm">' + esc(p.cage) + '<div style="color:#6c7680">' + esc(p.phy_lane) + '</div></td>' +
            '<td class="mono-sm">' + esc(phy) + '</td>' +
            '<td>' + badge + '</td>' +
            '<td>' + vend + '</td>' +
            '<td>' + snMed + '</td>' +
            '<td>' + ddm + '</td>' +
            '</tr>';
    }).join('');
    return fieldset('Optical Transceivers &amp; SerDes (E822-X)',
        '<table class="port-table"><thead><tr>' +
        '<th>端口</th><th>封装 / 通道</th><th>SerDes / FEC</th><th>模块状态</th>' +
        '<th>厂商 / 型号</th><th>序列号 / 介质</th><th>DDM 遥测</th>' +
        '</tr></thead><tbody>' + rows + '</tbody></table>');
}

function loadPorts() {
    Promise.all([api('/api/ports'), api('/api/optical')]).then(function(res) {
        var d = res[0], opt = res[1];
        if (!d) { renderError('ports', 'Interfaces / Ports'); return; }
        if (currentPage !== 'ports') return;
        var rows = (d.ports || []).filter(function(p) { return p.iface !== 'lo'; }).map(function(p) {
            // 100 Mbps 口曾显示成 "0.1 Gbps" —— 千兆以上才换算
            var spd = p.speed > 0
                ? (p.speed >= 1000 ? (p.speed / 1000) + ' Gbps' : p.speed + ' Mbps')
                : '-';
            // 错/丢累计量放在这一页: 首页只留速率, 免得一块常亮红字
            var bad = (Number(p.rx_errors) || 0) + (Number(p.tx_errors) || 0) +
                      (Number(p.rx_dropped) || 0) + (Number(p.tx_dropped) || 0);
            return '<tr>' +
                '<td><b>' + esc(p.name) + '</b></td>' +
                '<td style="font-size:9px;color:#555">' + esc(p.iface) + '</td>' +
                '<td>' + esc(p.role) + '</td>' +
                '<td>' + stateBadge(p.state) + '</td>' +
                '<td>' + esc(spd) + '</td>' +
                '<td style="font-size:9px">' + esc(p.mac) + '</td>' +
                '<td style="font-size:9px">' + esc(p.ips || '-') + '</td>' +
                '<td>' + fmtRate(p.rx_mbps) + '</td>' +
                '<td>' + fmtRate(p.tx_mbps) + '</td>' +
                '<td>' + (bad > 0
                    ? '<span style="color:#cc0000">' + bad + '</span>'
                    : '<span style="color:#888">0</span>') + '</td>' +
                '</tr>';
        }).join('');

        document.getElementById('main-content').innerHTML = title('', 'Interfaces / Ports') +
            fieldset('Interface Status',
                '<table class="port-table"><thead><tr><th>Name</th><th>Interface</th><th>Role</th><th>State</th>' +
                '<th>Speed</th><th>MAC</th><th>IP</th><th>RX</th><th>TX</th>' +
                '<th title="rx/tx errors + dropped 累计">Err/Drop</th></tr></thead><tbody>' + rows + '</tbody></table>' +
                '<p style="margin-top:6px;font-size:9px;color:#888">' +
                'Err/Drop 是网卡累计计数（错误 + 丢弃），掉电或驱动重载前不会归零，' +
                '数值长期不动即无新增；首页不再显示该指标。</p>') +
            renderOpticalPanel(opt) +
            titleEnd();
    });
}

// ---------- Switch（Core Switch (Dell OS6)，宿主侧每 60s telnet 采集） ----------
function swMac(m) {
    m = String(m || '');
    if (m.indexOf(':') >= 0) return m;
    return m.replace(/(..)(?!$)/g, '$1:');
}

function swSpeed(v) {
    v = parseInt(v, 10);
    if (!v) return '-';
    if (v >= 10000) return (v / 1000) + ' Gbps';
    if (v >= 1000) return (v / 1000).toFixed(0) + ' Gbps';
    return v + ' Mbps';
}

// ---------- Switch 配置下发 ----------
// 注意: /api/switch-cfg 最长可能占用 45 秒（CGI 等宿主 telnet 回显），
// 这期间表单里的输入保留，自动刷新因 formSnapshot 变化而暂停。
function swVal(id) {
    var el = document.getElementById(id);
    return el ? String(el.value || '').trim() : '';
}

function swPorts() {
    var v = swVal('sw-ports');
    if (!v) { swShow('<div class="sw-bad">请先在「端口」里填端口，例如 Gi1/0/5</div>'); return null; }
    return v.split(',').map(function(s) { return s.trim(); }).filter(Boolean).join(',');
}

function swShow(html) {
    var el = document.getElementById('sw-cfg-result');
    if (el) el.innerHTML = html;
}

function swRun(op, params, confirmText) {
    if (confirmText && !window.confirm(confirmText)) return;
    var body = {op: op};
    for (var k in params) {
        if (Object.prototype.hasOwnProperty.call(params, k)) body[k] = params[k];
    }
    swShow('<div class="sw-wait">下发中…（最长 90 秒，等交换机回显）</div>');
    postApi('/api/switch-cfg', body).then(function(r) {
        var d = r.data || {};
        var bk = d.backup ? ' <span class="sw-bk">（写前备份 ' + esc(d.backup) + '）</span>' : '';
        var out = d.output ? '<pre class="sw-out">' + esc(d.output) + '</pre>' : '';
        // saved===false: 只改了运行配置，掉电/重启会回退。必须明说，不能让
        // 用户以为"点了就存住了"。
        var pend = (d.saved === false)
            ? '<div class="sw-pend">改动已生效，但<b>未写入启动配置</b>——' +
              '交换机重启会回退。确认无误后点「保存到 startup-config」。</div>'
            : '';
        if (r.ok) {
            swShow('<div class="sw-ok">下发完成' + bk + '</div>' + pend + out);
        } else {
            swShow('<div class="sw-bad">失败：' + esc(r.error || '未知错误') + bk + '</div>' + out);
        }
    });
}

function swDesc() {
    var ports = swPorts(); if (!ports) return;
    swRun('port_desc', {ports: ports, text: swVal('sw-desc')});
}

function swState(state) {
    var ports = swPorts(); if (!ports) return;
    var p = {ports: ports, state: state};
    if (state !== 'down') { swRun('port_state', p); return; }
    // 上行口 shutdown 等于自断管理面，单独确认并带 force 标记
    if (ports.indexOf('Te1/0/1') >= 0) {
        p.force = 1;
        swRun('port_state', p,
            'Te1/0/1 是 V9200 上行链路。关闭后本页面立即失联，且无法再用本页面恢复，只能到现场。仍要关闭？');
        return;
    }
    swRun('port_state', p, '将关闭 ' + ports + '，这些端口的业务会立即中断。确认？');
}

function swVlan(action) {
    var v = swVal('sw-vlan');
    if (!/^\d{1,4}$/.test(v) || +v < 2 || +v > 4093) {
        swShow('<div class="sw-bad">VLAN 号须为 2-4093</div>'); return;
    }
    if (action === 'delete') {
        swRun('vlan_delete', {vlan: v},
            '将删除 VLAN ' + v + '。若仍有端口属于该 VLAN，这些端口会失去二层成员关系。确认删除？');
    } else {
        swRun('vlan_create', {vlan: v, name: swVal('sw-vname')});
    }
}

function swPortVlan(action) {
    var ports = swPorts(); if (!ports) return;
    var v = swVal('sw-vlan');
    if (!/^\d{1,4}$/.test(v)) { swShow('<div class="sw-bad">请先填 VLAN 号</div>'); return; }
    if (action === 'access') {
        swRun('vlan_access', {vlan: v, ports: ports},
            '将 ' + ports + ' 改为 access 模式并归入 VLAN ' + v + '，原有 VLAN 成员关系被替换。确认？');
    } else {
        swRun('vlan_trunk', {vlan: v, ports: ports,
                             action: action === 'trunkadd' ? 'add' : 'remove'});
    }
}

function swSimple(op) {
    swRun(op, {}, op === 'save' ? '将把运行配置写入启动配置（重启后仍生效）。确认保存？' : null);
}

function loadSwitch() {
    api('/api/switch').then(function(d) {
        if (!d) { renderError('switch', 'Core Switch (Dell OS6) Switch'); return; }
        if (currentPage !== 'switch') return;
        var age = d.ts ? Math.max(0, Math.round(Date.now() / 1000 - d.ts)) : -1;
        var stTxt = d.online
            ? '<span style="color:#009900;font-weight:bold">在线</span>'
            : '<span style="color:#cc0000;font-weight:bold">离线</span>';
        if (d.error) stTxt += ' <span style="font-size:10px;color:#666">(' + esc(d.error) + ')</span>';

        var ports = (d.ports || []).slice().sort(function(a, b) {
            var au = a.link === 'Up', bu = b.link === 'Up';
            if (au !== bu) return au ? -1 : 1;
            return a.name.localeCompare(b.name, undefined, {numeric: true});
        });
        var up = ports.filter(function(p) { return p.link === 'Up'; }).length;
        var pRows = ports.length ? ports.map(function(p) {
            var isUp = p.link === 'Up';
            return '<tr>' +
                '<td><b>' + esc(p.name) + '</b></td>' +
                '<td>' + (isUp
                    ? '<span class="badge badge-up"><span class="status-dot status-up"></span>Up</span>'
                    : '<span class="badge badge-down"><span class="status-dot status-down"></span>Down</span>') + '</td>' +
                '<td>' + (isUp ? esc(swSpeed(p.speed)) : '-') + '</td>' +
                '<td>' + (isUp ? esc(p.duplex) : '-') + '</td>' +
                '<td>' + esc(p.vlan) + '</td>' +
                '<td style="font-size:9px;color:#555">' + esc(p.desc || '-') + '</td>' +
                '</tr>';
        }).join('') : '<tr><td colspan="6" class="empty-hint">无端口数据</td></tr>';

        var macs = d.macs || [];
        var mRows = macs.length ? macs.map(function(m) {
            return '<tr><td>' + esc(m.vlan) + '</td>' +
                   '<td style="font-size:9px"><b>' + esc(swMac(m.mac)) + '</b></td>' +
                   '<td>' + esc(m.type) + '</td>' +
                   '<td style="font-size:9px">' + esc(m.port) + '</td></tr>';
        }).join('') : '<tr><td colspan="4" class="empty-hint">无 MAC 表项</td></tr>';

        // ---------- 配置区 ----------
        // 前端只发结构化字段，命令由宿主侧 switch_cfgd.py 按白名单拼装；
        // 浏览器里拿不到也注入不了原始 CLI。
        var cfgForm =
            '<div class="sw-cfg">' +
              '<div class="sw-row"><label>端口</label>' +
                '<input id="sw-ports" placeholder="Gi1/0/5,Gi1/0/6" size="22">' +
                '<span class="sw-hint">逗号分隔，支持 Gi/Te/Fo</span></div>' +
              '<div class="sw-row"><label>描述</label>' +
                '<input id="sw-desc" placeholder="例如 会议室AP" size="28" maxlength="64">' +
                '<button class="btn-mini" onclick="swDesc()">应用描述</button>' +
                '<button class="btn-mini" onclick="swState(\'up\')">启用</button>' +
                '<button class="btn-mini" onclick="swState(\'down\')">关闭</button></div>' +
              '<div class="sw-row"><label>VLAN</label>' +
                '<input id="sw-vlan" placeholder="100" size="6" maxlength="4">' +
                '<input id="sw-vname" placeholder="名称（可空）" size="16" maxlength="32">' +
                '<button class="btn-mini" onclick="swVlan(\'create\')">创建</button>' +
                '<button class="btn-mini" onclick="swVlan(\'delete\')">删除</button></div>' +
              '<div class="sw-row"><label></label>' +
                '<button class="btn-mini" onclick="swPortVlan(\'access\')">设为 access VLAN</button>' +
                '<button class="btn-mini" onclick="swPortVlan(\'trunkadd\')">trunk 加入</button>' +
                '<button class="btn-mini" onclick="swPortVlan(\'trunkremove\')">trunk 移除</button>' +
                '<span class="sw-hint">对上面「端口」列里填的端口生效</span></div>' +
              '<div class="sw-row"><label>配置</label>' +
                '<button class="btn-mini" onclick="swSimple(\'backup\')">备份 running-config</button>' +
                '<button class="btn-mini" onclick="swSimple(\'save\')">保存到 startup-config</button>' +
                '<span class="sw-hint">每次写操作前都会自动备份</span></div>' +
              '<div id="sw-cfg-result" class="sw-result"></div>' +
            '</div>';

        document.getElementById('main-content').innerHTML = title('', 'Core Switch (Dell OS6) Switch') +
            fieldset('Device',
                kvRows([
                    ['Management IP', '<b>192.168.10.2</b>'],
                    ['State', stTxt],
                    ['Model', esc(d.model || '-')],
                    ['Serial', esc(d.serial || '-')],
                    ['Firmware', esc(d.firmware || '-') +
                        (d.firmware_backup ? ' <span style="color:#888">(backup ' + esc(d.firmware_backup) + ')</span>' : '')],
                    ['Last Poll', age >= 0 ? (age + ' 秒前') : '-']
                ])) +
            fieldset('Ports (' + up + ' up / ' + ports.length + ' total)',
                '<table class="port-table"><thead><tr><th>Port</th><th>Link</th><th>Speed</th>' +
                '<th>Duplex</th><th>VLAN</th><th>Description</th></tr></thead><tbody>' +
                pRows + '</tbody></table>') +
            fieldset('MAC Address Table (' + macs.length + ' entries)',
                '<table class="port-table"><thead><tr><th>VLAN</th><th>MAC</th><th>Type</th><th>Port</th></tr></thead><tbody>' +
                mRows + '</tbody></table>' +
                '<p style="margin-top:6px;font-size:9px;color:#888">' +
                '表格数据由宿主每 60 秒通过 telnet 只读采集（show interfaces status / show mac address-table），' +
                '交换机不可达时显示离线。</p>') +
            fieldset('Configuration',
                cfgForm +
                '<p style="margin-top:6px;font-size:9px;color:#888">' +
                '下发由宿主守护进程完成，浏览器只提交结构化参数（端口名 / VLAN 号 / 描述文本），' +
                '命令由宿主按白名单拼装，不接受任意 CLI。每次写操作前自动备份 running-config，' +
                '写后回读一条 show 命令把交换机原始回显显示在上面的结果框里。' +
                '改动默认只作用于运行配置，确认无误后需点「保存到 startup-config」才写入启动配置。</p>') +
            titleEnd();
    });
}

// ---------- Network ----------
function toggleWanModeFields() {
    var sel = document.getElementById('wan-mode');
    if (!sel) return;
    var isStatic = sel.value === 'static';
    ['wan-ip', 'wan-gw'].forEach(function(id) {
        var el = document.getElementById(id);
        if (el) {
            el.disabled = !isStatic;
            el.style.background = isStatic ? '#fff' : '#f0f2f5';
        }
    });
}

function saveWanConfig() {
    var mode = document.getElementById('wan-mode').value;
    var ip   = document.getElementById('wan-ip').value.trim();
    var gw   = document.getElementById('wan-gw').value.trim();
    var dns1 = document.getElementById('wan-dns1').value.trim();
    var dns2 = document.getElementById('wan-dns2').value.trim();
    var mtu  = document.getElementById('wan-mtu').value.trim() || '1500';
    var ipv4 = /^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$/;
    if (mode === 'static') {
        if (!ipv4.test(ip)) { showToast('请输入合法的静态 WAN IPv4 地址', 'error'); return; }
        if (!ipv4.test(gw)) { showToast('请输入合法的默认网关 IPv4 地址', 'error'); return; }
    }
    if (dns1 && !ipv4.test(dns1)) { showToast('主 DNS 地址格式不正确', 'error'); return; }
    if (dns2 && !ipv4.test(dns2)) { showToast('备 DNS 地址格式不正确', 'error'); return; }
    postApi('/api/wan-config', {
        mode: mode, wan_ip: ip, wan_gw: gw, wan_dns: dns1, dns2: dns2, mtu: mtu
    }).then(function(d) {
        if (d && d.ok) {
            showToast(d.message || 'WAN 配置已保存', 'success');
            setTimeout(function() { if (currentPage === 'network') loadNetwork(); }, 2500);
        } else {
            showToast((d && d.error) || '保存失败', 'error');
        }
    });
}

function loadNetwork() {
    Promise.all([api('/api/network'), api('/api/wan-config')]).then(function(res) {
        var d = res[0], w = res[1] || {};
        if (!d) { renderError('network', 'Network Configuration'); return; }
        if (currentPage !== 'network') return;
        var ifRows = (d.interfaces || []).map(function(i) {
            return '<tr><td><b>' + esc(i.name) + '</b></td><td>' + stateBadge(i.state) + '</td>' +
                   '<td>' + esc(i.ips || '-') + '</td><td style="font-size:9px">' + esc(i.mac) + '</td></tr>';
        }).join('');

        var rtRows = (d.routes || []).map(function(r) {
            return '<tr><td>' + esc(r.dst) + '</td><td>' + esc(r.via || '-') + '</td><td>' + esc(r.dev || '-') + '</td></tr>';
        }).join('');

        var isStatic = w.mode === 'static';
        var wanForm = '<div class="sw-cfg">' +
            '<div class="sw-row"><label style="width:76px;flex:0 0 76px">接入方式</label>' +
            '<select id="wan-mode" class="host-sort" onchange="toggleWanModeFields()">' +
            '<option value="dhcp"' + (!isStatic ? ' selected' : '') + '>自动获取 IP (DHCP)</option>' +
            '<option value="static"' + (isStatic ? ' selected' : '') + '>静态 IPv4 (Static /32)</option>' +
            '</select>' +
            '<span class="sw-hint">当前口: <b>' + esc(w.wan_if || 'wan100') + '</b> (' + esc(w.wan_oper || '-') +
            (w.wan_live_ip ? ', ' + esc(w.wan_live_ip) : '') + ') · NAT 引擎: <b>' + esc(w.nat_impl || 'py') + '</b></span></div>' +
            '<div class="sw-row"><label style="width:76px;flex:0 0 76px">WAN IP</label>' +
            '<input id="wan-ip" type="text" style="width:140px" value="' + esc(w.wan_ip || '') + '" placeholder="203.0.113.10">' +
            '<label style="width:58px;flex:0 0 58px">默认网关</label>' +
            '<input id="wan-gw" type="text" style="width:140px" value="' + esc(w.wan_gw || '') + '" placeholder="203.0.113.1"></div>' +
            '<div class="sw-row"><label style="width:76px;flex:0 0 76px">主 DNS</label>' +
            '<input id="wan-dns1" type="text" style="width:140px" value="' + esc(w.wan_dns || '223.5.5.5') + '" placeholder="223.5.5.5">' +
            '<label style="width:58px;flex:0 0 58px">备 DNS</label>' +
            '<input id="wan-dns2" type="text" style="width:140px" value="' + esc(w.dns2 || '') + '" placeholder="119.29.29.29 (可选)">' +
            '<label style="width:36px;flex:0 0 36px">MTU</label>' +
            '<input id="wan-mtu" type="text" style="width:56px" value="' + esc(w.mtu || '1500') + '"></div>' +
            '<div class="sw-row"><button class="btn btn-primary btn-sm" onclick="saveWanConfig()">保存并应用</button>' +
            '<span class="sw-hint">保存到 /data/etc/v9200.env 与 dnsmasq，约 15 秒内宿主 watchdog 自动重载 NAT 并同步至双 Flash 备份。</span></div>' +
            '</div>';

        document.getElementById('main-content').innerHTML = title('', 'Network Configuration') +
            fieldset('WAN 上网设置 (ETH5)', wanForm) +
            fieldset('Interfaces',
                '<table class="port-table"><thead><tr><th>Interface</th><th>State</th><th>IP</th><th>MAC</th></tr></thead><tbody>' +
                ifRows + '</tbody></table>') +
            fieldset('Routing Table',
                '<table class="port-table"><thead><tr><th>Destination</th><th>Gateway</th><th>Device</th></tr></thead><tbody>' +
                rtRows + '</tbody></table>' +
                '<p style="margin-top:8px;font-size:10px"><b>默认网关:</b> ' + esc(d.gateway || '-') +
                ' &nbsp; <b>出接口:</b> ' + esc(d.gateway_dev || '-') +
                (d.blackhole_count ? ' &nbsp; <span style="color:#666">（已折叠 ' + d.blackhole_count + ' 条威胁情报黑洞路由，详见 Security 页）</span>' : '') + '</p>') +
            titleEnd();
        toggleWanModeFields();
    });
}

// ---------- DHCP ----------
function loadDhcp() {
    api('/api/dhcp').then(function(d) {
        if (!d) { renderError('dhcp', 'DHCP'); return; }
        if (currentPage !== 'dhcp') return;
        var rows = (d.leases || []).length
            ? d.leases.map(function(l) {
                var left = Math.round(l.left / 60);
                return '<tr><td><b>' + esc(l.ip) + '</b></td><td style="font-size:9px">' + esc(l.mac) + '</td>' +
                       '<td>' + esc(l.host || '-') + '</td><td>' + left + ' 分钟</td></tr>';
            }).join('')
            : '<tr><td colspan="4" class="empty-hint">当前没有租约</td></tr>';

        // 静态租约按 IP 排序，和原 OPNsense 的固定映射习惯一致
        var statics = (d.static || []).slice().sort(function(a, b) {
            var na = parseInt(a.ip.split('.')[3], 10) || 0;
            var nb = parseInt(b.ip.split('.')[3], 10) || 0;
            return na - nb;
        });
        var stRows = statics.length
            ? statics.map(function(s) {
                return '<tr><td><b>' + esc(s.ip) + '</b></td><td style="font-size:9px">' + esc(s.mac) + '</td>' +
                       '<td>' + esc(s.name || '-') + '</td>' +
                       '<td><button class="btn-mini" data-mac="' + esc(s.mac) + '" data-ip="' + esc(s.ip) +
                       '" onclick="dhcpStaticAction(this.dataset.mac,this.dataset.ip)">删除</button></td></tr>';
            }).join('')
            : '<tr><td colspan="4" class="empty-hint">还没有静态租约</td></tr>';

        document.getElementById('main-content').innerHTML = title('', 'DHCP') +
            fieldset('dnsmasq 状态', kvRows([
                ['服务', d.running ? '<span style="color:#009900;font-weight:bold">运行中</span>' : '<span style="color:#cc0000;font-weight:bold">未运行</span>'],
                ['租约文件', esc(d.lease_file)],
                ['当前租约', d.count],
                ['静态租约', statics.length]
            ])) +
            fieldset('Leases',
                '<table class="port-table"><thead><tr><th>IP</th><th>MAC</th><th>Hostname</th><th>剩余</th></tr></thead><tbody>' +
                rows + '</tbody></table>') +
            fieldset('Static Leases (' + statics.length + ')',
                '<table class="port-table"><thead><tr><th>IP</th><th>MAC</th><th>Hostname</th><th>操作</th></tr></thead><tbody>' +
                stRows + '</tbody></table>' +
                '<div class="arp-form">' +
                '<span class="arp-form-label">新增：</span>' +
                '<input id="dhcp-ip" type="text" maxlength="15" placeholder="192.168.10.x" autocomplete="off">' +
                '<input id="dhcp-mac" type="text" maxlength="17" placeholder="aa:bb:cc:dd:ee:ff" autocomplete="off">' +
                '<input id="dhcp-name" type="text" maxlength="32" placeholder="主机名（可选）" autocomplete="off">' +
                '<button class="btn-mini" onclick="dhcpStaticAdd()">添加</button>' +
                '</div>' +
                '<p style="margin-top:6px;font-size:9px;color:#888">' +
                '静态租约按 MAC 固定分配地址；保存时 dnsmasq 会重启约 1 秒，已连设备不受影响，' +
                '新地址在设备下次续租或重连后生效。地址池 192.168.10.100-200，' +
                '静态地址建议用池外（.3-.99、.201-.254）。' +
                'IP .1 是网关、.2 是交换机管理地址，不能分配。</p>') +
            titleEnd();
    });
}

// ---------- Time / GNSS ----------
function satMeta(prn) {
    if (prn >= 1 && prn <= 32) return {name: 'GPS', color: '#0b66c3'};
    if ((prn >= 33 && prn <= 64) || (prn >= 159 && prn <= 163)) return {name: '北斗', color: '#c62828'};
    if (prn >= 193 && prn <= 197) return {name: 'QZSS', color: '#7b1fa2'};
    if (prn >= 65 && prn <= 96) return {name: 'GLONASS', color: '#2e7d32'};
    if (prn >= 120 && prn <= 158) return {name: 'SBAS', color: '#ef6c00'};
    return {name: '其他', color: '#777777'};
}

function renderSkyplot(sats) {
    var cx = 110, cy = 110, R = 86;
    var r30 = (R * 2 / 3).toFixed(1), r60 = (R / 3).toFixed(1);
    var parts = [
        '<svg class="tm-sky-svg" viewBox="0 0 220 220" xmlns="http://www.w3.org/2000/svg">',
        '<circle cx="' + cx + '" cy="' + cy + '" r="' + R + '" fill="#f7f9fb" stroke="#9aa4ad" stroke-width="1"/>',
        '<circle cx="' + cx + '" cy="' + cy + '" r="' + r30 + '" fill="none" stroke="#d0d7de" stroke-width="0.8" stroke-dasharray="2,2"/>',
        '<circle cx="' + cx + '" cy="' + cy + '" r="' + r60 + '" fill="none" stroke="#d0d7de" stroke-width="0.8" stroke-dasharray="2,2"/>',
        '<line x1="' + (cx - R) + '" y1="' + cy + '" x2="' + (cx + R) + '" y2="' + cy + '" stroke="#d0d7de" stroke-width="0.8"/>',
        '<line x1="' + cx + '" y1="' + (cy - R) + '" x2="' + cx + '" y2="' + (cy + R) + '" stroke="#d0d7de" stroke-width="0.8"/>',
        '<text x="' + cx + '" y="14" text-anchor="middle" font-size="10" font-weight="bold" fill="#2b3238">N</text>',
        '<text x="' + cx + '" y="214" text-anchor="middle" font-size="10" font-weight="bold" fill="#5b6770">S</text>',
        '<text x="210" y="' + (cy + 3.5) + '" text-anchor="middle" font-size="10" font-weight="bold" fill="#5b6770">E</text>',
        '<text x="10" y="' + (cy + 3.5) + '" text-anchor="middle" font-size="10" font-weight="bold" fill="#5b6770">W</text>',
        '<text x="' + (cx + 3) + '" y="' + (cy - R * 2 / 3 + 9).toFixed(1) + '" font-size="8" fill="#8d979f">30°</text>',
        '<text x="' + (cx + 3) + '" y="' + (cy - R / 3 + 9).toFixed(1) + '" font-size="8" fill="#8d979f">60°</text>'
    ];
    var ordered = sats.slice().sort(function(a, b) {
        var ra = (Number(a[4]) <= 0) ? 0 : (Number(a[1]) === 2 ? 2 : 1);
        var rb = (Number(b[4]) <= 0) ? 0 : (Number(b[1]) === 2 ? 2 : 1);
        return ra - rb || (Number(a[4]) - Number(b[4]));
    });
    var seen = {};
    ordered.forEach(function(s) {
        var prn = Number(s[0]) || 0, state = Number(s[1]) || 0;
        var elev = Math.max(0, Math.min(90, Number(s[2]) || 0));
        var azim = ((Number(s[3]) || 0) % 360 + 360) % 360;
        var cno = Number(s[4]) || 0;
        var m = satMeta(prn);
        seen[m.name] = m.color;
        var dist = R * (90 - elev) / 90;
        var rad = (azim - 90) * Math.PI / 180;
        var x = (cx + dist * Math.cos(rad)).toFixed(1);
        var y = (cy + dist * Math.sin(rad)).toFixed(1);
        var used = (state === 2 && cno > 0);
        var stLabel = used ? '参与解算' : (cno > 0 ? '仅跟踪' : '无信号');
        var fs = prn >= 100 ? '6.5' : '7.5';
        var tip = 'PRN ' + prn + ' · ' + m.name + ' · ' + stLabel + ' · 仰角 ' + elev + '° 方位 ' + azim + '° · ' + cno + ' dBHz';
        parts.push('<g><title>' + esc(tip) + '</title>');
        if (used) {
            parts.push('<circle cx="' + x + '" cy="' + y + '" r="8.5" fill="' + m.color + '" stroke="#ffffff" stroke-width="1"/>');
            parts.push('<text x="' + x + '" y="' + (parseFloat(y) + 2.5).toFixed(1) + '" text-anchor="middle" font-size="' + fs + '" font-weight="bold" fill="#ffffff">' + prn + '</text>');
        } else if (cno > 0) {
            parts.push('<circle cx="' + x + '" cy="' + y + '" r="8" fill="#ffffff" stroke="' + m.color + '" stroke-width="1.6"/>');
            parts.push('<text x="' + x + '" y="' + (parseFloat(y) + 2.5).toFixed(1) + '" text-anchor="middle" font-size="' + fs + '" font-weight="bold" fill="' + m.color + '">' + prn + '</text>');
        } else {
            parts.push('<circle cx="' + x + '" cy="' + y + '" r="7" fill="#f4f6f8" stroke="#b8c1c8" stroke-width="1" stroke-dasharray="2,1.5"/>');
            parts.push('<text x="' + x + '" y="' + (parseFloat(y) + 2.5).toFixed(1) + '" text-anchor="middle" font-size="' + fs + '" fill="#8a949c">' + prn + '</text>');
        }
        parts.push('</g>');
    });
    parts.push('</svg>');

    var leg = [];
    ['GPS', '北斗', 'QZSS', 'GLONASS', 'SBAS'].forEach(function(k) {
        if (seen[k]) {
            leg.push('<span class="tm-lg-item"><span class="tm-lg-dot" style="background:' + seen[k] + '"></span>' + k + '</span>');
        }
    });
    leg.push('<span class="tm-lg-item"><span class="tm-lg-dot" style="background:#49535c"></span>解算</span>');
    leg.push('<span class="tm-lg-item"><span class="tm-lg-dot hollow"></span>跟踪</span>');
    return '<div class="tm-sky-box">' + parts.join('') +
           '<div class="tm-sky-legend">' + leg.join('') + '</div></div>';
}

function tmTile(head, cap, ledCls, statusTxt, mainTxt, metaTxt) {
    return '<div class="tm-tile ' + ledCls + '">' +
        '<div class="pm-head"><span>' + head + '</span><span>' + cap + '</span></div>' +
        '<div class="tm-body">' +
        '<div class="pm-line"><span class="pm-led"></span><span class="pm-speed">' + statusTxt + '</span></div>' +
        '<div class="tm-main">' + mainTxt + '</div>' +
        '<div class="tm-meta">' + metaTxt + '</div>' +
        '</div></div>';
}

function renderOcxoChart(o) {
    if (!o || !o.available || !o.points || o.points.length < 2) return '';
    var pts = o.points;
    var cur = o.current || pts[pts.length - 1];
    var W = 680, H = 156, L = 44, R = 44, T = 14, B = 24;
    var pw = W - L - R, ph = H - T - B;

    var dMin = Number(o.dac_min), dMax = Number(o.dac_max);
    var dPad = Math.max(0.08, (dMax - dMin) * 0.22);
    dMin -= dPad; dMax += dPad;
    var tMin = Number(o.temp_min), tMax = Number(o.temp_max);
    var tPad = Math.max(0.5, (tMax - tMin) * 0.22);
    tMin -= tPad; tMax += tPad;

    var xOf = function(i) { return L + (i * pw) / (pts.length - 1); };
    var yDac = function(v) { return T + ph - ((v - dMin) / (dMax - dMin)) * ph; };
    var yTmp = function(v) { return T + ph - ((v - tMin) / (tMax - tMin)) * ph; };

    var dacPoly = [], tmpPoly = [];
    for (var i = 0; i < pts.length; i++) {
        var x = xOf(i).toFixed(1);
        dacPoly.push(x + ',' + yDac(Number(pts[i].dac)).toFixed(1));
        tmpPoly.push(x + ',' + yTmp(Number(pts[i].temp)).toFixed(1));
    }

    var grid = '';
    for (var g = 0; g <= 3; g++) {
        var gy = (T + (ph * g) / 3).toFixed(1);
        var dv = (dMax - ((dMax - dMin) * g) / 3).toFixed(2);
        var tv = (tMax - ((tMax - tMin) * g) / 3).toFixed(1);
        grid += '<line x1="' + L + '" y1="' + gy + '" x2="' + (W - R) + '" y2="' + gy +
                '" stroke="#dce2e7" stroke-width="1" stroke-dasharray="2,2"/>' +
                '<text x="' + (L - 5) + '" y="' + (Number(gy) + 3) + '" text-anchor="end" font-size="9" fill="#1a6bc4">' + dv + '</text>' +
                '<text x="' + (W - R + 5) + '" y="' + (Number(gy) + 3) + '" text-anchor="start" font-size="9" fill="#c26a00">' + tv + '°</text>';
    }

    var xLabels = '';
    var ticks = [0, Math.floor((pts.length - 1) * 0.25), Math.floor((pts.length - 1) * 0.5), Math.floor((pts.length - 1) * 0.75), pts.length - 1];
    var seenX = {};
    ticks.forEach(function(ti) {
        if (seenX[ti] || !pts[ti]) return;
        seenX[ti] = true;
        var tx = xOf(ti).toFixed(1);
        var anchor = ti === 0 ? 'start' : (ti === pts.length - 1 ? 'end' : 'middle');
        xLabels += '<text x="' + tx + '" y="' + (H - 6) + '" text-anchor="' + anchor + '" font-size="9" fill="#5b6670">' + esc(pts[ti].t) + '</text>';
    });

    var lastX = xOf(pts.length - 1).toFixed(1);
    var lastDacY = yDac(Number(cur.dac)).toFixed(1);
    var lastTmpY = yTmp(Number(cur.temp)).toFixed(1);
    var dlt = Number(cur.delta || 0);
    var dltStr = (dlt >= 0 ? '+' : '') + dlt.toFixed(2);

    var svg = '<svg class="ocxo-svg" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none">' +
        grid +
        '<rect x="' + L + '" y="' + T + '" width="' + pw + '" height="' + ph + '" fill="none" stroke="#c5cdd4" stroke-width="1"/>' +
        '<polyline fill="none" stroke="#d97706" stroke-width="1.6" points="' + tmpPoly.join(' ') + '"/>' +
        '<polyline fill="none" stroke="#1a6bc4" stroke-width="1.9" points="' + dacPoly.join(' ') + '"/>' +
        '<circle cx="' + lastX + '" cy="' + lastTmpY + '" r="3" fill="#d97706"/>' +
        '<circle cx="' + lastX + '" cy="' + lastDacY + '" r="3" fill="#1a6bc4"/>' +
        xLabels +
        '</svg>';

    var head = '<div class="ocxo-head"><div class="ocxo-kpis">' +
        '<span class="ocxo-kpi">DAC <b>' + Number(cur.dac).toFixed(2) + '</b> (' + dltStr + ')</span>' +
        '<span class="ocxo-kpi">晶振温度 <b>' + Number(cur.temp).toFixed(1) + ' °C</b></span>' +
        '<span class="ocxo-kpi">区间 <b>' + Number(o.dac_min).toFixed(2) + '–' + Number(o.dac_max).toFixed(2) +
        '</b> · <b>' + Number(o.temp_min).toFixed(1) + '–' + Number(o.temp_max).toFixed(1) + ' °C</b></span>' +
        '<span class="ocxo-kpi">最新 <b>' + esc(cur.t) + '</b></span>' +
        '</div><div class="ocxo-legend">' +
        '<span><span class="ocxo-lg-line" style="background:#1a6bc4"></span>DAC 调谐值 (左轴)</span>' +
        '<span><span class="ocxo-lg-line" style="background:#d97706"></span>OCXO 温度 °C (右轴)</span>' +
        '</div></div>';

    return fieldset('OCXO 恒温晶振趋势 (' + pts.length + 'h)',
        head + '<div class="ocxo-chart-box">' + svg + '</div>');
}

function loadTime() {
    Promise.all([api('/api/ntp'), api('/api/gnss'), api('/api/ocxo')]).then(function(r) {
        var n = r[0], g = r[1], ocxo = r[2];
        if (!n) { renderError('time', 'Time Synchronization'); return; }
        if (currentPage !== 'time') return;

        var TRACK = 2;
        var sats = ((g && g.sats) ? g.sats : []).slice();
        sats.sort(function(a, b) { return (Number(b[4]) || 0) - (Number(a[4]) || 0); });

        var bySys = {};
        var satRows = sats.map(function(s) {
            var prn = Number(s[0]) || 0, state = Number(s[1]) || 0, cno = Number(s[4]) || 0;
            var m = satMeta(prn);
            bySys[m.name] = (bySys[m.name] || 0) + 1;
            var stTxt = (state === TRACK && cno > 0)
                ? '<span style="color:#009900;font-weight:bold">参与解算</span>'
                : (cno > 0 ? '<span style="color:#b06f00">仅跟踪</span>'
                           : '<span style="color:#999">无信号</span>');
            var c = cno <= 0 ? '#999' : cno >= 35 ? '#009900' : cno >= 25 ? '#e09100' : '#cc0000';
            var pct = Math.max(0, Math.min(100, Math.round(cno * 100 / 50)));
            return '<tr><td><b>' + prn + '</b></td>' +
                   '<td><span style="color:' + m.color + ';font-weight:bold">' + m.name + '</span></td>' +
                   '<td>' + stTxt + '</td>' +
                   '<td>' + (Number(s[2]) || 0) + '°</td>' +
                   '<td>' + (Number(s[3]) || 0) + '°</td>' +
                   '<td><div class="cno-cell"><div class="cno-track"><span class="cno-fill" style="width:' + pct + '%;background:' + c + '"></span></div>' +
                   '<span class="cno-val" style="color:' + c + '">' + cno + '</span></div></td></tr>';
        }).join('') || '<tr><td colspan="6" class="empty-hint">无卫星数据</td></tr>';

        var isLive = g && g.source === '8068-live';
        var age = (typeof n.gnss_age === 'number') ? n.gnss_age : 9999;
        var antOk = g && Number(g.ant) === 1;
        var usedCnt = (g && typeof g.used_count === 'number')
            ? g.used_count
            : sats.filter(function(x) { return Number(x[1]) === TRACK && Number(x[4]) > 0; }).length;
        var FIX_TXT = {0: '无定位', 3: '2D', 4: '3D', 5: '仅授时'};
        var fixTxt = 'Fix ' + n.gnss_fix + (FIX_TXT[n.gnss_fix] ? '（' + FIX_TXT[n.gnss_fix] + '）' : '');

        var ntpUp = n.service === 'running';
        var ptpCls = !n.ptp_online ? 'pm-down' : (n.ptp_locked ? 'pm-up' : 'pm-warn');
        var ptpSt = !n.ptp_online ? '未接入' : (n.ptp_locked ? '已锁相' : '收敛中');
        var ptpMain = n.ptp_online ? ('偏差 ' + Number(n.ptp_offset_us || 0).toFixed(1) + ' µs') : '—';
        var ppm = Number(n.ptp_freq_ppm || 0);
        var ptpMeta = (n.ptp_online && n.ptp_locked)
            ? ('频偏 ' + (ppm >= 0 ? '+' : '') + ppm.toFixed(3) + ' ppm')
            : (n.ptp_online ? '锁相收敛中' : '—');

        var gnssCls = !n.gnss_online ? 'pm-down' : (antOk ? 'pm-up' : 'pm-warn');
        var gnssSt = n.gnss_online ? fixTxt : '离线';
        var gnssMain = n.gnss_online ? (antOk ? '天线正常' : '天线异常') : '—';
        var gnssMeta = (isLive ? '实时采集' : '串口日志') + ' · ' + age + ' s';

        var satCls = usedCnt >= 4 ? 'pm-up' : (sats.length > 0 ? 'pm-warn' : 'pm-down');
        var constArr = [];
        ['GPS', '北斗', 'QZSS', 'GLONASS', 'SBAS'].forEach(function(k) {
            if (bySys[k]) constArr.push(k + ' ' + bySys[k]);
        });
        var satMetaTxt = '峰值 ' + ((g && g.cno_max) || 0) + ' dBHz' +
                         (constArr.length ? ' · ' + constArr.join(' · ') : '');

        var gmOn = !!n.ptpgm_running;
        var gmCls = !gmOn ? 'pm-down' : (n.ptpgm_traceable ? 'pm-up' : 'pm-warn');
        var gmSt = !gmOn ? '未运行' : ('Class ' + (n.ptpgm_class || 248));
        var gmMain = gmOn ? (esc(n.ptpgm_transport || 'UDPv4 E2E') + ' · D' + (n.ptpgm_domain || 0)) : '—';
        var gmMeta = gmOn
            ? ('<span title="GM ID: ' + esc(n.ptpgm_id || '-') + '">' + esc(n.ptpgm_iface || 'br-lan') + ' · ' + esc(n.ptpgm_mcast || '224.0.1.129') + '</span>')
            : '—';

        var cards =
            tmTile('NTP 服务', 'UDP 123', ntpUp ? 'pm-up' : 'pm-down',
                   ntpUp ? '运行中' : '未运行', esc(n.now), esc(n.server) + ':123') +
            tmTile('PTP GM', 'IEEE 1588v2', gmCls, gmSt, gmMain, gmMeta) +
            tmTile('OCXO + GNSS', 'PHC', ptpCls, ptpSt, ptpMain, ptpMeta) +
            tmTile('GNSS 接收机', 'u-blox M8', gnssCls, gnssSt, gnssMain, gnssMeta) +
            tmTile('卫星信号', '解算 / 可见', satCls,
                   usedCnt + ' / ' + sats.length + ' 颗',
                   '均值 ' + ((g && g.cno_avg) || 0) + ' dBHz', satMetaTxt);

        document.getElementById('main-content').innerHTML = title('', 'Time Synchronization') +
            fieldset('Time & GNSS', '<div class="pm-panel"><div class="tm-grid">' + cards + '</div></div>') +
            renderOcxoChart(ocxo) +
            fieldset('Satellites (' + sats.length + ')',
                '<div class="tm-sat-wrap">' +
                renderSkyplot(sats) +
                '<div class="tm-tbl-box">' +
                '<table class="port-table"><thead><tr><th>PRN</th><th>系统</th><th>状态</th><th>仰角</th>' +
                '<th>方位角</th><th style="min-width:110px">C/N0 (dBHz)</th></tr></thead><tbody>' +
                satRows + '</tbody></table></div></div>') +
            titleEnd();
    });
}

// ---------- Services ----------
function loadServices() {
    api('/api/services').then(function(d) {
        if (!d) { renderError('services', 'Service Status'); return; }
        if (currentPage !== 'services') return;
        var rows = (d.services || []).map(function(s) {
            var ok = s.status === 'active';
            return '<tr><td class="bold"><label class="labelhead">' + esc(s.name) + '</label></td>' +
                   '<td><span class="status-dot ' + (ok ? 'status-up' : 'status-down') + '"></span>' +
                   '<span style="color:' + (ok ? '#009900' : '#cc0000') + ';font-weight:bold">' +
                   (ok ? '运行中' : '未运行') + '</span></td></tr>';
        }).join('');
        document.getElementById('main-content').innerHTML = title('', 'Service Status') +
            fieldset('容器内进程',
                '<table class="port-table"><thead><tr><th>Service</th><th>Status</th></tr></thead><tbody>' +
                rows + '</tbody></table>') +
            titleEnd();
    });
}

// ---------- System ----------
function loadSystem() {
    api('/api/system').then(function(d) {
        if (!d) { renderError('system', 'System'); return; }
        if (currentPage !== 'system') return;
        document.getElementById('main-content').innerHTML = title('', 'System') +
            fieldset('Firmware', kvRows([
                ['Hostname', '<b>' + esc(d.hostname) + '</b>'],
                ['Model', esc(d.model)],
                ['Distribution', esc(d.distribution) + ' ' + esc(d.version)],
                ['Revision', esc(d.revision)],
                ['Kernel', esc(d.kernel)],
                ['Uptime', esc(d.uptime)]
            ])) +
            fieldset('安全', kvRows([
                ['管理账号', 'admin'],
                ['说明', '密码以加盐 SHA-256 存储，仅本机 /data/etc/webui.pass 可读']
            ]) +
            '<div style="margin-top:8px">' +
            '<button class="btn btn-primary btn-sm" onclick="showPasswordForm()">修改密码</button> ' +
            '<button class="btn btn-danger btn-sm" onclick="doLogout()">退出登录</button>' +
            '</div>') +
            fieldset('整机重启',
                '<p style="font-size:10px;color:#666;margin-bottom:8px">' +
                'Web 端不提供整机重启（容器无权限操作宿主电源）。平台的 LPM 自救阈值为 720 分钟，' +
                '保活每 10 分钟重置一次计时；只有保活连续失效时才会在 12 小时后自动重启。' +
                '需要立即重启请通过 SSH 或平台管理执行。</p>' +
                '<button class="btn btn-sm" onclick="showToast(\'请通过 SSH 或平台管理重启\',\'info\')">说明</button>') +
            titleEnd();
    });
}

function showPasswordForm() {
    modal('修改密码',
        '<table class="port-table"><tbody>' +
        '<tr><td class="bold" style="width:110px">原密码</td><td><input type="password" id="pw-old" style="width:200px;padding:4px;border:1px solid #90a7c5"></td></tr>' +
        '<tr><td class="bold">新密码</td><td><input type="password" id="pw-new" style="width:200px;padding:4px;border:1px solid #90a7c5"> <span style="font-size:9px;color:#666">至少 8 位</span></td></tr>' +
        '<tr><td class="bold">确认新密码</td><td><input type="password" id="pw-new2" style="width:200px;padding:4px;border:1px solid #90a7c5"></td></tr>' +
        '</tbody></table>' +
        '<div style="margin-top:10px"><button class="btn btn-primary btn-sm" onclick="savePassword()">保存</button> ' +
        '<button class="btn btn-sm" onclick="closeModal()">取消</button></div>');
}

function savePassword() {
    var o = document.getElementById('pw-old').value;
    var n = document.getElementById('pw-new').value;
    var n2 = document.getElementById('pw-new2').value;
    if (!o || !n) { showToast('请填写完整', 'error'); return; }
    if (n !== n2) { showToast('两次输入的新密码不一致', 'error'); return; }
    if (n.length < 8) { showToast('新密码至少 8 位', 'error'); return; }

    postApi('/api/password', {old: o, new: n})
    .then(function(d) {
        if (!d.ok) { showToast(d.error || '请求失败', 'error'); return; }
        showToast('密码已更新', 'success');
        closeModal();
    });
}

// ---------- 故障告警条 ----------
// faultd 每轮把结果写到 /data/run/faults.json，这里 5s 轮询一次。
var faultTimer = null;

function sevText(s) {
    return s === 'critical' ? '严重' : s === 'warning' ? '警告' : '提示';
}

function pollFaults() {
    api('/api/faults').then(function(d) {
        var bar = document.getElementById('fault-bar');
        if (!bar) return;
        if (!d || !d.items || !d.items.length) {
            bar.style.display = 'none';
            bar.innerHTML = '';
            return;
        }
        bar.className = 'fault-bar fault-' + d.overall;
        bar.style.display = 'block';
        var html = '<div class="fault-head">&#9888; 当前故障 ' + d.count +
                   ' 项 &middot; ' + esc(d.time) + '（每 5 秒自动刷新）</div><ul>';
        for (var i = 0; i < d.items.length; i++) {
            var it = d.items[i];
            var age = it.age >= 3600 ? Math.floor(it.age / 3600) + 'h' :
                      it.age >= 60 ? Math.floor(it.age / 60) + 'm' : it.age + 's';
            html += '<li><span class="fault-sev fault-sev-' + esc(it.sev) + '">' +
                    sevText(it.sev) + '</span> ' + esc(it.msg) +
                    ' <span class="fault-age">持续 ' + age + '</span></li>';
        }
        html += '</ul>';
        if (d.switch) {
            html += '<div class="fault-sw">交换机 192.168.10.2: ' +
                    (d.switch.reachable ? '可达' : '<b>不可达</b>') +
                    (d.switch.uplink ? ' · Te1/0/1 ' + esc(d.switch.uplink) : '') +
                    (d.switch.stp ? ' · STP ' + esc(d.switch.stp) : '') + '</div>';
        }
        bar.innerHTML = html;
    });
}

function startFaultPoll() {
    if (faultTimer) clearInterval(faultTimer);
    pollFaults();
    faultTimer = setInterval(pollFaults, 5000);
}

// ---------- 启动 ----------
document.addEventListener('DOMContentLoaded', function() {
    buildMenubar();
    loadPage('dashboard');
    updateHeader();
    startAutoRefresh();
    startTrafficPoll();
    startFaultPoll();
});

document.addEventListener('keydown', function(e) { if (e.key === 'Escape') closeModal(); });
document.addEventListener('click', function(e) {
    if (e.target && e.target.id === 'modal-overlay') closeModal();
});
// ---------- Security / 威胁情报 ----------
// 2026-11-13 新增。数据源：宿主 $DATA/bin/tid.py 在容器 netns 内旁听 br-lan，
// 命中记录写 $DATA/ti/hits-*.jsonl + hosts.tsv，/api/ti 只读转发。
function tiLvl(v) {
    var c = v === '高' ? '#cc0000' : (v === '中' ? '#cc7000' : '#666666');
    return '<span style="color:' + c + ';font-weight:bold">' + esc(v || '低') + '</span>';
}

function tiAgo(ts) {
    var a = Math.max(0, Math.round(Date.now() / 1000 - ts));
    if (a < 60) return a + ' 秒前';
    if (a < 3600) return Math.round(a / 60) + ' 分钟前';
    if (a < 86400) return Math.round(a / 3600) + ' 小时前';
    return Math.round(a / 86400) + ' 天前';
}

function loadSecurity() {
    Promise.all([
        api('/api/ti?what=status'),
        api('/api/ti?what=hosts'),
        api('/api/ti?what=hits&n=300'),
        api('/api/ti?what=quarantine')
    ]).then(function(r) {
        if (currentPage !== 'security') return;
        var st = r[0], hs = r[1], ht = r[2], qz = r[3] || {};
        if (!st) { renderError('security', '威胁情报'); return; }
        var ioc = st.ioc || {ips: 0, nets: 0, domains: 0};

        var live = st.running
            ? '<span style="color:#009900;font-weight:bold">运行中</span>'
            : '<span style="color:#cc0000;font-weight:bold">未运行</span>';
        var blk = st.block
            ? '<span style="color:#009900;font-weight:bold">已启用</span>'
            : '<span style="color:#cc7000">仅告警（域名未拦截）</span>';

        var statusRows =
            '<tr><th style="width:110px;text-align:left">匹配引擎</th><td>' + live +
                ' <span style="color:#666;font-size:10px">心跳 ' + st.age + 's · 活跃会话 ' + st.flows +
                ' · 累计命中 ' + st.hits_total + '</span></td></tr>' +
            '<tr><th style="text-align:left">情报库</th><td>IP <b>' + ioc.ips +
                '</b> · 网段 <b>' + ioc.nets + '</b> · 域名 <b>' + ioc.domains +
                '</b> <span style="color:#666;font-size:10px">（' + esc(st.ioc_built || '-') + ' 更新）</span></td></tr>' +
            '<tr><th style="text-align:left">执行动作</th><td>' + blk +
                '<span style="color:#666;font-size:10px"> · 域名命中由 dnsmasq 返回 NXDOMAIN（不转发上游）</span></td></tr>';

        // 可疑设备隔离: 白名单默认拒绝。这是"绝不漏到上游网络"的兜底手段，
        // 黑名单只能拦已知 IOC，隔离让默认路由指向黑洞，结构上不可能漏。
        var qn = qz.count || 0;
        var qLive = qz.enabled
            ? '<span style="color:#009900;font-weight:bold">生效中</span>'
            : '<span style="color:#666">无隔离设备</span>';
        var allow = (qz.allow || []).map(function(a) {
            return '<code>' + esc(a.cidr) + '</code>';
        }).join(' ');
        var qHosts = (qz.hosts || []).map(function(h) {
            return '<code>' + esc(h.ip) + '</code>';
        }).join(' ');
        var quarRows =
            '<tr><th style="width:110px;text-align:left">隔离状态</th><td>' + qLive +
                ' <span style="color:#666;font-size:10px">· 已隔离 ' + qn +
                ' 台 · 默认拒绝，仅放行下列目标</span></td></tr>' +
            '<tr><th style="text-align:left">放行清单</th><td>' +
                (allow || '<span style="color:#666">-</span>') + '</td></tr>' +
            '<tr><th style="text-align:left">已隔离设备</th><td>' +
                (qHosts || '<span style="color:#666">无</span>') +
                '</td></tr>';


        var hosts = (hs && hs.hosts) || [];
        var hRows = hosts.length ? hosts.map(function(h) {
            return '<tr><td>' + esc(h.ip) + '</td>' +
                   '<td style="font-size:9px">' + esc(h.mac) + '</td>' +
                   '<td><b>' + h.n + '</b></td>' +
                   '<td>' + tiLvl(h.level) + '</td>' +
                   '<td style="font-size:9px">' + esc(h.last_ioc) + '</td>' +
                   '<td>' + tiAgo(h.last) + '</td></tr>';
        }).join('') : '<tr><td colspan="6" class="empty-hint">暂无命中用户</td></tr>';

        var hits = (ht && ht.hits) || [];
        var kRows = hits.length ? hits.map(function(x) {
            return '<tr>' +
                '<td style="font-size:9px;white-space:nowrap">' + esc(x.time) + '</td>' +
                '<td>' + esc(x.src) + ':' + x.sport + '</td>' +
                '<td>' + esc(x.dst) + ':' + x.dport + '</td>' +
                '<td><b>' + esc(x.ioc) + '</b></td>' +
                '<td>' + esc(x.geo || '-') + '</td>' +
                '<td>' + esc(x.proto) + '</td>' +
                '<td>' + tiLvl(x.level) + '</td>' +
                '<td>' + esc(x.type) + '</td>' +
                '<td>' + esc(x.family || '-') + '</td>' +
                '<td style="color:' + (x.action === '阻断' ? '#009900' : '#cc7000') + '">' + esc(x.action) + '</td>' +
                '</tr>';
        }).join('') : '<tr><td colspan="10" class="empty-hint">暂无命中记录</td></tr>';

        document.getElementById('main-content').innerHTML =
            title('', '威胁情报 (Threat Intelligence)') +
            fieldset('引擎状态',
                '<table class="port-table"><tbody>' + statusRows + '</tbody></table>') +
            fieldset('可疑设备隔离（白名单默认拒绝）',
                '<table class="port-table"><tbody>' + quarRows + '</tbody></table>') +
            fieldset('命中用户',
                '<table class="port-table"><thead><tr><th>IP</th><th>MAC</th><th>命中次数</th>' +
                '<th>威胁等级</th><th>最近 IOC</th><th>最近命中</th></tr></thead><tbody>' +
                hRows + '</tbody></table>') +
            fieldset('命中日志',
                '<table class="port-table"><thead><tr><th>时间</th><th>源 IP:端口</th>' +
                '<th>目标 IP:端口</th><th>IOC</th><th>地理位置</th><th>协议</th>' +
                '<th>威胁等级</th><th>情报类型</th><th>恶意家族</th><th>动作</th></tr></thead><tbody>' +
                kRows + '</tbody></table>') +
            titleEnd();
    });
}
