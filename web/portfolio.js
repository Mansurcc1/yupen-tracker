/* 本地持仓：只用 localStorage，不发任何网络请求。构建时会内联进 index.html。 */
(function (root) {
  'use strict';
  var KEY_BASE = 'sector-radar-v2.local.positions.v1';
  function number(x) { return typeof x === 'number' && Number.isFinite(x); }
  function validPosition(p) {
    return !!p && typeof p === 'object' && /^etf:\d{6}$/.test(p.id) &&
      number(p.cost) && p.cost > 0 && number(p.quantity) && p.quantity > 0 &&
      Number.isFinite(p.cost * p.quantity);
  }
  function parsePositions(text) {
    var data = JSON.parse(text || '[]');
    if (!Array.isArray(data) || data.length > 500 || !data.every(validPosition) ||
        new Set(data.map(function (p) { return p.id; })).size !== data.length) {
      throw new Error('本地持仓格式损坏，未自动覆盖。');
    }
    return data.map(function (p) { return { id: p.id, cost: p.cost, quantity: p.quantity }; });
  }
  function portfolioTotals(positions, assets) {
    var quotes = new Map(assets.map(function (a) { return [a.id, a]; }));
    var rows = positions.map(function (p) {
      var a = quotes.get(p.id);
      var costValue = p.cost * p.quantity;
      var marketValue = a && number(a.close) && a.close > 0 ? a.close * p.quantity : null;
      var usable = number(marketValue) && number(costValue);
      return Object.assign({}, p, {
        asset: a, costValue: costValue, marketValue: usable ? marketValue : null,
        profit: usable ? marketValue - costValue : null,
        returnPct: usable ? (marketValue / costValue - 1) * 100 : null
      });
    });
    var valid = rows.filter(function (r) { return number(r.marketValue); });
    var mixedDates = new Set(valid.map(function (r) { return r.asset.date; })).size > 1;
    var totalCost = valid.reduce(function (sum, r) { return sum + r.costValue; }, 0);
    var totalValue = valid.reduce(function (sum, r) { return sum + r.marketValue; }, 0);
    return {
      rows: rows, validCount: valid.length, missingCount: rows.length - valid.length,
      mixedDates: mixedDates, cost: totalCost, value: totalValue,
      profit: totalValue - totalCost,
      returnPct: totalCost > 0 ? (totalValue / totalCost - 1) * 100 : null
    };
  }
  function isOld(attemptedAt, now) {
    var t = Date.parse(attemptedAt || '');
    now = now || Date.now();
    return !Number.isFinite(t) || now - t > 36 * 3600000;
  }
  var api = { validPosition: validPosition, parsePositions: parsePositions,
              portfolioTotals: portfolioTotals, isOld: isOld, KEY_BASE: KEY_BASE };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (typeof document === 'undefined') return;

  // ---------- 浏览器渲染 ----------
  function mount(data) {
    var assets = Array.isArray(data.assets) ? data.assets : [];
    var KEY = KEY_BASE + (typeof location !== 'undefined' ? ':' + location.pathname.replace(/\/[^/]*$/, '/') : '');
    var el = function (id) { return document.getElementById(id); };
    var fmt = function (v, p) {
      return number(v) ? v.toLocaleString('zh-CN', { minimumFractionDigits: p == null ? 2 : p,
        maximumFractionDigits: p == null ? 2 : p }) : '—';
    };
    var pct = function (v) { return number(v) ? fmt(v) + '%' : '—'; };
    var signed = function (v) { return number(v) ? (v > 0 ? 'pj-up' : v < 0 ? 'pj-down' : '') : ''; };
    var QUALITY = { ok: '本次获取', stale: '日期滞后', cached: '缓存 / 更新失败',
                    missing: '缺失', invalid: '校验失败' };
    function node(tag, text, cls) {
      var n = document.createElement(tag);
      if (text !== undefined) n.textContent = String(text);
      if (cls) n.className = cls;
      return n;
    }
    function cell(row, text, cls) { var td = node('td', text, cls); row.append(td); return td; }

    assets.filter(function (a) { return a.kind === 'etf'; }).forEach(function (a) {
      var o = node('option', a.name + ' (' + a.code + ')'); o.value = a.id; el('asset').append(o);
    });
    var positions = [];
    try { positions = parsePositions(localStorage.getItem(KEY)); }
    catch (error) { el('form-message').textContent = '无法读取本地持仓：' + error.message; }
    function save(next) {
      try { parsePositions(localStorage.getItem(KEY)); }
      catch (_) { if (!window.confirm('本地持仓损坏或不可读。覆盖原有记录并保存本次输入？')) return false; }
      try {
        localStorage.setItem(KEY, JSON.stringify(next));
        positions = next;
        el('form-message').textContent = '已保存到当前浏览器，未上传。';
        renderPositions();
        return true;
      } catch (_) {
        el('form-message').textContent = '浏览器禁止本地存储或空间不足，本次修改未保存。';
        return false;
      }
    }
    function renderPositions() {
      var t = portfolioTotals(positions, assets);
      var body = el('positions'); body.replaceChildren();
      if (!positions.length) {
        var r = node('tr'); var c = cell(r, '尚未添加本地持仓。不会自动导入任何示例仓位。');
        c.colSpan = 7; body.append(r);
      }
      t.rows.forEach(function (p) {
        var tr = node('tr');
        cell(tr, p.asset ? p.asset.name : p.id).append(node('small', p.id));
        cell(tr, fmt(p.cost, 4) + ' / ' + fmt(p.quantity, 4));
        cell(tr, p.asset ? fmt(p.asset.close, 3) : '—').append(node('small',
          p.asset ? (p.asset.date || '无行情') + ' · ' + (QUALITY[p.asset.quality] || '未知') : '不在当前 ETF 池'));
        cell(tr, fmt(p.marketValue));
        cell(tr, fmt(p.profit), signed(p.profit));
        cell(tr, pct(p.returnPct), signed(p.returnPct));
        var rm = node('button', '删除', 'pj-btn pj-secondary'); rm.type = 'button';
        rm.addEventListener('click', function () {
          if (window.confirm('删除此条本地持仓？')) save(positions.filter(function (x) { return x.id !== p.id; }));
        });
        cell(tr).append(rm);
        body.append(tr);
      });
      var sum = el('portfolio-summary');
      if (!positions.length) sum.textContent = '输入成本与持有份数，浏览器将用公开收盘价在本地计算。';
      else if (t.mixedDates) sum.textContent = '持仓报价日期不一致，不汇总市值和收益；请分别查看各行。';
      else if (!t.validCount) sum.textContent = '持仓均无有效报价，暂不计算汇总。';
      else {
        sum.textContent = '可估算 ' + t.validCount + '/' + positions.length + ' 项 · 成本 ' +
          fmt(t.cost) + ' 元 · 市值 ' + fmt(t.value) + ' 元 · 浮动盈亏 ' + fmt(t.profit) +
          ' 元（' + pct(t.returnPct) + '）' +
          (t.missingCount ? ' · 这是有效报价子集的汇总，不是全部持仓收益' : '') +
          '；未计费用、分红与已实现盈亏。';
      }
    }
    el('position-form').addEventListener('submit', function (event) {
      event.preventDefault();
      var p = { id: el('asset').value, cost: Number(el('cost').value), quantity: Number(el('quantity').value) };
      var byId = new Set(assets.map(function (a) { return a.id; }));
      if (!validPosition(p) || !byId.has(p.id)) {
        el('form-message').textContent = '请输入有效 ETF、正数成本和份数。'; return;
      }
      var next = positions.filter(function (x) { return x.id !== p.id; });
      next.push(p);
      if (next.length > 500) { el('form-message').textContent = '本地持仓最多 500 项。'; return; }
      save(next);
    });
    el('clear').addEventListener('click', function () {
      if (window.confirm('清空当前浏览器的全部本地持仓？此操作不能撤销。')) save([]);
    });
    renderPositions();
  }
  root.SectorPortfolio = { mount: mount, api: api };
})(typeof window !== 'undefined' ? window : globalThis);
