'use strict';
'require view';
'require fs';

function sysName(prn) {
	if (prn < 64) return 'GPS';
	if (prn < 194) return 'GLONASS';
	return '北斗';
}

function fixText(fix) {
	switch (fix) {
	case 0: return '无定位';
	case 3: return '2D';
	case 4: return '3D';
	case 5: return '仅授时';
	default: return fix != null ? String(fix) : '-';
	}
}

return view.extend({
	load: function() {
		return fs.read('/data/run/gnss.json').catch(function() {
			return '{"online":false}';
		});
	},

	render: function(data) {
		var st = {};
		try { st = JSON.parse(data); } catch (e) {}

		var rows = [
			_('接收机状态'), st.online ? _('在线') : _('离线'),
			_('定位类型'), fixText(st.fix),
			_('天线'), (st.ant == null) ? '-' : (st.ant ? _('已连接') : _('未连接')),
			_('可见卫星'), (st.sat_count != null) ? st.sat_count + ' (' + _('GPS') + ' ' +
				(st.gps_count || 0) + ' / ' + _('北斗') + ' ' + (st.bds_count || 0) + ')' : '-',
			_('平均 C/N0'), (st.cno_avg != null) ? st.cno_avg + ' dB-Hz' : '-',
			_('最强 C/N0'), (st.cno_max != null) ? st.cno_max + ' dB-Hz' : '-',
			_('星历日志时间'), st.line_cst ? st.line_cst + ' CST' : '-',
			_('日志滞后'), (st.age != null) ? st.age + ' s' : '-',
			_('系统时间'), st.sys_cst || '-',
			_('校正模式'), (st.step_mode === 'enabled') ? _('已启用（会修改系统时间）')
				: (st.step_mode === 'readonly' ? _('只读（不修改系统时间）') : '-'),
			_('上次校正'), st.last_sync || _('尚未校正'),
			_('校正量'), (st.last_sync_delta != null) ? st.last_sync_delta + ' s' : '-',
			_('校正次数'), (st.sync_count != null) ? String(st.sync_count) : '0'
		];

		var table = E('table', { 'class': 'table' });
		table.appendChild(E('tr', { 'class': 'tr table-titles' }, [
			E('th', { 'class': 'th' }, _('指标')),
			E('th', { 'class': 'th' }, _('值'))
		]));
		for (var i = 0; i < rows.length; i += 2)
			table.appendChild(E('tr', { 'class': 'tr' }, [
				E('td', { 'class': 'td' }, rows[i]),
				E('td', { 'class': 'td' }, rows[i + 1])
			]));

		var sats = E('table', { 'class': 'table' });
		sats.appendChild(E('tr', { 'class': 'tr table-titles' }, [
			E('th', { 'class': 'th' }, _('PRN')),
			E('th', { 'class': 'th' }, _('系统')),
			E('th', { 'class': 'th' }, _('状态')),
			E('th', { 'class': 'th' }, _('仰角')),
			E('th', { 'class': 'th' }, _('方位')),
			E('th', { 'class': 'th' }, 'C/N0')
		]));
		var list = st.sats || [];
		for (var j = 0; j < list.length; j++) {
			var s = list[j];
			sats.appendChild(E('tr', { 'class': 'tr' }, [
				E('td', { 'class': 'td' }, String(s[0])),
				E('td', { 'class': 'td' }, sysName(s[0])),
				E('td', { 'class': 'td' }, s[1] ? _('跟踪') : _('未用')),
				E('td', { 'class': 'td' }, s[2] + '°'),
				E('td', { 'class': 'td' }, s[3] + '°'),
				E('td', { 'class': 'td' }, (s[4] > 0 ? s[4] + ' dB-Hz' : '-'))
			]));
		}

		return E('div', { 'class': 'cbi-map' }, [
			E('h2', {}, _('V9200 GNSS 与授时')),
			E('div', { 'class': 'cbi-map-descr' },
				_('接收机为板载 u-blox M8，数据经 8068 板级日志由宿主对时守护采集；本机同时作为 NTP 服务器（192.168.10.1）。刷新页面获取最新值。')),
			E('fieldset', { 'class': 'cbi-section' }, [table]),
			E('fieldset', { 'class': 'cbi-section' }, [
				E('h3', {}, _('卫星列表')),
				sats
			])
		]);
	},

	handleSaveApply: null,
	handleSave: null,
	handleReset: null
});
