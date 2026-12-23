// Execute the deployed JS helpers without a network connection or browser.
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const {slice} = require('./site_assets.cjs');

const chart = {};
vm.runInNewContext(slice('function klineSessions(', 'function mountKlineTools('), chart);
for (const source of ['twse', 'tpex']) {
  const status = (clock, from_cache = false) => chart.klineSessionStatus('2025-01-02',
    {route: {source}, from_cache}, Date.parse('2025-01-02T' + clock + ':00+08:00'));
  assert.match(status('09:30'), /盤中，尚未收盤/);
  assert.equal(status('13:30'), '');
  assert.match(status('13:31', true), /待確認/);
}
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
  const series = [new Map([[1, 100], [2, 80], [4, 110]]), new Map([[1, 20], [3, 60], [4, 10]])];
  const compare = ['2330.TW', '6488.TWO'];
  const requests = [], labels = [];
  let now = 0;
  const node = () => ({style: {}, append() {}});
  const context = {
    compare, compareVersion: 0, comparison: null,
    Date: class extends Date { static now() { return now; } },
    plot: {replaceChildren() {}}, by: () => ({value: '120', replaceChildren() {}, append() {}}),
    async apiCall(url) {
      requests.push(url);
      if (url.startsWith('/api/')) {
        return {status: 'partial', data: {period:'1d', items:[{ticker: compare[0], price: 110}]}};
      }
      const i = compare.findIndex(symbol => url.startsWith('/kline/' + symbol + '?'));
      return {status: 'success', route: {source: i ? 'twse' : 'yahoo'},
        candles: [...series[i]].map(([day, close]) => ({time: Date.UTC(2024, 0, day) / 1000, close}))};
    },
    action: node, svgNode: node, element(tag, text) {
      if (tag === 'small') labels.push(text);
      return node();
    },
    color() {}, label() {}, tone() {}, pct() {}, fmt() {}, renderLegend() {}, drawComparison() {}
  };
  vm.runInNewContext(slice('const valid = ticker =>', 'const name = ticker =>') +
    slice('const directory = new Map();', 'function preparePicker(') +
    slice('function sparkline(history)', 'const storageKey =') +
    slice('function metrics(symbol,', "preparePicker('compare',"), context);
  await context.market();
  now = 14999;
  await context.market();
  assert.equal(requests.length, 1);
  now = 15000;
  await context.market();
  assert.equal(requests.length, 2);
  requests.length = 0;
  for (const symbol of compare) context.sparkline(await context.daily(symbol));
  assert.deepEqual(requests, compare.map(symbol => '/kline/' + symbol + '?days=180'));
  assert.ok(labels.includes('Yahoo Finance') && labels.includes('證交所備援'));
  requests.length = labels.length = 0;
  await context.refreshCompare();
  assert.deepEqual(requests, compare.map(symbol => '/kline/' + symbol + '?days=365'));
  assert.ok(labels.includes('Yahoo Finance') && labels.includes('證交所備援'));
  assert.deepEqual([...context.comparison.dates], ['2024-01-01', '2024-01-04']);
  assert.deepEqual(context.comparison.series.map(s => Math.round(s.changes[1])), [10, -50]);
  series[1].delete(4);
  await context.refreshCompare(true);
  assert.equal(context.comparison, null);
}

async function offlineChecks() {
  const events = {};
  const origin = 'https://example.org';
  const requests = [];
  const opened = [], removed = [];
  const cache = {add: req => requests.push(req), match: file => file};
  const worker = {
    URL, self: {location: {origin}, addEventListener: (name, fn) => { events[name] = fn; }},
    caches: {
      open: async name => { opened.push(name); return cache; },
      keys: async () => ["market-offline-v1", ...opened, "other-app-cache"],
      delete: async name => removed.push(name)
    }, fetch: async () => { throw Error('offline'); },
    Request: class { constructor(url, options) { this.url = url; this.options = options; } }
  };
  vm.runInNewContext(fs.readFileSync('static/sw.js', 'utf8'), worker);
  let install;
  events.install({waitUntil: p => { install = p; }});
  await install;
  assert.match(opened[0], /^market-offline-v(?:[2-9]|[1-9]\d+)$/);
  worker.self.clients = {claim() {}};
  let migration;
  events.activate({waitUntil: p => { migration = p; }});
  await migration;
  assert.deepEqual(removed, ["market-offline-v1"]);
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
  assert.equal(intercept('/?account=1'), undefined);
  assert.equal(intercept('/macro'), undefined);
  const boardURL = origin + '/public-board.html';
  const now = 1800000000000;
  worker.Date = {now: () => now};
  worker.AbortSignal = {timeout: () => ({})};
  const response = (extra = {}) => {
    const values = {'X-Board-Time': now / 1000, 'X-Board-Copy': '1', 'Content-Type': 'text/html',
                    'Vary': 'Accept-Encoding, X-Board-Copy, Cookie, Authorization', ...extra};
    return {url: boardURL, type: 'basic', status: 200, headers: {get: key => values[key]}};
  };
  const valid = response();
  worker.self.clients.claim = () => {};
  worker.caches.keys = async () => ['market-public-board-v0', 'market-public-board-v1', 'other'];
  events.activate({waitUntil: p => { migration = p; }});
  await migration;
  assert.deepEqual(removed, ['market-offline-v1', 'market-public-board-v0']);
  const puts = [], expired = [], reads = [];
  cache.put = (key, data) => puts.push([key, data]);
  cache.delete = key => expired.push(key.url);
  const save = async data => {
    worker.fetch = async key => {reads.push(key); return data;};
    let done;
    events.message({data: 'refresh-public-board', waitUntil: p => {done = p;}});
    await done;
  };
  for (const bad of [response({Vary:'*'}), response({'Cache-Control':'private'}),
      response({'Cache-Control':'no-store'}), response({'X-Board-Copy':null}),
      {...valid, url: origin + '/login'}, {...valid, redirected:true}, {...valid, status:503}]) await save(bad);
  assert.equal(puts.length, 0);
  await save(valid);
  assert.equal(puts.length, 1);
  assert.ok(reads.every(k => k.url === boardURL && k.options.credentials === 'omit'));
  assert.equal(puts[0][0], reads.at(-1));
  cache.match = key => key.options.headers['X-Board-Copy'] === '1' ? valid : null;
  worker.fetch = async () => 'network';
  assert.equal(await intercept('/'), valid);
  cache.match = () => response({'X-Board-Time':now / 1000 - 21600});
  assert.equal(await intercept('/'), 'network');
  assert.deepEqual(expired, [boardURL]);
}

Promise.all([compareChecks(), offlineChecks()]).catch(error => {
  console.error(error);
  process.exitCode = 1;
});
