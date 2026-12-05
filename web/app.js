/* No external libraries, analytics, fetch, XHR, or outgoing holdings requests. */
(function () {
  'use strict';
  const KEY = 'yupen.local.positions.v1' + (typeof location !== 'undefined' ? ':' + location.pathname.replace(/\/[^/]*$/, '/') : '');
  function number(x) { return typeof x === 'number' && Number.isFinite(x); }
  function validPosition(p) {
    return p && typeof p === 'object' && /^etf:\d{6}$/.test(p.id) &&
      number(p.cost) && p.cost > 0 && number(p.quantity) && p.quantity > 0 &&
      Number.isFinite(p.cost * p.quantity);
  }
  function parsePositions(text) {
    const data = JSON.parse(text || '[]');
    if (!Array.isArray(data) || data.length > 500 || !data.every(validPosition) ||
        new Set(data.map(p => p.id)).size !== data.length) throw new Error('本地持仓格式损坏，未自动覆盖。');
    return data.map(p => ({ id: p.id, cost: p.cost, quantity: p.quantity }));
  }
  function portfolioTotals(positions, assets) {
    const quotes = new Map(assets.map(a => [a.id, a]));
    const rows = positions.map(p => {
      const a = quotes.get(p.id);
      const costValue = p.cost * p.quantity;
      const marketValue = a && number(a.close) && a.close > 0 ? a.close * p.quantity : null;
      const usable = number(marketValue) && number(costValue);
      return { ...p, asset: a, costValue, marketValue: usable ? marketValue : null,
        profit: usable ? marketValue - costValue : null,
        returnPct: usable ? (marketValue / costValue - 1) * 100 : null };
    });
    const valid = rows.filter(r => number(r.marketValue));
    const mixedDates = new Set(valid.map(r => r.asset.date)).size > 1;
    const totalCost = valid.reduce((sum, r) => sum + r.costValue, 0);
    const totalValue = valid.reduce((sum, r) => sum + r.marketValue, 0);
    return { rows, validCount: valid.length, missingCount: rows.length - valid.length, mixedDates,
      cost: totalCost, value: totalValue, profit: totalValue - totalCost,
      returnPct: totalCost > 0 ? (totalValue / totalCost - 1) * 100 : null };
  }
  function isOld(data, now = Date.now()) {
    const built = Date.parse(data.attempted_at || '');
    return !Number.isFinite(built) || now - built > 36 * 3600000;
  }
  if (typeof module !== 'undefined' && module.exports) module.exports = { parsePositions, portfolioTotals, isOld, validPosition };
  if (typeof document === 'undefined') return;
  const data = window.MARKET_DATA || { assets: [] };
  const assets = Array.isArray(data.assets) ? data.assets : [];
  const byId = new Map(assets.map(a => [a.id, a]));
  const el = id => document.getElementById(id);
  const fmt = (value, places = 2) => number(value) ? value.toLocaleString('zh-CN', { minimumFractionDigits: places, maximumFractionDigits: places }) : '—';
  const pct = value => number(value) ? fmt(value) + '%' : '—';
  const signedClass = value => number(value) ? (value > 0 ? 'positive' : value < 0 ? 'negative' : '') : '';
  const quality = { ok: '本次获取', stale: '日期滞后', cached: '缓存 / 更新失败', missing: '缺失', invalid: '校验失败', not_requested: '本次未更新' };
  function node(tag, text, className) {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = String(text);
    if (className) n.className = className;
    return n;
  }
  function cell(row, text, cls) { const td = node('td', text, cls); row.append(td); return td; }
  function spark(history) {
    const points = (history || []).filter(r => number(r.close)).map(r => r.close);
    if (points.length < 2) return node('span', '—');
    const min = Math.min(...points), max = Math.max(...points), range = max - min;
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 100 32'); svg.setAttribute('class', 'spark');
    svg.setAttribute('role', 'img'); svg.setAttribute('aria-label', '近60条趋势收盘价，纵轴自动缩放');
    const line = document.createElementNS(ns, 'polyline');
    line.setAttribute('points', points.map((v, i) => `${2 + i / (points.length - 1) * 96},${range ? 29 - (v - min) / range * 26 : 16}`).join(' '));
    svg.append(line); return svg;
  }
  const good = assets.filter(a => number(a.close));
  const fresh = assets.filter(a => a.quality === 'ok');
  const yes = good.filter(a => a.state === 'YES').length;
  const observedDates = good.map(a => a.date).sort();
  const notice = [
    `数据获取尝试：${data.attempted_at || '尚未获取'}；页面生成：${data.built_at || '未知'}。`,
    `预期收盘日期：${data.expected_date || '未知'}（${data.calendar_basis || '未核实'}）；可用报价 ${good.length}/${assets.length}。`
  ];
  if (isOld(data)) notice.push('距离上次获取尝试已超过36小时或从未获取。休市也可能触发此提示，请核对每行行情日期。');
  if (good.length !== assets.length || fresh.length !== assets.length) notice.push('部分标的缺失、滞后或使用缓存；下方不把缓存标成最新，也不以零替代缺失值。');
  el('notice').textContent = notice.join('\n');
  [[`${good.length} / ${assets.length}`, '有报价 / 已配置'], [yes, 'YES 状态（含缓存）'],
    [observedDates.at(-1) || '—', '最新可用行情日'], [good.length - fresh.length, '非本次有效报价']].forEach(([v, label]) => {
    const box = node('div', undefined, 'metric'); box.append(node('strong', v), node('span', label)); el('metrics').append(box);
  });
  function renderMarket() {
    const body = el('market'); body.replaceChildren();
    const filter = el('filter').value;
    for (const a of assets.filter(a => filter === 'all' || a.kind === filter)) {
      const row = node('tr');
      cell(row, a.name).append(node('small', a.code + ' · ' + (a.kind === 'etf' ? 'ETF' : '指数')));
      cell(row, a.date || '—', a.quality === 'ok' ? '' : 'warning').append(node('small', quality[a.quality] || '未知'));
      cell(row, fmt(a.close, 3)); cell(row, pct(a.pct_chg), signedClass(a.pct_chg));
      const state = cell(row);
      const tag = node('span', a.state || 'UNKNOWN', 'tag ' + ({ YES: 'yes', NO: 'no', FLAT: 'flat' }[a.state] || ''));
      tag.title = a.transition_date ? `可观察到的状态转换：${a.transition_date}` : `未观察到转换；观察起点：${a.observed_since || '不足20条'}`;
      state.append(tag);
      const ma = cell(row, fmt(a.ma20, 4));
      ma.title = `${a.trend_basis || '无趋势数据'}；趋势收盘 ${fmt(a.trend_close, 4)}；下日同尺度临界值 ${fmt(a.next_threshold, 4)}`;
      cell(row, pct(a.deviation));
      cell(row, a.duration == null ? '—' : (a.left_censored ? '≥' : '') + a.duration);
      const score = cell(row, fmt(a.score, 1));
      score.title = a.score_parts ? `趋势 ${a.score_parts.trend}/25，量价 ${a.score_parts.volume_price}/25，价格位置 ${a.score_parts.price_location}/20；归一到100。` : '有效历史或成交额等输入不足，不评分';
      const ranks = cell(row, `${fmt(a.price_percentile, 1)} / ${fmt(a.amount_percentile, 1)}`);
      ranks.title = `价格 ${a.price_samples || 0} 个、成交额 ${a.amount_samples || 0} 个历史样本；单位百分位`;
      cell(row).append(spark(a.history)); body.append(row);
    }
  }
  el('filter').addEventListener('change', renderMarket); renderMarket();
  for (const a of assets.filter(a => a.kind === 'etf')) {
    const option = node('option', `${a.name} (${a.code})`); option.value = a.id; el('asset').append(option);
  }
  let positions = [];
  try { positions = parsePositions(localStorage.getItem(KEY)); }
  catch (error) { el('form-message').textContent = '无法读取本地持仓：' + error.message; }
  function save(next) {
    // Re-read before writing so a malformed local store is not silently destroyed.
    try { parsePositions(localStorage.getItem(KEY)); }
    catch (_) { if (!window.confirm('本地持仓损坏或不可读。覆盖原有记录并保存本次输入？')) return false; }
    try { localStorage.setItem(KEY, JSON.stringify(next)); positions = next; el('form-message').textContent = '已保存到当前浏览器，未上传。'; renderPositions(); return true; }
    catch (_) { el('form-message').textContent = '浏览器禁止本地存储或空间不足，本次修改未保存。'; return false; }
  }
  function renderPositions() {
    const t = portfolioTotals(positions, assets);
    const body = el('positions'); body.replaceChildren();
    if (!positions.length) { const r = node('tr'); const c = cell(r, '尚未添加本地持仓。不会自动导入任何示例仓位。'); c.colSpan = 7; body.append(r); }
    for (const p of t.rows) {
      const r = node('tr');
      cell(r, p.asset ? p.asset.name : p.id);
      cell(r, `${fmt(p.cost, 4)} / ${fmt(p.quantity, 4)}`);
      cell(r, p.asset ? fmt(p.asset.close, 3) : '—').append(node('small', p.asset ? (p.asset.date || '无行情') + ' · ' + (quality[p.asset.quality] || '未知') : '不在当前公开池'));
      cell(r, fmt(p.marketValue)); cell(r, fmt(p.profit), signedClass(p.profit)); cell(r, pct(p.returnPct), signedClass(p.returnPct));
      const remove = node('button', '删除', 'secondary'); remove.type = 'button';
      remove.addEventListener('click', () => { if (window.confirm('删除此条本地持仓？')) save(positions.filter(item => item.id !== p.id)); });
      cell(r).append(remove); body.append(r);
    }
    const summary = el('portfolio-summary');
    if (!positions.length) summary.textContent = '输入成本与持有份数，浏览器将使用公开收盘价在本地计算。';
    else if (t.mixedDates) summary.textContent = '持仓报价日期不一致，不汇总市值和收益；请分别查看各行。';
    else if (!t.validCount) summary.textContent = '持仓均无有效报价，暂不计算汇总。';
    else summary.textContent = `可估算 ${t.validCount}/${positions.length} 项 · 成本 ${fmt(t.cost)} 元 · 市值 ${fmt(t.value)} 元 · 浮动盈亏 ${fmt(t.profit)} 元（${pct(t.returnPct)}）\n` +
      (t.missingCount ? '这是有效报价子集的汇总，不是全部持仓收益。 ' : '') + '未计费用、分红与已实现盈亏；请核对报价日期和缓存标记。';
  }
  el('position-form').addEventListener('submit', event => {
    event.preventDefault();
    const p = { id: el('asset').value, cost: Number(el('cost').value), quantity: Number(el('quantity').value) };
    if (!validPosition(p) || !byId.has(p.id)) { el('form-message').textContent = '请输入有效ETF、正数成本和份数。'; return; }
    const next = positions.filter(item => item.id !== p.id); next.push(p);
    if (next.length > 500) { el('form-message').textContent = '本地持仓最多500项。'; return; }
    save(next);
  });
  el('clear').addEventListener('click', () => { if (window.confirm('清空当前浏览器的全部本地持仓？此操作不能撤销。')) save([]); });
  renderPositions();
})();
