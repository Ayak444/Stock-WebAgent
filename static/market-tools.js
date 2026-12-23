// Public close data is shared only in memory. Group membership stays on this device.
const activateMarketPage = (() => {
  'use strict';
  const by = id => document.getElementById(id);
  const element = (tag, text = '', className = '') => {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  };
  function action(label, callback, className = 'btn-outline') {
    const node = element('button', label, className);
    node.type = 'button';
    node.addEventListener('click', callback);
    return node;
  }
  const warn = text => showToast(text, 'warning');
  const pct = value => Number.isFinite(value) ? (value > 0 ? '+' : '') + fmt(value) + '%' : '—';
  const tone = value => value > 0 ? 'quote-rise' : value < 0 ? 'quote-fall' : '';
  const code = ticker => ticker.split('.')[0];
  const valid = ticker => typeof ticker === 'string' && /^\d{4,6}[A-Z]?\.TWO?$/.test(ticker);
  const name = ticker => directory.get(ticker)?.name || stockNames[code(ticker)] || '';
  const label = ticker => (code(ticker) + ' ' + name(ticker)).trim();
  const directory = new Map();
  const ttl = 300000;
  const pending = new Map();
  const cache = new Map();
  let active = 'war';
  async function request(key, force, read) {
    if (pending.has(key)) return pending.get(key);
    const hit = cache.get(key);
    if (!force && hit && Date.now() < hit.expires) return hit.value;
    if (force) cache.delete(key);
    const task = read().then(value => {
      if (value && !value.unavailable) {
        if (cache.size >= 50) cache.delete(cache.keys().next().value);
        const pendingUpdate = value.quote_snapshot && value.quote_snapshot.state !== 'live';
        cache.set(key, {expires: Date.now() + (value.partial || pendingUpdate ? 15000 : ttl), value});
      }
      return value;
    }).catch(() => null).finally(() => pending.delete(key));
    pending.set(key, task);
    return task;
  }
  function market(period = '1d', force = false) {
    return request(period, force, async () => {
      const result = await apiCall('/api/market-heatmap?period=' + period);
      const data = result?.data;
      if (data?.quote_snapshot?.state === 'unavailable' && (!data.items?.length || result.status === 'unavailable')) {
        return {unavailable:true, items:[], quote_snapshot:data.quote_snapshot};
      }
      if (!['success', 'partial'].includes(result?.status) || !Array.isArray(data?.items) || data.period !== period) return null;
      const items = data.items.filter(row => valid(row?.ticker) && row.price > 0);
      if (!items.length) return null;
      for (const row of items) directory.set(row.ticker, row);
      return {...data, items, partial: result.status === 'partial'};
    });
  }
  function daily(ticker, force = false, days = 180) {
    return request(ticker + ':' + days, force, async () => {
      const data = await apiCall('/kline/' + ticker + '?days=' + days);
      if (data?.status !== 'success' || !Array.isArray(data.candles)) return null;
      const prices = new Map();
      for (const row of data.candles) {
        if (!(row?.time > 0 && row.time < 1e10 && Number.isFinite(row.close) && row.close > 0)) continue;
        const date = new Date(row.time * 1000 + 28800000).toISOString().slice(0, 10);
        prices.set(date, row.close);
      }
      const source = data.route?.source === 'twse' ? '證交所備援' :
        data.route?.source === 'yahoo' ? 'Yahoo Finance' : '來源未提供';
      return prices.size ? {prices, source} : null;
    });
  }
  function preparePicker(id, add) {
    const input = by(id + '-input');
    input.addEventListener('input', () => {
      const q = input.value.trim().toUpperCase();
      const matches = q ? [...directory.values()].filter(row => row.ticker.includes(q) || row.name?.includes(q)) : [];
      by('market-symbols').replaceChildren(...matches.slice(0, 12).map(row => new Option(row.name + ' · ' + row.market, row.ticker)));
    });
    by(id + '-form').addEventListener('submit', async event => {
      event.preventDefault();
      const q = input.value.trim().toUpperCase();
      if (!q) return;
      if (!directory.size) await market();
      if (q !== input.value.trim().toUpperCase() || !input.closest('.page.active')) return;
      const match = [...directory.values()].find(row => code(row.ticker) === q || row.name === q || row.ticker === q);
      const ticker = match?.ticker || (valid(q) && !directory.size ? q : '');
      if (!ticker) return warn(directory.size ? '找不到股票，請選擇清單中的代號。' : '行情清單暫缺，請輸入完整代號，如 6488.TWO。');
      if (add(ticker)) input.value = '';
    });
  }
  const research = symbol => {
    expand(false);
    if (setWorkspaceTicker(symbol)) switchWorkspaceTool('overview');
  };

  // Split the longer side at the nearest half-weight boundary. Percentages
  // preserve each stock's cap share even when a single name dominates.
  function partition(rows, x, y, width, height, draw) {
    if (rows.length === 1) return draw(rows[0], x, y, width, height);
    const total = rows.reduce((sum, row) => sum + row.area, 0);
    let cut = 1;
    let weight = rows[0].area;
    while (cut < rows.length - 1 && weight + rows[cut].area / 2 < total / 2) {
      weight += rows[cut++].area;
    }
    const wide = width > height;
    const w = wide ? width * weight / total : width;
    const h = wide ? height : height * weight / total;
    partition(rows.slice(0, cut), x, y, w, h, draw);
    partition(rows.slice(cut), wide ? x + w : x, wide ? y : y + h, wide ? width - w : width, wide ? height : height - h, draw);
  }
  let currentMap = null;
  let stocks = [];
  let selected = '';
  let heatVersion = 0;
  const map = by('heat-map');
  function inspect(row) {
    selected = row.ticker;
    for (const node of map.children) node.setAttribute('aria-pressed', String(node.dataset.symbol === selected));
    const identity = element('div');
    identity.append(element('strong', label(selected)), element('span', row.market + ' · ' + row.industry, 'tool-note'));
    const price = element('div');
    price.append(element('strong', fmt(row.price) + '　' + pct(row.change_pct), tone(row.change_pct)),
      element('span', by('heat-weight').selectedOptions[0].text + ' ' + fmt(row.area / 1e8, 2) + ' 億', 'tool-note'));
    const buttons = element('div', '', 'tool-row');
    buttons.append(action('加入自選', () => addWatch(row.ticker)), action('比較', () => {
      if (compare.includes(selected) || addCompare(selected)) navigateTo('compare');
    }), action('個股研究', () => research(row.ticker), 'btn-analyze'));
    by('heat-selection').replaceChildren(identity, price, buttons);
  }
  function layout() {
    const width = map.clientWidth, height = map.clientHeight;
    if (!width || !height || !stocks.length) return;
    const cells = [];
    partition(stocks, 0, 0, width, height, (row, x, y, w, h) => {
      const delta = row.change_pct;
      const band = !Number.isFinite(delta) ? 0 : Math.sign(delta) * (Math.abs(delta) >= 5 ? 3 : Math.abs(delta) >= 2 ? 2 : 1);
      const cell = action('', () => inspect(row), 'heat-tile');
      cell.dataset.symbol = row.ticker;
      cell.title = label(row.ticker) + '　' + pct(delta);
      cell.setAttribute('aria-label', cell.title);
      cell.setAttribute('aria-pressed', String(row.ticker === selected));
      Object.assign(cell.style, {
        left: x / width * 100 + '%', top: y / height * 100 + '%',
        width: w / width * 100 + '%', height: h / height * 100 + '%',
        background: 'var(--heat-' + (3 + band) + ')'
      });
      const size = Math.min(30, Math.floor(Math.min(w / 4.8, h / 3.2)));
      const title = row.name && w > row.name.length * 12 + 8 ? row.name : code(row.ticker);
      if (w >= 31 && h >= 18) cell.append(element('strong', title));
      if (h >= 37 && w >= 46) cell.append(element('span', pct(delta)));
      if (h > 96 && w > 120) cell.prepend(element('small', code(row.ticker)));
      cell.style.fontSize = Math.max(11, size) + 'px';
      cells.push(cell);
    });
    map.replaceChildren(...cells);
  }
  function applyFilters() {
    if (!currentMap) return;
    const marketName = by('heat-market').value;
    const industry = by('heat-industry').value;
    const weight = by('heat-weight').value;
    const matching = currentMap.items.filter(row => (!marketName || row.market === marketName) &&
      (!industry || row.industry === industry) && Number.isFinite(row[weight]) && row[weight] > 0);
    stocks = matching.sort((a, b) => b[weight] - a[weight]).slice(0, Number(by('heat-size').value)).map(row => ({...row, area:row[weight]}));
    const dates = (currentMap.base_date ? currentMap.base_date + ' 至 ' : '') + currentMap.as_of;
    by('heat-status').textContent = (currentMap.partial ? '資料不完整 · ' : '') + dates + ' 收盤　' +
      (stocks.length ? '顯示 ' + stocks.length + ' / ' + matching.length + ' 檔' : '沒有符合的股票，請調整篩選。');
    const counts = Object.entries(currentMap.coverage?.counts || {}).map(([key, n]) => key + ' ' + n + ' 檔').join('、');
    const missing = stocks.filter(row => !Number.isFinite(row.change_pct)).length;
    if (missing) by('heat-status').textContent += '　' + missing + ' 檔缺漲跌基期';
    const notice = quoteSnapshotNotice(currentMap.quote_snapshot);
    if (notice) by('heat-status').append(element('small', notice, 'tool-note'));
    const note = weight === 'market_cap' ? '市值依股數與收盤價估算，缺股數者略過。' : '僅列有成交金額的股票。';
    by('heat-source').textContent = counts + '　·　未還原權息。' + note + ' 資料來源為' + (currentMap.source || 'TWSE / TPEx');
    map.replaceChildren();
    by('heat-selection').replaceChildren();
    map.hidden = !stocks.length;
    if (stocks.length) {
      inspect(stocks.find(row => row.ticker === selected) || stocks[0]);
      layout();
    }
  }
  async function refreshMap(force = false) {
    const version = ++heatVersion;
    currentMap = null;
    stocks = [];
    map.hidden = true;
    map.replaceChildren();
    by('heat-source').textContent = '';
    by('heat-selection').replaceChildren();
    by('heat-status').textContent = '正在整理上市、上櫃行情…';
    const data = await market(by('heat-period').value, force);
    if (version !== heatVersion) return;
    if (!data || data.unavailable) {
      by('heat-status').textContent = quoteSnapshotNotice(data?.quote_snapshot) || '這段期間的行情暫缺，請改選期間或更新行情。';
      return;
    }
    currentMap = data;
    const industries = by('heat-industry');
    const prev = industries.value;
    const labels = [...new Set(data.items.map(row => row.industry).filter(Boolean))].sort((a,b) => a.localeCompare(b, 'zh-Hant'));
    industries.replaceChildren(new Option('全部產業', ''), ...labels.map(text => new Option(text, text)));
    if (labels.includes(prev)) industries.value = prev;
    applyFilters();
  }
  function expand(enabled) {
    by('heat-board').classList.toggle('expanded', enabled);
    by('heat-full').textContent = enabled ? '退出全螢幕' : '全螢幕';
    by('heat-full').setAttribute('aria-pressed', String(enabled));
  }
  by('heat-full').addEventListener('click', () => expand(!by('heat-board').classList.contains('expanded')));
  document.addEventListener('keydown', event => { if (event.key === 'Escape') expand(false); });
  by('heat-period').addEventListener('change', () => refreshMap());
  by('heat-refresh').addEventListener('click', () => refreshMap(true));
  for (const id of ['heat-market','heat-size','heat-industry','heat-weight']) by(id).addEventListener('change', applyFilters);
  new ResizeObserver(layout).observe(map);

  function svgNode(tag, attrs) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    return node;
  }
  function sparkline(history) {
    const prices = history?.prices;
    if (!prices || prices.size < 2) return element('span', '日線暫缺', 'tool-note');
    const dates = [...prices.keys()].sort().slice(-20);
    const values = dates.map(date => prices.get(date));
    const min = Math.min(...values), span = Math.max(...values) - min;
    const svg = svgNode('svg', {viewBox:'0 0 120 36', width:120, height:36, 'aria-hidden':true});
    svg.append(svgNode('polyline', {
      points: values.map((v,i) => [2 + i * 116 / (values.length - 1), span ? 33 - (v - min) / span * 30 : 18].join(',')).join(' '),
      stroke:'currentColor', 'stroke-width':2, fill:'none'
    }));
    const wrap = element('div', '', tone(values.at(-1) - values[0]));
    wrap.append(svg, element('small', '日線至 ' + dates.at(-1), 'tool-note'),
      element('small', history.source, 'tool-note'));
    return wrap;
  }

  const storageKey = 'market-watch-v1';
  function readGroups() {
    try {
      const state = JSON.parse(localStorage.getItem(storageKey));
      if (Number.isInteger(state?.index) && Array.isArray(state.groups) && state.groups[state.index] &&
          state.groups.every(g => typeof g.name === 'string' && g.name.length <= 20 && Array.isArray(g.items) &&
            g.items.length <= 20 && g.items.every(valid) && new Set(g.items).size === g.items.length)) return state;
    } catch { /* Private browsing can disable storage. */ }
    return {index:0, groups:[{name:'我的自選', items:[]}]};
  }
  const state = readGroups();
  const group = () => state.groups[state.index];
  let watchVersion = 0;
  function saveGroups() {
    try { localStorage.setItem(storageKey, JSON.stringify(state)); }
    catch { warn('無法儲存群組，這次變更只保留到關閉頁面。'); }
    if (active === 'watchlist') refreshWatch();
  }
  function addWatch(symbol) {
    if (group().items.includes(symbol)) return warn('這檔股票已在「' + group().name + '」。');
    if (group().items.length >= 20) return warn('每組最多 20 檔，請新增群組。');
    group().items.push(symbol);
    saveGroups();
    showToast(label(symbol) + ' 已加入「' + group().name + '」', 'success');
    return true;
  }
  preparePicker('watch', addWatch);
  by('watch-group').addEventListener('change', event => {
    state.index = Number(event.target.value);
    saveGroups();
  });
  by('watch-new').addEventListener('click', () => {
    const title = window.prompt('輸入群組名稱，最多 20 個字')?.trim();
    if (!title) return;
    if (title.length > 20 || state.groups.some(g => g.name === title)) return warn('名稱太長或已使用。');
    state.index = state.groups.push({name:title, items:[]}) - 1;
    saveGroups();
  });
  by('watch-delete').addEventListener('click', () => {
    if (state.groups.length < 2 || !window.confirm('要刪除「' + group().name + '」和其中的自選股嗎？')) return;
    state.groups.splice(state.index, 1);
    state.index = 0;
    saveGroups();
  });
  function quoteCard(symbol, snapshot) {
    const row = snapshot?.items.find(r => r.ticker === symbol);
    const cell = action('', () => research(symbol), 'quote-cell');
    cell.append(element('strong', label(symbol)),
      element('span', row ? fmt(row.price) + '　' + pct(row.change_pct) : '行情暫缺', tone(row?.change_pct)),
      element('small', row ? row.market + ' · ' + snapshot.as_of : symbol, 'tool-note'));
    return cell;
  }
  function watchEntry(symbol, i, data) {
    const entry = element('div', '', 'watch-entry');
    const trend = element('div', '日線載入中…', 'watch-trend');
    function reorder(offset) {
      const button = action(offset > 0 ? '下移' : '上移', () => {
        const items = group().items;
        [items[i], items[i + offset]] = [items[i + offset], items[i]];
        saveGroups();
      });
      button.disabled = !group().items[i + offset];
      return button;
    }
    const buttons = element('div', '', 'tool-row');
    buttons.append(action('K 線', () => openWorkspaceKline(symbol)), action('比較', () => {
      if (compare.includes(symbol) || addCompare(symbol)) navigateTo('compare');
    }), reorder(-1), reorder(1), action('移除', () => { group().items.splice(i, 1); saveGroups(); }));
    entry.append(quoteCard(symbol, data), trend, buttons);
    by('watch-rows').append(entry);
    return {symbol, trend};
  }
  async function refreshWatch(force = false) {
    const version = ++watchVersion;
    const home = active === 'war';
    const items = group().items.slice(0, home ? 4 : 20);
    const rows = by(home ? 'watch-home-quotes' : 'watch-rows');
    rows.replaceChildren();
    by('watch-home').hidden = !items.length;
    if (home) {
      if (!items.length) return;
      by('watch-home-label').textContent = group().name;
      by('watch-home-notice').textContent = '';
      rows.textContent = '正在載入自選股行情…';
    } else {
      by('watch-group').replaceChildren(...state.groups.map((g,i) => new Option(g.name, String(i), false, i === state.index)));
      by('watch-delete').disabled = state.groups.length === 1;
      if (!items.length) {
        by('watch-status').textContent = '這個群組尚無股票。輸入代號或名稱，或從市場熱力圖加入。';
        rows.append(action('探索市場熱力圖', () => navigateTo('heatmap')));
        market();
        return;
      }
      by('watch-status').textContent = '正在讀取行情…';
    }
    const data = await market('1d', force);
    if (version !== watchVersion) return;
    const notice = quoteSnapshotNotice(data?.quote_snapshot);
    if (home) {
      by('watch-home-notice').textContent = notice;
      return rows.replaceChildren(...items.map(s => quoteCard(s, data)));
    }
    const closingDay = data?.as_of ? '收盤 · ' + data.as_of : '';
    const status = !data ? '交易所行情暫缺' : data.partial ? '部分行情 · ' + closingDay + '　' + notice : notice || closingDay;
    by('watch-status').textContent = items.length + ' / 20 檔　' + status;
    const queue = items.map((s,i) => watchEntry(s, i, data));
    async function worker() {
      while (queue.length && version === watchVersion && !document.hidden && active === 'watchlist') {
        const {symbol, trend} = queue.shift();
        const history = await daily(symbol, force);
        if (version === watchVersion) trend.replaceChildren(sparkline(history));
      }
    }
    await Promise.all([worker(), worker()]);
  }
  by('watch-refresh').addEventListener('click', () => refreshWatch(true));

  const compare = ['2330.TW', '6488.TWO'];
  const color = index => 'var(--series-' + index + ')';
  const plot = by('compare-chart');
  let comparison = null;
  let compareVersion = 0;
  function addCompare(symbol) {
    if (compare.includes(symbol)) return warn('已加入這檔股票。');
    if (compare.length >= 5) return warn('一次最多比較 5 檔，請先移除一檔。');
    compare.push(symbol);
    if (active === 'compare') refreshCompare();
    return true;
  }
  function renderLegend() {
    by('compare-legend').replaceChildren(...compare.map((symbol, i) => {
      const tag = action(label(symbol) + '　×', () => {
        compare.splice(i, 1);
        refreshCompare();
      });
      tag.style.color = color(i);
      tag.setAttribute('aria-label', '移除 ' + label(symbol));
      return tag;
    }));
  }
  function drawComparison() {
    if (!comparison || !plot.clientWidth) return;
    const {dates, series} = comparison;
    const all = series.flatMap(row => row.changes);
    const width = plot.clientWidth, height = width < 500 ? 250 : 325;
    const left = 58, right = width - 8, bottom = height - 30;
    const high = Math.max(1, Math.ceil(Math.max(...all)));
    const low = Math.min(-1, Math.floor(Math.min(...all)));
    const x = i => left + (right - left) * i / (dates.length - 1);
    const y = value => 15 + (bottom - 15) * (high - value) / (high - low);
    const svg = svgNode('svg', {viewBox:[0,0,width,height].join(' '), role:'img', 'aria-label':'共同交易日累積漲跌幅折線圖'});
    function tick(text, x, y, anchor) {
      const t = svgNode('text', {x,y,'text-anchor':anchor,fill:'var(--ink)'});
      t.textContent = text;
      svg.append(t);
    }
    for (let n = 0; n <= 4; n++) {
      const v = low + (high - low) * n / 4;
      svg.append(svgNode('line', {x1:left,x2:right,y1:y(v),y2:y(v),stroke:'var(--rule)'}));
      tick(fmt(v,1) + '%', left - 7, y(v) + 4, 'end');
    }
    svg.append(svgNode('line', {x1:left,x2:right,y1:y(0),y2:y(0),stroke:'var(--ink)','stroke-dasharray':'4 4'}));
    const intervals = Math.min(dates.length - 1, Math.max(2, Math.floor((right - left) / 90)));
    for (let n = 0; n <= intervals; n++) {
      const i = Math.round(n * (dates.length - 1) / intervals);
      tick(dates[i].slice(5), x(i), height - 5, n === 0 ? 'start' : n === intervals ? 'end' : 'middle');
    }
    for (const row of series) {
      const points = row.changes.map((v,i) => x(i) + ',' + y(v)).join(' ');
      svg.append(svgNode('polyline', {points, fill:'none', 'stroke-width':2.25, stroke:color(row.index)}),
        svgNode('circle', {cx:right,cy:y(row.changes.at(-1)),r:3.5,fill:color(row.index)}));
    }
    const cursor = svgNode('line', {y1:15,y2:bottom,stroke:'var(--ink)', visibility:'hidden'});
    const value = element('p', '', 'tool-note');
    function read(index) {
      value.textContent = dates[index] + '　' + series.map(row => code(row.symbol) + ' ' + pct(row.changes[index])).join('　');
      cursor.setAttribute('visibility', 'visible');
      cursor.setAttribute('x1', x(index));
      cursor.setAttribute('x2', x(index));
    }
    svg.append(cursor);
    svg.addEventListener('pointermove', event => {
      const offset = event.clientX - svg.getBoundingClientRect().left;
      read(Math.max(0, Math.min(dates.length - 1, Math.round((offset - left) * (dates.length - 1) / (right - left)))));
    });
    read(dates.length - 1);
    plot.replaceChildren(svg, value);
  }
  // Replacing the SVG changes the plot height. Only a width change requires
  // another layout, and the write belongs in the next animation frame.
  let plotWidth = 0;
  let plotFrame = 0;
  new ResizeObserver(() => {
    if (plotWidth === plot.clientWidth) return;
    plotWidth = plot.clientWidth;
    cancelAnimationFrame(plotFrame);
    if (plotWidth) plotFrame = requestAnimationFrame(drawComparison);
  }).observe(plot);
  function metrics(symbol, {prices, source}, dates, index) {
    const series = dates.map(date => prices.get(date));
    let high = 0, drawdown = 0;
    const changes = series.map(v => {
      high = Math.max(high, v);
      drawdown = Math.min(drawdown, (v / high - 1) * 100);
      return (v / series[0] - 1) * 100;
    });
    const row = element('div', '', 'metric-row');
    const title = action(label(symbol), () => research(symbol), 'metric-name');
    title.style.color = color(index);
    title.append(element('small', source, 'tool-note'));
    row.append(title);
    function cell(text, value, style = '') {
      const cell = element('div');
      cell.append(element('small', text, 'tool-note'), element('strong', value, style));
      row.append(cell);
    }
    cell('期初價', fmt(series[0]));
    cell('期末價', fmt(series.at(-1)));
    cell('區間漲跌', pct(changes.at(-1)), tone(changes.at(-1)));
    cell('最大回撤', pct(drawdown));
    by('compare-table').append(row);
    return {symbol, index, changes};
  }
  async function refreshCompare(force = false) {
    const version = ++compareVersion;
    comparison = null;
    plot.replaceChildren();
    by('compare-table').replaceChildren();
    const status = by('compare-status');
    renderLegend();
    market().then(() => { if (version === compareVersion) renderLegend(); });
    if (compare.length < 2) {
      status.textContent = '至少需要 2 檔股票。';
      return;
    }
    status.textContent = '正在比對交易日期…';
    const limit = Number(by('compare-period').value);
    const days = limit === 120 ? 365 : 180;
    const sets = await Promise.all(compare.map(symbol => daily(symbol, force, days)));
    if (version !== compareVersion) return;
    const missing = compare.filter((symbol,i) => !sets[i]);
    if (missing.length) {
      status.textContent = missing.map(label).join('、') + ' 日線暫缺，請更新或移除後再試。';
      return;
    }
    const dates = [...sets[0].prices.keys()].filter(date => sets.every(set => set.prices.has(date))).sort().slice(-limit);
    if (dates.length < 2) {
      status.textContent = '共同交易日不足，請調整比較清單。';
      return;
    }
    status.textContent = dates[0] + ' 至 ' + dates.at(-1) + '　·　' + dates.length + ' 個共同交易日';
    comparison = {dates, series:compare.map((symbol,i) => metrics(symbol, sets[i], dates, i))};
    drawComparison();
  }
  preparePicker('compare', addCompare);
  by('compare-period').addEventListener('change', () => refreshCompare());
  by('compare-refresh').addEventListener('click', () => refreshCompare(true));

  function activate(page) {
    active = page;
    watchVersion++;
    heatVersion++;
    compareVersion++;
    if (page !== 'heatmap') expand(false);
    for (const button of document.querySelectorAll('.quick-nav button')) {
      if (button.dataset.route === page) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    }
    if (document.hidden) return;
    if (page === 'heatmap') refreshMap();
    if (page === 'watchlist' || page === 'war') refreshWatch();
    if (page === 'compare') refreshCompare();
  }
  for (const node of document.querySelectorAll('[data-route]')) {
    node.addEventListener('click', () => navigateTo(node.dataset.route));
  }
  setInterval(() => {
    if (!document.hidden && navigator.onLine && active === 'watchlist' && group().items.length) refreshWatch(true);
  }, ttl);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && ['heatmap','watchlist','war','compare'].includes(active)) activate(active);
  });
  by('market-retry').addEventListener('click', () => window.location.reload());
  window.addEventListener('offline', () => { by('offline-notice').hidden = false; });
  window.addEventListener('online', () => {
    by('offline-notice').hidden = true;
    activate(active);
  });
  window.addEventListener('beforeinstallprompt', event => {
    event.preventDefault();
    const install = by('market-install');
    install.hidden = false;
    install.addEventListener('click', () => {
      install.hidden = true;
      event.prompt();
    }, {once:true});
  });
  window.addEventListener('load', () => {
    if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
  }, {once:true});
  by('offline-notice').hidden = navigator.onLine;
  activate('war');
  return activate;
})();
