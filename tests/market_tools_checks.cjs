// Execute the deployed JS helpers without a network connection or browser.
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const {slice} = require('./site_assets.cjs');

const chart = {};
vm.runInNewContext(slice('function klineSessions(', 'function mountKlineTools('), chart);
const candles = ['2024-05-29', '2024-05-30', '2024-06-02'].map((day, i) => ({
  time: Date.parse(day + 'T17:00:00Z') / 1000, open: 10 + i, high: 16 + i, low: 9 - i, close: 12 + i
}));
const volumes = candles.map(({time}, i) => ({time, value: i + 1}));
const days = chart.klineSessions({candles, volumes});
assert.equal(days[0].date, '2024-05-30');
assert.equal(chart.klineSessions({candles, volumes: volumes.slice(1)}).length, 0);
assert.equal(chart.klineBars(days, 'day').length, 3);
for (const frame of ['week', 'month']) {
  const bars = chart.klineBars(days, frame);
  assert.equal(bars.length, 2);
  const b = bars[0];
  assert.deepEqual([b.start, b.date, b.open, b.high, b.low, b.close, b.volume],
    ['2024-05-30', '2024-05-31', 10, 17, 8, 13, 3]);
}
assert.equal(days[0].close, 12);
const indicators = chart.klineIndicators(Array.from({length: 21}, (_, i) => ({
  high: i + 3, low: i + 1, close: i + 2
})));
assert.equal(indicators.ma20[18], null);
assert.equal(indicators.ma20[19], 11.5);
assert.equal(indicators.rsi.at(-1), 100);
assert.ok(indicators.upper[20] > 12.5 && indicators.lower[20] < 12.5);

const ctx = {localStorage: {}, showToast() {}, label: s => s, warn() {}, active: 'war'};
let saved;
ctx.localStorage.getItem = () => saved;
ctx.localStorage.setItem = (_, json) => { saved = json; };
vm.runInNewContext(slice('function partition(', 'let currentMap =') +
  slice('const valid = ticker =>', 'const name = ticker =>') +
  slice("const storageKey = 'market-watch-v1'", "preparePicker('watch',"), ctx);
const areas = [];
ctx.partition([{area: 7}, {area: 2}, {area: 1}], 0, 0, 100, 50,
  (_, x, y, w, h) => areas.push(w * h));
assert.deepEqual(areas.map(v => +v.toFixed(8)), [3500, 1000, 500]);
ctx.addWatch('6488.TWO');
ctx.addWatch('6488.TWO');
ctx.addWatch('2330.TW');
assert.deepEqual(JSON.parse(saved).groups[0].items, ['6488.TWO', '2330.TW']);
saved = '{"index":0,"groups":[{"name":"test","items":["bad"]}]}';
assert.equal(ctx.readGroups().groups[0].items.length, 0);

async function compareChecks() {
  const series = [new Map([['A', 100], ['B', 80], ['D', 110]]), new Map([['A', 20], ['C', 60], ['D', 10]])];
  const context = {
    compare: ['2330.TW', '6488.TWO'], compareVersion: 0, comparison: null,
    plot: {replaceChildren() {}}, by: () => ({value: '20', replaceChildren() {}, append() {}}),
    market: async () => null, daily: async symbol => series[context.compare.indexOf(symbol)],
    action: () => ({style: {}}), element: () => ({append() {}}), color() {}, label() {},
    tone() {}, pct() {}, fmt() {}, renderLegend() {}, drawComparison() {}
  };
  vm.runInNewContext(slice('function metrics(symbol,', "preparePicker('compare',"), context);
  await context.refreshCompare();
  assert.deepEqual([...context.comparison.dates], ['A', 'D']);
  assert.deepEqual(context.comparison.series.map(s => Math.round(s.changes[1])), [10, -50]);
  series[1].delete('D');
  await context.refreshCompare();
  assert.equal(context.comparison, null);
}

async function offlineChecks() {
  const events = {};
  const origin = 'https://example.org';
  const requests = [];
  const cache = {add: req => requests.push(req), match: file => file};
  const worker = {
    URL, self: {location: {origin}, addEventListener: (name, fn) => { events[name] = fn; }},
    caches: {open: async () => cache}, fetch: async () => { throw Error('offline'); },
    Request: class { constructor(url, options) { this.url = url; this.options = options; } }
  };
  vm.runInNewContext(fs.readFileSync('static/sw.js', 'utf8'), worker);
  let install;
  events.install({waitUntil: p => { install = p; }});
  await install;
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, '/static/offline.html');
  assert.equal(requests[0].options.credentials, 'omit');
  function intercept(path, mode = 'navigate', method = 'GET') {
    let response;
    events.fetch({request: {url: origin + path, method, mode}, respondWith: p => { response = p; }});
    return response;
  }
  for (const path of ['/history', '/api/market-heatmap', '/login']) assert.equal(intercept(path), undefined);
  assert.equal(intercept('/', 'cors'), undefined);
  assert.equal(intercept('/', 'navigate', 'POST'), undefined);
  assert.equal(await intercept('/'), '/static/offline.html');
}

Promise.all([compareChecks(), offlineChecks()]).catch(error => {
  console.error(error);
  process.exitCode = 1;
});
