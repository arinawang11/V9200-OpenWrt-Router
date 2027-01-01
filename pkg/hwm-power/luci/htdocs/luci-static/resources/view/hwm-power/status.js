'use strict';
'require view';
'require fs';

return view.extend({
	load: function() {
		return fs.read('/var/run/hwm-power.json').catch(function() {
			return '{"online":false}';
		});
	},

	render: function(data) {
		var st = {};
		try { st = JSON.parse(data); } catch (e) {}

		var rows = [
			_('状态'), st.online ? _('在线') : _('离线'),
			_('输入电压'), (st.voltage != null) ? st.voltage.toFixed(2) + ' V' : '-',
			_('输入功率'), (st.power != null) ? st.power.toFixed(2) + ' W' : '-',
			_('采样时间'), st.ts ? new Date(st.ts * 1000).toLocaleString() : '-'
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

		return E('div', { 'class': 'cbi-map' }, [
			E('h2', {}, _('V9200 功率')),
			E('div', { 'class': 'cbi-map-descr' },
				_('数据来自 8068 板级 HTTP API，procd 周期采样。刷新页面获取最新值。')),
			E('fieldset', { 'class': 'cbi-section' }, [table])
		]);
	},

	handleSaveApply: null,
	handleSave: null,
	handleReset: null
});
