'use strict';
/* 本地持仓模块测试：纯函数 + 不联网约束。 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const api = require('../web/portfolio.js');

let count = 0;
function test(name, fn) { fn(); count++; console.log('PASS ' + name); }

const p = { id: 'etf:588000', cost: 2, quantity: 100 };
const q = { id: 'etf:159915', cost: 4, quantity: 200 };
const a = { id: p.id, close: 3, date: '2026-12-04', quality: 'ok' };

test('empty local portfolio', () => assert.deepEqual(api.parsePositions(null), []));
test('reject zero cost', () => assert.throws(() => api.parsePositions(JSON.stringify([{ ...p, cost: 0 }]))));
test('reject negative quantity', () => assert.equal(api.validPosition({ ...p, quantity: -1 }), false));
test('reject infinite notional', () => assert.equal(api.validPosition({ ...p, cost: 1e308, quantity: 1e308 }), false));
test('reject index holdings', () => assert.equal(api.validPosition({ ...p, id: 'index:000300' }), false));
test('reject duplicate ids', () => assert.throws(() => api.parsePositions(JSON.stringify([p, p]))));
test('strip unrelated private fields', () => assert.deepEqual(api.parsePositions(JSON.stringify([{ ...p, secret: 'x' }])), [p]));
test('quantity-based pnl', () => {
  const t = api.portfolioTotals([p], [a]);
  assert.equal(t.value, 300); assert.equal(t.profit, 100); assert.equal(t.returnPct, 50);
});
test('missing quote excluded, not zeroed', () => {
  const t = api.portfolioTotals([p, q], [a]);
  assert.equal(t.missingCount, 1); assert.equal(t.cost, 200);
  assert.equal(t.value, 300); assert.equal(t.rows[1].profit, null);
});
test('mixed dates prevent aggregate display', () => {
  const t = api.portfolioTotals([p, q], [a, { id: q.id, close: 4, date: '2026-12-03' }]);
  assert.equal(t.mixedDates, true);
});
test('old build detection', () => assert.equal(api.isOld('2026-01-01T00:00:00Z', Date.parse('2026-01-03T00:00:00Z')), true));
test('no fetch timestamp is not fresh', () => assert.equal(api.isOld(''), true));

const src = fs.readFileSync(path.join(__dirname, '..', 'web', 'portfolio.js'), 'utf8');
test('portfolio module makes no network calls', () => {
  assert.equal(/\bfetch\s*\(/.test(src), false);
  assert.equal(/XMLHttpRequest|WebSocket|sendBeacon|navigator\.sendBeacon/.test(src), false);
});

console.log(`${count} JavaScript tests passed`);
