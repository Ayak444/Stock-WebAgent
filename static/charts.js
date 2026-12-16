// ============================
// K-LINE CHART
// ============================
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
    renderKlineChart(res, displayName, request, requestedDays, chartLibrary)
  ]);
}

async function renderKlineChart(res, displayName, request, requestedDays, chartLibrary) {
  const charts = await chartLibrary;
  if (!researchRequestCurrent(request)) return;
  if (!charts) {
    document.getElementById('kline-chart-title').textContent = `${displayName} · 圖表元件暫缺，請重試載入圖表`;
    return;
  }
  document.getElementById('kline-chart-title').textContent = ` ${displayName} K線圖 (${requestedDays} 日)`;

  const chartDom = document.getElementById('kline-chart');
  if (klineChart) klineChart.dispose();
  klineChart = charts.init(chartDom, 'dark');

  currentKlineData = res;

  const dates = res.candles.map(c => { const d = new Date(c.time * 1000); return `${d.getMonth()+1}/${d.getDate()}`; });
  const ohlc = res.candles.map(c => [c.open, c.close, c.low, c.high]);
  const ma5Data = res.ma5.map(m => m.value);
  const ma20Data = res.ma20.map(m => m.value);
  const ma60Data = res.ma60.map(m => m.value);

  const padStart = (arr, total) => { const pad = total - arr.length; return [...Array(pad > 0 ? pad : 0).fill(null), ...arr]; };

  const option = {
    backgroundColor: 'transparent',
    animation: !window.matchMedia('(prefers-reduced-motion: reduce)').matches,
    tooltip: { trigger: 'axis', axisPointer: { type: 'cross', crossStyle: { color: '#475569' } },
      backgroundColor: 'rgba(15,23,42,0.95)', borderColor: '#334155', textStyle: { color: '#e2e8f0', fontSize: 12 } },
    axisPointer: { link: [{ xAxisIndex: 'all' }] },
    grid: [
      { left: '8%', right: '3%', top: '5%', height: '55%' },
      { left: '8%', right: '3%', top: '68%', height: '22%' }
    ],
    xAxis: [
      { type: 'category', data: dates, gridIndex: 0, axisLine: { lineStyle: { color: '#334155' } }, axisLabel: { color: '#64748b', fontSize: 10 }, boundaryGap: true },
      { type: 'category', data: dates, gridIndex: 1, axisLine: { lineStyle: { color: '#334155' } }, axisLabel: { show: false }, boundaryGap: true }
    ],
    yAxis: [
      { scale: true, gridIndex: 0, splitLine: { lineStyle: { color: 'rgba(51,65,85,0.3)' } }, axisLabel: { color: '#64748b', fontSize: 10 }, axisLine: { lineStyle: { color: '#334155' } } },
      { scale: true, gridIndex: 1, splitNumber: 2, splitLine: { lineStyle: { color: 'rgba(51,65,85,0.2)' } }, axisLabel: { color: '#64748b', fontSize: 10 }, axisLine: { lineStyle: { color: '#334155' } } }
    ],
    dataZoom: [
      { type: 'inside', xAxisIndex: [0, 1], start: 0, end: 100 },
      { type: 'slider', xAxisIndex: [0, 1], start: 0, end: 100, bottom: '2%', height: 20,
        borderColor: '#334155', backgroundColor: 'rgba(15,23,42,0.5)', fillerColor: 'rgba(59,130,246,0.15)',
        handleStyle: { color: '#3b82f6' }, textStyle: { color: '#64748b' } }
    ],
    series: [
      { name: 'K線', type: 'candlestick', data: ohlc, xAxisIndex: 0, yAxisIndex: 0,
        itemStyle: { color: '#ef4444', color0: '#22c55e', borderColor: '#ef4444', borderColor0: '#22c55e' } },
      { name: 'MA5', type: 'line', data: padStart(ma5Data, dates.length), xAxisIndex: 0, yAxisIndex: 0,
        smooth: true, lineStyle: { width: 1.5, color: '#facc15' }, symbol: 'none' },
      { name: 'MA20', type: 'line', data: padStart(ma20Data, dates.length), xAxisIndex: 0, yAxisIndex: 0,
        smooth: true, lineStyle: { width: 1.5, color: '#3b82f6' }, symbol: 'none' },
      { name: 'MA60', type: 'line', data: padStart(ma60Data, dates.length), xAxisIndex: 0, yAxisIndex: 0,
        smooth: true, lineStyle: { width: 1.5, color: '#a855f7' }, symbol: 'none' }
    ]
  };
  klineChart.setOption(option);

  updateSubChart();

  resizeWorkspaceCharts();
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

function updateSubChart() {
  if (!klineChart || !currentKlineData) return;

  const type = document.getElementById('sub-indicator-select').value;
  const datesLen = currentKlineData.candles.length;
  const padStart = (arr) => { const pad = datesLen - arr.length; return [...Array(pad > 0 ? pad : 0).fill(null), ...arr.map(v => v.value !== undefined ? v.value : v)]; };

  let newSeries = [];

  if (type === 'volume') {
    const vols = currentKlineData.volumes.map(v => ({ value: v.value, itemStyle: { color: v.color === '#26a69a' ? 'rgba(34,197,94,0.5)' : 'rgba(239,68,68,0.5)' } }));
    newSeries = [{ name: '成交量', type: 'bar', data: vols, xAxisIndex: 1, yAxisIndex: 1 }];
  }
  else if (type === 'macd') {
    const macd = currentKlineData.macd ? padStart(currentKlineData.macd) : [];
    const signal = currentKlineData.macd_signal ? padStart(currentKlineData.macd_signal) : [];
    const hist = currentKlineData.macd_hist ? currentKlineData.macd_hist.map(v => ({ value: v.value, itemStyle: { color: v.color } })) : [];
    const paddedHist = padStart(hist);

    newSeries = [
      { name: 'MACD', type: 'line', data: macd, xAxisIndex: 1, yAxisIndex: 1, smooth: true, lineStyle: { width: 1.5, color: '#3b82f6' }, symbol: 'none' },
      { name: 'Signal', type: 'line', data: signal, xAxisIndex: 1, yAxisIndex: 1, smooth: true, lineStyle: { width: 1.5, color: '#facc15' }, symbol: 'none' },
      { name: 'Histogram', type: 'bar', data: paddedHist, xAxisIndex: 1, yAxisIndex: 1 }
    ];
  }
  else if (type === 'kd') {
    const kData = currentKlineData.kd_k ? padStart(currentKlineData.kd_k) : [];
    const dData = currentKlineData.kd_d ? padStart(currentKlineData.kd_d) : [];
    newSeries = [
      { name: 'K', type: 'line', data: kData, xAxisIndex: 1, yAxisIndex: 1, smooth: true, lineStyle: { width: 1.5, color: '#3b82f6' }, symbol: 'none' },
      { name: 'D', type: 'line', data: dData, xAxisIndex: 1, yAxisIndex: 1, smooth: true, lineStyle: { width: 1.5, color: '#facc15' }, symbol: 'none' }
    ];
  }
  else if (type === 'rsi') {
    const rsiData = currentKlineData.rsi ? padStart(currentKlineData.rsi) : [];
    newSeries = [
      { name: 'RSI', type: 'line', data: rsiData, xAxisIndex: 1, yAxisIndex: 1, smooth: true, lineStyle: { width: 1.5, color: '#a855f7' }, symbol: 'none',
        markLine: {
          symbol: ['none', 'none'],
          label: { show: false },
          data: [{ yAxis: 30, lineStyle: { color: '#ef4444', type: 'dashed' } }, { yAxis: 70, lineStyle: { color: '#22c55e', type: 'dashed' } }]
        }
      }
    ];
  }

  const baseSeries = klineChart.getOption().series.slice(0, 4);
  klineChart.setOption({ series: [...baseSeries, ...newSeries] }, { replaceMerge: ['series'] });
}
