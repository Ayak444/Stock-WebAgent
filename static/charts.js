// ============================
// K-LINE CHART
// ============================
// ECharts paints to canvas, where CSS custom properties cannot be resolved.
const dawnChart = {
  panel: '#18294B', text: '#FFF9F4', muted: '#D1DBF7', edge: '#859BC9', grid: '#374F7A',
  peach: '#FFD5AE', lavender: '#E2D8FF', pink: '#FFBDD1', sky: '#84D9FF'
};

// One in-flight download for both chart surfaces. Data requests never wait
// for this dependency. A failed load can be retried by the next explicit action.
let chartDownload = null;
function loadECharts() {
  if (typeof echarts !== 'undefined' && echarts?.init) return Promise.resolve(echarts);
  if (chartDownload) return chartDownload;
  chartDownload = new Promise(resolve => {
    const script = document.createElement('script');
    const finish = () => {
      clearTimeout(timer);
      script.onload = script.onerror = null;
      script.remove();
      resolve(typeof echarts !== 'undefined' && echarts?.init ? echarts : null);
    };
    const timer = setTimeout(finish, 10000);
    script.src = 'https://cdn.jsdelivr.net/npm/echarts@5.4.3/dist/echarts.min.js';
    script.async = true;
    script.onload = script.onerror = finish;
    document.head.appendChild(script);
  }).catch(() => null).finally(() => { chartDownload = null; });
  return chartDownload;
}

function setKlineDays(days) {
  klineDays = days;
  document.querySelectorAll('.range-btn').forEach(b => b.classList.toggle('active', parseInt(b.dataset.days) === days));
  if (currentKlineTicker) fetchKline();
}

async function fetchKline() {
  let ticker = document.getElementById('kline-ticker').value.trim();
  if (!ticker) { showToast('請輸入股票代號', 'warning'); return; }
  if (!setWorkspaceTicker(ticker)) return;
  ticker = workspaceTicker;
  const request = researchRequest('kline');
  const requestedDays = klineDays;
  const previous = ticker === currentKlineTicker ? currentKlineData : null;
  const frame = previous?.frame || 'day';
  const overlays = new Set(previous?.overlays || ['ma']);
  if (klineChart) { klineChart.dispose(); klineChart = null; }
  currentKlineData = null;
  document.getElementById('kline-ticker').value = ticker;
  currentKlineTicker = ticker;
  const displayName = displayTicker(ticker);
  document.getElementById('kline-chart-title').textContent = ` ${displayName} — 載入中...`;
  document.getElementById('kline-signals').innerHTML = '';
  document.getElementById('kline-fundamentals').style.display = 'none';

  const chartLibrary = loadECharts();
  fetchFundamentalsAndChips(ticker, request);

  const res = await apiCall(`/kline/${ticker}?days=${requestedDays}`);
  if (!researchRequestCurrent(request)) return;
  if (res.ticker && validWorkspaceTicker(res.ticker) !== ticker) {
    document.getElementById('kline-chart-title').textContent = `${displayName} · 回傳股票不符，請重新載入`;
    return;
  }
  if (res.status !== 'success') {
    document.getElementById('kline-chart-title').textContent = ` ${displayName} — 載入失敗`;
    showToast(res.message || '無法載入 K 線資料', 'error');
    return;
  }

  await Promise.all([
    renderKlineSignals(ticker, displayName, request),
    renderKlineChart(res, displayName, request, frame, overlays, chartLibrary)
  ]);
}

async function renderKlineChart(res, displayName, request, frame, overlays, chartLibrary) {
  const charts = await chartLibrary;
  if (!researchRequestCurrent(request)) return;
  if (!charts) {
    document.getElementById('kline-chart-title').textContent = `${displayName} · 圖表元件暫缺，請重試載入圖表`;
    return;
  }

  const days = klineSessions(res);
  const title = document.getElementById('kline-chart-title');
  if (!days.length) {
    title.textContent = displayName + ' · 此區間缺少完整日線，請換個區間重試';
    return;
  }
  const source = new Map([['yahoo', 'Yahoo Finance'], ['twse', '證交所'], ['tpex', '櫃買中心']]).get(res.route?.source);
  const chartDom = document.getElementById('kline-chart');
  if (klineChart) klineChart.dispose();
  klineChart = charts.init(chartDom, 'dark');
  const status = klineSessionStatus(days.at(-1).date, res);
  const bars = klineBars(days, frame);
  currentKlineData = {
    days, frame, overlays, lines: [], drawing: false, anchor: null,
    bars, provisional: Boolean(status), cursor: bars.length - 1
  };
  title.textContent = displayName + ' · K 線圖';
  mountKlineTools(title, chartDom);
  const basis = res.route?.price_basis === 'unadjusted_daily' ? ' · 未還原權息' : '';
  document.getElementById('kline-meta').textContent =
    `${days[0].date} 至 ${days.at(-1).date}${status} · ${source || '來源未提供'}${basis}${res.from_cache ? ' · 快取' : ''}`;
  updateSubChart(true);
  resizeWorkspaceCharts();
}

// Use the Taiwan session date even when viewed from a different time zone.
function klineSessions(res) {
  if (!Array.isArray(res.candles)) return [];
  const days = [];
  for (const [i, c] of res.candles.entries()) {
    const v = res.volumes?.[i];
    if (!c || !Number.isFinite(c.time) || c.time <= 0 || !Number.isFinite(v?.value) ||
        v.value < 0 || (v.time != null && v.time !== c.time) ||
        ![c.open, c.high, c.low, c.close].every(n => Number.isFinite(n) && n > 0) ||
        c.low > Math.min(c.open, c.close) || c.high < Math.max(c.open, c.close)) return [];
    const local = new Date((c.time + 8 * 3600) * 1000);
    if (!Number.isFinite(local.getTime())) return [];
    const date = local.toISOString().slice(0, 10);
    if (days.length && date <= days.at(-1).date) return [];
    days.push({...c, date, start: date, volume: v.value});
  }
  return days;
}

// A bar timestamp identifies the session day, not the time of the last trade.
function klineSessionStatus(day, res, now = Date.now()) {
  const taipei = new Date(now + 8 * 3600000).toISOString();
  if (day !== taipei.slice(0, 10)) return '';
  const clock = taipei.slice(11, 16);
  if (clock >= '09:00' && clock < '13:30') return ' · 盤中，尚未收盤';
  const official = ['twse', 'tpex'].includes(res.route?.source);
  return clock >= '13:30' && official && !res.from_cache ? '' : ' · 今日收盤待確認';
}

function klineBars(days, frame) {
  if (frame === 'day') return days;
  const bars = [];
  for (const day of days) {
    const monday = new Date(day.date + 'T00:00:00Z');
    monday.setUTCDate(monday.getUTCDate() - (monday.getUTCDay() + 6) % 7);
    const key = frame === 'week' ? monday.getTime() : day.date.slice(0, 7);
    const bar = bars.at(-1);
    if (bar?.key !== key) {
      bars.push({...day, key});
      continue;
    }
    bar.high = Math.max(bar.high, day.high);
    bar.low = Math.min(bar.low, day.low);
    bar.close = day.close;
    bar.date = day.date;
    bar.volume += day.volume;
  }
  return bars;
}

// Recalculate from the selected candles. Smoothing matches analyzer.py (adjust=False).
function klineIndicators(bars) {
  const close = bars.map(b => b.close);
  const rolling = (size, fn) => close.map((_, i) => i + 1 < size ? null : fn(i + 1 - size, i + 1));
  const mean = size => rolling(size, (a, b) => close.slice(a,b).reduce((x,y) => x + y, 0) / size);
  const ma20 = mean(20);
  const width = rolling(20, (a,b) =>
    2 * Math.sqrt(close.slice(a,b).reduce((sum,x) => sum + (x - ma20[b - 1]) ** 2, 0) / 19));
  function ema(values, alpha) {
    let last = null;
    return values.map(x => {
      if (x == null) return last;
      last = last === null ? x : last + alpha * (x - last);
      return last;
    });
  }
  const slow = ema(close, 2/27);
  const macd = ema(close, 2/13).map((v,i) => v - slow[i]);
  const signal = ema(macd, 2/10);
  const delta = close.slice(1).map((x,i) => x - close[i]);
  const gain = ema(delta.map(x => Math.max(0, x)), 1/14);
  const loss = ema(delta.map(x => Math.max(0, -x)), 1/14);
  const rsi = close.map((_, i) => {
    if (i < 14) return null;
    const total = gain[i - 1] + loss[i - 1];
    return total ? 100 * gain[i - 1] / total : 50;
  });
  const rsv = rolling(9, (a,b) => {
    const windowBars = bars.slice(a,b);
    const low = Math.min(...windowBars.map(bar => bar.low));
    const high = Math.max(...windowBars.map(bar => bar.high));
    return high > low ? 100 * (close[b - 1] - low) / (high - low) : null;
  });
  const k = ema(rsv, 1/3);
  return {
    ma5: mean(5), ma20, ma60: mean(60),
    upper: width.map((w,i) => w == null ? null : ma20[i] + w),
    lower: width.map((w,i) => w == null ? null : ma20[i] - w),
    macd, signal, hist: macd.map((x,i) => x - signal[i]), k, d: ema(k, 1/3), rsi
  };
}

function mountKlineTools(title, chartDom) {
  // A longer daily history lets monthly charts use a full 20-period window.
  const range = document.querySelector('.kline-toolbar [data-days="365"]');
  if (range?.parentElement && !document.querySelector('.kline-toolbar [data-days="1825"]')) {
    const years = document.createElement('button');
    years.type = 'button';
    years.className = 'range-btn';
    years.dataset.days = '1825';
    years.textContent = '5Y';
    years.addEventListener('click', () => setKlineDays(1825));
    range.parentElement.appendChild(years);
  }

  // The shared workspace clears the whole title on ticker change, including these controls.
  const panel = document.createElement('div');
  panel.className = 'kline-panel';
  panel.innerHTML = `
    <div id="kline-meta"></div>
    <div class="kline-actions">
      <div role="group" aria-label="K 線週期">
        <button type="button" data-k-frame="day">日線</button>
        <button type="button" data-k-frame="week">週線</button>
        <button type="button" data-k-frame="month">月線</button>
      </div>
      <div role="group" aria-label="主圖疊加">
        <button type="button" data-k-overlay="ma">均線</button>
        <button type="button" data-k-overlay="boll">布林</button>
        <button type="button" data-k-overlay="levels">支撐壓力</button>
      </div>
      <div role="group" aria-label="繪圖與縮放">
        <button type="button" id="kline-draw">畫趨勢線</button>
        <button type="button" id="kline-clear">清除線條</button>
        <button type="button" id="kline-reset">重設縮放</button>
      </div>
    </div>
    <div id="kline-hint" role="status"></div>
    <div id="kline-readout"></div>`;
  title.appendChild(panel);
  panel.addEventListener('click', event => {
    const button = event.target;
    const state = currentKlineData;
    if (!state || button.tagName !== 'BUTTON') return;
    const {kFrame, kOverlay} = button.dataset;
    if (kFrame && state.frame !== kFrame) {
      state.frame = kFrame;
      state.bars = klineBars(state.days, kFrame);
      state.cursor = state.bars.length - 1;
      state.lines = [];
      state.anchor = null;
      state.drawing = false;
      updateSubChart(true);
    } else if (kOverlay) {
      if (!state.overlays.delete(kOverlay)) state.overlays.add(kOverlay);
      updateSubChart();
    } else if (button.id === 'kline-reset') {
      klineChart.dispatchAction({type: 'dataZoom', start: 0, end: 100});
    } else if (button.id === 'kline-draw' || button.id === 'kline-clear') {
      state.drawing = button.id === 'kline-draw' && !state.drawing;
      if (button.id === 'kline-clear') state.lines = [];
      state.anchor = null;
      updateSubChart();
    }
  });
  chartDom.tabIndex = 0;
  chartDom.setAttribute('aria-label', 'K 線圖，用左右方向鍵選取，畫線時按 Enter 標記所選 K 棒價格');
  chartDom.onkeydown = event => {
    const state = currentKlineData;
    if (!state) return;
    const i = state.cursor;
    if (event.key === 'Enter' && state.drawing) {
      event.preventDefault();
      addKlinePoint(i, state.bars[i].close);
    } else if (['ArrowLeft','ArrowRight'].includes(event.key)) {
      event.preventDefault();
      const next = Math.max(0, Math.min(state.bars.length - 1, i + (event.key === 'ArrowLeft' ? -1 : 1)));
      showKlineBar(next);
      klineChart.dispatchAction({type: 'showTip', seriesIndex: 0, dataIndex: next});
    }
  };
  klineChart.on?.('updateAxisPointer', event => {
    const x = event.axesInfo?.find(axis => axis.axisDim === 'x');
    if (x && x.value !== currentKlineData?.cursor) showKlineBar(x.value);
  });
  klineChart.getZr?.().on('click', event => {
    const pixel = [event.offsetX, event.offsetY];
    if (!currentKlineData?.drawing || !klineChart.containPixel({gridIndex: 0}, pixel)) return;
    const [i, price] = klineChart.convertFromPixel({gridIndex: 0}, pixel);
    addKlinePoint(Math.round(i), price);
  });
}

function addKlinePoint(i, price) {
  const state = currentKlineData;
  if (!state?.drawing || !state.bars[i] || !Number.isFinite(price)) return;
  const point = {coord: [state.bars[i].date, price]};
  if (!state.anchor) state.anchor = point;
  else {
    if (state.anchor.coord[0] === point.coord[0]) {
      showToast('請選另一根 K 棒作為終點', 'warning');
      return;
    }
    state.lines.push([state.anchor, point]);
    state.anchor = null;
    state.drawing = false;
  }
  updateSubChart();
}

function showKlineBar(i) {
  const state = currentKlineData;
  const bar = state?.bars[i];
  if (!bar) return;
  state.cursor = i;
  const date = bar.start === bar.date ? bar.date : bar.start + ' 至 ' + bar.date;
  const strip = document.getElementById('kline-readout');
  const label = state.provisional && i === state.bars.length - 1 ? '暫報' : '收';
  strip.dataset.direction = bar.close >= bar.open ? 'up' : 'down';
  strip.innerHTML = `<time>${date}</time><span>開 ${fmt(bar.open)}</span><span>高 ${fmt(bar.high)}</span>
    <span>低 ${fmt(bar.low)}</span><strong>${label} ${fmt(bar.close)}</strong><span>量 ${fmt(bar.volume, 0)} 股</span>`;
}
async function renderKlineSignals(ticker, displayName, request) {
  const sigRes = await apiCall('/analyze', 'POST', { targets: [{ id: ticker, name: '', type: '台股', cost: 0, shares: 0 }] });
  if (!researchRequestCurrent(request)) return;
  if (sigRes.status === 'success' && sigRes.data[0]) {
    const s = sigRes.data[0];
    const advBadge = s.score >= 60 ? 'badge-green' : (s.score < 40 ? 'badge-red' : 'badge-orange');
    document.getElementById('kline-signals').innerHTML = `
      <div class="card">
        <div class="card-header"> ${escapeRoutingText(displayName)} 技術分析摘要</div>
        <div class="card-body">
          <div style="display:flex;gap:16px;flex-wrap:wrap;align-items:center;margin-bottom:16px">
            <span style="font-size:20px;font-weight:800;color:#fff">$${fmt(s.price)}</span>
            <span class="badge ${advBadge}" style="font-size:13px;padding:5px 14px">${escapeRoutingText(s.advice)} (${fmt(s.score, 0)}分)</span>
            <span style="font-size:13px;color:var(--slate-400)">估值：${escapeRoutingText(s.valuation)}</span>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:8px">
            ${(s.signals || []).map(sig => `<span class="badge badge-slate">${escapeRoutingText(sig)}</span>`).join('')}
          </div>
          ${s.exit && s.exit !== '-' ? `<div style="margin-top:12px;font-size:13px;color:var(--red-400)">⚠ ${escapeRoutingText(s.exit)}</div>` : ''}
        </div>
      </div>`;
  }
}

function updateSubChart(resetZoom = false) {
  if (!klineChart || !currentKlineData) return;
  const state = currentKlineData;
  const {bars, overlays, lines, anchor, drawing, frame} = state;
  const indicator = document.getElementById('sub-indicator-select').value;
  const dates = bars.map(bar => bar.date);
  const stats = klineIndicators(bars);
  const red = '#FF8589', green = '#55DDA6';
  const {sky, peach, lavender, pink} = dawnChart;
  const note = [`${{day:'日', week:'週', month:'月'}[frame]}線 · ${bars.length} 根`];
  if (frame !== 'day') note.push('按區間內日線彙整，首尾可能不足整期');
  const levels = [];
  if (overlays.has('levels')) {
    const recent = bars.slice(-20);
    const support = Math.min(...recent.map(b => b.low));
    const resistance = Math.max(...recent.map(b => b.high));
    levels.push({yAxis: support, lineStyle: {color: green}}, {yAxis: resistance, lineStyle: {color: red}});
    note.push(`近 ${recent.length} 根低點支撐 ${fmt(support)} ／ 高點壓力 ${fmt(resistance)}`);
  }

  const series = [{
    name: 'K 線', type: 'candlestick', barMaxWidth: 28,
    data: bars.map(b => [b.open, b.close, b.low, b.high]),
    itemStyle: {color: red, color0: green, borderColor: red, borderColor0: green},
    markPoint: {silent: true, symbol: 'circle', symbolSize: 10, itemStyle: {color: pink},
      label: {show: false}, data: anchor ? [anchor] : []},
    markLine: {silent: true, symbol: ['none','none'], label: {show: false},
      lineStyle: {type: 'dashed', color: pink, width: 1.5},
      data: [...levels, ...lines.map(([a,b]) => [{...a, lineStyle: {type: 'solid', width: 2}}, b])]}
  }];
  function line(name, data, color, axis = 0, dashed = false) {
    series.push({name, type: 'line', data, color, xAxisIndex: axis, yAxisIndex: axis,
      lineStyle: {width: 1.5, color, type: dashed ? 'dashed' : 'solid'}, symbol: 'none'});
  }
  function histogram(name, values, positive) {
    series.push({name, type: 'bar', barMaxWidth: 28, xAxisIndex: 1, yAxisIndex: 1,
      data: values.map((value, i) => ({value, itemStyle: {color: positive(i) ? red : green, opacity: 0.75}}))});
  }
  if (overlays.has('ma')) {
    line('MA5', stats.ma5, peach);
    line('MA20', stats.ma20, sky);
    line('MA60', stats.ma60, lavender);
    const unavailable = [5, 20, 60].filter(period => bars.length < period);
    if (unavailable.length) note.push(unavailable.map(n => 'MA' + n).join('、') + ' 期數不足');
  }
  if (overlays.has('boll')) {
    if (!overlays.has('ma')) line('MA20', stats.ma20, sky);
    line('布林上軌', stats.upper, sky, 0, true);
    line('布林下軌', stats.lower, sky, 0, true);
    if (bars.length < 20) note.push('布林通道至少需 20 根');
  }
  if (indicator === 'macd') {
    histogram('柱狀差', stats.hist, i => stats.hist[i] >= 0);
    line('MACD', stats.macd, sky, 1);
    line('Signal', stats.signal, peach, 1);
  } else if (indicator === 'kd') {
    line('K', stats.k, sky, 1);
    line('D', stats.d, peach, 1);
    if (stats.k.at(-1) == null) note.push('KD 需 9 根且有高低價差');
  } else if (indicator === 'rsi') {
    line('RSI 14', stats.rsi, lavender, 1);
    series.at(-1).markLine = {silent: true, symbol: ['none','none'], label: {show: false},
      data: [{yAxis: 30, lineStyle: {color: green}}, {yAxis: 70, lineStyle: {color: red}}]};
    if (bars.length < 15) note.push('RSI 至少需 15 根');
  } else {
    histogram('成交量', bars.map(b => b.volume), i => bars[i].close >= bars[i].open);
  }

  const pressed = (node, active) => node.setAttribute('aria-pressed', String(active));
  document.querySelectorAll('[data-k-frame]').forEach(b => pressed(b, frame === b.dataset.kFrame));
  document.querySelectorAll('[data-k-overlay]').forEach(b => pressed(b, overlays.has(b.dataset.kOverlay)));
  const draw = document.getElementById('kline-draw');
  pressed(draw, drawing);
  draw.textContent = drawing ? '取消畫線' : '畫趨勢線';
  draw.disabled = bars.length < 2;
  document.getElementById('kline-clear').disabled = !drawing && !lines.length;
  if (drawing) note.unshift(anchor ? '請在另一根 K 棒選取終點' : '點選主圖的起點和終點，切換週期會清除線條');
  if (lines.length) note.push(`趨勢線 ${lines.length} 條，切換區間或週期會清除`);
  document.getElementById('kline-hint').textContent = note.join(' · ');
  showKlineBar(state.cursor);

  const zoom = !resetZoom && klineChart.getOption().dataZoom?.[0];
  const initialZoom = Math.max(0, 100 * (1 - 120 / bars.length));
  const windowRange = {xAxisIndex: [0, 1], start: zoom?.start ?? initialZoom, end: zoom?.end ?? 100};
  const bounded = ['kd', 'rsi'].includes(indicator);
  const compact = new Intl.NumberFormat('zh-TW', {notation: 'compact', maximumFractionDigits: 1});
  klineChart.setOption({
    animation: false, backgroundColor: dawnChart.panel,
    axisPointer: {link: [{xAxisIndex: 'all'}]},
    tooltip: {trigger: 'axis', confine: true, showContent: !drawing, renderMode: 'richText',
      axisPointer: {type: 'cross', crossStyle: {color: lavender}, lineStyle: {color: lavender},
        label: {backgroundColor: peach, color: dawnChart.panel}},
      backgroundColor: dawnChart.panel, borderColor: lavender, textStyle: {color: dawnChart.text, fontSize: 12},
      formatter: rows => {
        const active = rows.find(r => r.seriesIndex === 0) || rows[0];
        if (!active) return '';
        const values = rows.filter(r => r.seriesIndex !== 0 && Number.isFinite(r.value))
          .map(r => r.seriesName + '   ' + fmt(r.value, r.seriesName === '成交量' ? 0 : 2));
        return [active.axisValue, ...values].join('\n');
      }},
    legend: {type: 'scroll', top: 2, left: 14, right: 14, itemWidth: 15, itemHeight: 8, selectedMode: false,
      textStyle: {color: dawnChart.text}, pageTextStyle: {color: peach}, pageIconColor: peach,
      data: series.filter(s => s.type === 'line' && s.data.at(-1) != null).map(s => s.name)},
    grid: [{top: 45, left: 57, right: 18, height: '48%'}, {top: '67%', left: 57, right: 18, height: '19%'}],
    xAxis: [0, 1].map(gridIndex => ({
      type: 'category', data: dates, gridIndex, boundaryGap: true, axisLine: {lineStyle: {color: dawnChart.edge}},
      axisLabel: {show: !gridIndex, color: dawnChart.muted, fontSize: 11, hideOverlap: true,
        formatter: date => frame === 'month' ? date.slice(0, 7) : date.slice(5)}
    })),
    yAxis: [0, 1].map(gridIndex => ({
      scale: true, gridIndex, splitNumber: gridIndex ? 2 : 5, splitLine: {lineStyle: {color: dawnChart.grid}},
      axisLabel: {color: dawnChart.muted, fontSize: 11, formatter: n => Math.abs(n) >= 10000 ? compact.format(n) : String(+n.toFixed(2))},
      ...(gridIndex && bounded ? {min: 0, max: 100} : {})
    })),
    dataZoom: [
      {...windowRange, type: 'inside', disabled: drawing, zoomOnMouseWheel: 'ctrl'},
      {...windowRange, type: 'slider', bottom: 14, height: 28, borderColor: dawnChart.edge,
        backgroundColor: dawnChart.panel, fillerColor: 'rgba(226,216,255,.16)',
        handleStyle: {color: peach, borderColor: peach}, textStyle: {color: dawnChart.text}}
    ],
    series
  }, {notMerge: true});
}
