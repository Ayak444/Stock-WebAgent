function insightNumber(value) {
  return new Intl.NumberFormat('zh-TW').format(Number(value) || 0);
}

function safeNewsUrl(value) {
  try {
    const url = new URL(value);
    return ['http:', 'https:'].includes(url.protocol) ? url.href : '';
  } catch (_) {
    return '';
  }
}

async function fetchMarketInsights(force = false) {
  if (marketInsightsLoaded && !force) return;
  const button = document.getElementById('btn-insights');
  const industriesBox = document.getElementById('industry-ranking');
  const trendingBox = document.getElementById('trending-stocks');
  if (!industriesBox || !trendingBox) return;
  button.disabled = true;
  industriesBox.innerHTML = '<div class="loading"><div class="spinner"></div><div class="loading-text">正在彙整上市產業行情...</div></div>';
  trendingBox.innerHTML = '<div class="loading"><div class="spinner"></div><div class="loading-text">正在統計近期新聞提及...</div></div>';

  const res = await apiCall('/api/market-insights');
  const data = res.data || {};
  const industries = data.industries || {};
  const industryItems = industries.items || [];
  document.getElementById('industry-as-of').textContent = industries.as_of ? `${industries.as_of} 收盤 · ${industries.market || ''}` : '資料暫缺';
  if (industryItems.length) {
    industriesBox.innerHTML = `<div style="overflow-x:auto"><table class="data-table">
      <thead><tr><th>#</th><th>產業</th><th style="text-align:right">平均漲跌幅</th></tr></thead>
      <tbody>${industryItems.map((item, index) => {
        const change = homeFinite(item.average_change);
        const color = change > 0 ? 'var(--red-400)' : change < 0 ? 'var(--green-400)' : 'var(--ink)';
        const leader = (item.leaders || [])[0];
        return `<tr>
          <td>${index + 1}</td>
          <td><strong style="color:#fff">${escapeRoutingText(item.industry)}</strong>${industryMeter(change, industryItems)}<span style="display:block;font-size:12px;color:var(--ink)">${leader ? `領漲 ${escapeRoutingText(leader.ticker)} ${escapeRoutingText(leader.name)} ${Number(leader.pct_change) >= 0 ? '+' : ''}${Number(leader.pct_change).toFixed(2)}%` : ''}</span></td>
          <td style="text-align:right;color:${color};font-weight:700">${change === null ? '—' : (change > 0 ? '+' : '') + change.toFixed(2) + '%'}<br><span style="font-size:12px;color:var(--ink);font-weight:400">中位 ${homeFinite(item.median_change) === null ? '—' : Number(item.median_change).toFixed(2) + '%'}</span><small>上漲 ${escapeRoutingText(item.advancers ?? "—")} / ${escapeRoutingText(item.company_count ?? "—")} 家</small></td>
        </tr>`;
      }).join('')}</tbody></table></div>
      <div style="font-size:11px;color:var(--slate-500);margin-top:12px">${escapeRoutingText(industries.ranking_method || '')}；資料來源：${escapeRoutingText(industries.source || '')}</div>`;
  } else {
    industriesBox.innerHTML = `<span style="color:var(--red-400)">${escapeRoutingText(industries.error || '目前沒有可用的產業行情')}</span>`;
  }

  const snapshotNotice = quoteSnapshotNotice(data.quote_snapshot);
  if (snapshotNotice) {
    const note = document.createElement('p');
    note.className = 'tool-note';
    note.style.color = 'var(--gold)';
    note.textContent = snapshotNotice;
    industriesBox.prepend(note);
  }
  const trending = data.trending || {};
  const trendingItems = trending.items || [];
  if (trendingItems.length) {
    trendingBox.innerHTML = trendingItems.map((item, index) => {
      const link = safeNewsUrl(item.latest_link);
      const headline = escapeRoutingText(item.latest_headline || '近期新聞提及');
      const headlineHtml = link
        ? `<a data-safe-url="${escapeRoutingText(link)}" style="color:var(--slate-400);text-decoration:none">${headline}</a>`
        : `<span style="color:var(--slate-400)">${headline}</span>`;
      return `<div style="display:grid;grid-template-columns:30px minmax(0,1fr) auto;gap:10px;align-items:center;padding:11px 0;border-bottom:1px solid var(--glass-border)">
        <div style="width:30px;height:30px;border-radius:50%;display:flex;align-items:center;justify-content:center;background:var(--raised);color:var(--accent);font-weight:600">${index + 1}</div>
        <div><div style="color:#fff;font-weight:700">${escapeRoutingText(item.ticker)} ${escapeRoutingText(item.name)}</div><div style="font-size:13px;overflow-wrap:anywhere;line-height:1.6">${headlineHtml}</div></div>
        <div style="text-align:right"><strong style="color:var(--gold)">${insightNumber(item.mention_count)} 則</strong><br><span style="font-size:10px;color:var(--slate-500)">${insightNumber(item.source_count)} 個來源</span></div>
      </div>`;
    }).join('') + `<div style="font-size:11px;color:var(--slate-500);margin-top:12px">分析 ${insightNumber(trending.article_count)} 則新聞 · ${escapeRoutingText(trending.ranking_method || '')}</div>`;
    bindSafeExternalLinks(trendingBox);
  } else {
    trendingBox.innerHTML = `<span style="color:var(--red-400)">${escapeRoutingText(trending.error || '近期新聞未偵測到明確個股提及')}</span>`;
  }

  const methodology = document.getElementById('insights-methodology');
  methodology.innerHTML = `<strong style="color:var(--blue-400)">計算說明：</strong> 產業排行範圍為 ${escapeRoutingText(industries.market || '資料暫缺')}，以成分股單日漲跌幅等權平均；熱門股取自 ${insightNumber(trending.article_count)} 則近期財經 RSS，代表新聞討論熱度，不代表成交量、搜尋量或買進建議。`;
  const coverage = industries.coverage || {};
  const coverageNote = document.createElement('div');
  coverageNote.textContent = `${res.cache?.degradation ? overviewCacheNotice(res.cache) : ''}採用交易日 ${coverage.as_of || '暫缺'}；來源日期 ${Object.entries(coverage.market_dates || {}).map(([market,date]) => `${market} ${date}`).join('、')}。${(coverage.excluded_markets || []).length ? `未納入：${coverage.excluded_markets.join('、')}（日期不同或來源暫缺）。` : ''} 可用新聞來源：${(trending.sources || []).join('、') || '暫缺'}；${(trending.unavailable_sources || []).length ? '部分來源暫缺，熱度只涵蓋可用來源。' : '僅涵蓋上述 RSS 來源。'}`;
  methodology.appendChild(coverageNote);
  marketInsightsLoaded = res.status === 'success' || res.status === 'partial';
  button.disabled = false;
  if (!marketInsightsLoaded) showToast(res.message || '市場洞察讀取失敗', 'error');
}

function snapshotMeta(section) {
  return `<div style="font-size:10px;color:var(--slate-500);margin-top:12px;line-height:1.5">日期：${escapeRoutingText(section.as_of || '未提供')}<br>來源：${escapeRoutingText(section.source || '未提供')}<br>方法：${escapeRoutingText(section.methodology || '未提供')}</div>`;
}

function snapshotUnavailable(title, section) {
  if (section.code === 'industry_not_applicable') {
    return `<div class="card" style="margin:0"><div class="card-header">${escapeRoutingText(title)}<span class="badge badge-slate">不適用</span></div><div class="card-body" style="color:var(--slate-400)">ETF 等商品不屬於單一普通股產業分類，因此不進行此項比較。${snapshotMeta(section)}</div></div>`;
  }
  return `<div class="card" style="margin:0"><div class="card-header">${escapeRoutingText(title)}<span class="badge badge-red">暫缺</span></div><div class="card-body"><div style="color:var(--red-400)">此區資料目前不可用</div><div style="font-size:11px;color:var(--slate-500);margin-top:6px">代碼：${escapeRoutingText(section.code || 'section_unavailable')}</div>${snapshotMeta(section)}</div></div>`;
}

async function fetchStockSnapshot() {
  const input = document.getElementById('stock-snapshot-ticker');
  const button = document.getElementById('btn-stock-snapshot');
  const box = document.getElementById('stock-snapshot-result');
  const statusBadge = document.getElementById('stock-snapshot-status');
  const ticker = validWorkspaceTicker(input.value);
  if (!ticker) {
    showToast('請輸入有效的台股代號，例如 2330、2330.TW 或 6488.TWO', 'warning');
    return;
  }
  if (!setWorkspaceTicker(ticker)) return;
  const request = researchRequest('snapshot');
  input.value = ticker;
  button.disabled = true;
  statusBadge.className = 'badge badge-blue';
  statusBadge.textContent = '資料彙整中';
  box.innerHTML = '<div class="loading"><div class="spinner"></div><div class="loading-text">正在彙整價格、產業、集保與新聞訊號...</div></div>';
  const res = await apiCall(`/api/market-insights/stock-snapshot/${encodeURIComponent(ticker)}`);
  if (!researchRequestCurrent(request)) return;
  if (!['success', 'partial'].includes(res.status) || !res.data) {
    box.innerHTML = '<span style="color:var(--red-400)">個股決策摘要目前無法取得，請稍後再試。</span>';
    statusBadge.className = 'badge badge-red';
    statusBadge.textContent = '資料暫缺';
    button.disabled = false;
    return;
  }

  const identity = res.data.identity || {};
  if ((identity.ticker || res.ticker) && validWorkspaceTicker(identity.ticker || res.ticker) !== ticker) { box.textContent = '回傳股票與查詢不符，請重新產生摘要。'; statusBadge.textContent = '資料暫缺'; button.disabled = false; return; }
  const price = res.data.price || {};
  const industry = res.data.industry_context || {};
  const ownership = res.data.ownership || {};
  const news = res.data.news_attention || {};
  const normalizedTicker = identity.ticker || res.ticker || ticker;
  const displayName = identity.name || stockNames[normalizedTicker] || '';
  const unavailableItems = [...(res.unavailable || []), ...(res.warnings || [])];
  const partialText = unavailableItems.length
    ? `<div style="margin-top:8px;color:var(--orange-400);font-size:11px">限制代碼：${unavailableItems.map(item => escapeRoutingText(item.code || '')).join('、')}</div>`
    : '';

  let priceHtml;
  if (!price.available) {
    priceHtml = snapshotUnavailable(' 價格動能', price);
  } else {
    const change = Number(price.change);
    const changePercent = Number(price.change_percent);
    const priceColor = change >= 0 ? 'var(--red-400)' : 'var(--green-400)';
    priceHtml = `<div class="card" style="margin:0"><div class="card-header"> 價格動能<span class="badge badge-blue">單日</span></div><div class="card-body"><div style="font-size:28px;font-weight:800;color:#fff">${Number(price.close).toFixed(2)}</div><div style="color:${priceColor};font-weight:700;margin-top:5px">${change >= 0 ? '+' : ''}${change.toFixed(2)}（${changePercent >= 0 ? '+' : ''}${changePercent.toFixed(2)}%）</div><div style="font-size:11px;color:var(--slate-500);margin-top:5px">前收 ${Number(price.previous_close).toFixed(2)}</div>${snapshotMeta(price)}</div></div>`;
  }

  let industryHtml;
  if (!industry.available) {
    industryHtml = snapshotUnavailable(' 產業相對表現', industry);
  } else {
    const delta = Number(industry.stock_minus_industry);
    industryHtml = `<div class="card" style="margin:0"><div class="card-header"> 產業相對表現<span class="badge badge-blue">第 ${insightNumber(industry.rank)} / ${insightNumber(industry.total_industries)}</span></div><div class="card-body"><div style="font-size:18px;font-weight:800;color:#fff">${escapeRoutingText(industry.industry)}</div><div style="font-size:24px;font-weight:800;color:${delta >= 0 ? 'var(--red-400)' : 'var(--green-400)'};margin-top:8px">${delta >= 0 ? '+' : ''}${delta.toFixed(2)}%</div><div style="font-size:11px;color:var(--slate-400)">個股減產業平均；平均 ${Number(industry.mean_change).toFixed(2)}%、中位 ${Number(industry.median_change).toFixed(2)}%</div><div style="font-size:11px;color:var(--slate-500);margin-top:5px">上漲 ${insightNumber(industry.advancers)} / 樣本 ${insightNumber(industry.company_count)} · ${escapeRoutingText(industry.market_coverage || '')}</div>${snapshotMeta(industry)}</div></div>`;
  }

  let ownershipHtml;
  if (!ownership.available) {
    ownershipHtml = snapshotUnavailable(' 集保持股結構', ownership);
  } else {
    const breakdown = (ownership.breakdown || []).map(group => {
      const ratio = Math.max(0, Math.min(100, Number(group.ratio) || 0));
      return `<div style="display:grid;grid-template-columns:90px 1fr 58px;gap:8px;align-items:center;margin-top:7px"><span>${escapeRoutingText(group.label)}</span><div style="height:7px;background:var(--slate-800);border-radius:4px;overflow:hidden"><div style="height:100%;width:${ratio}%;background:var(--blue-400)"></div></div><span style="text-align:right">${ratio.toFixed(2)}%</span></div>`;
    }).join('');
    ownershipHtml = `<div class="card" style="margin:0"><div class="card-header"> 集保持股結構<span class="badge badge-blue">400 張以上</span></div><div class="card-body"><div style="font-size:26px;font-weight:800;color:var(--red-400)">${Number(ownership.large_holder_ratio).toFixed(2)}%</div><div style="font-size:11px;color:var(--slate-400)">${insightNumber(ownership.large_holder_accounts)} 戶 · 10 張以下 ${Number(ownership.small_holder_ratio).toFixed(2)}%</div><div style="font-size:11px;color:var(--slate-300);margin-top:10px">${breakdown}</div>${snapshotMeta(ownership)}</div></div>`;
  }

  let newsHtml;
  if (!news.available) {
    newsHtml = snapshotUnavailable(' 新聞關注度', news);
  } else {
    const articleHtml = (news.articles || []).map(article => {
      const link = safeNewsUrl(article.link);
      const title = escapeRoutingText(article.title || '未命名新聞');
      const titleHtml = link
        ? `<a data-safe-url="${escapeRoutingText(link)}" style="color:var(--blue-400);text-decoration:none">${title}</a>`
        : `<span>${title}</span>`;
      return `<div style="padding:7px 0;border-bottom:1px solid var(--glass-border)">${titleHtml}<div style="font-size:10px;color:var(--slate-500)">${escapeRoutingText(article.source || '')} ${escapeRoutingText(article.published || '')}</div></div>`;
    }).join('');
    const emptyNews = '<div style="color:var(--slate-400);margin-top:10px">最近 72 小時沒有偵測到明確個股提及。</div>';
    newsHtml = `<div class="card" style="margin:0"><div class="card-header"> 新聞關注度<span class="badge badge-orange">72 小時</span></div><div class="card-body"><div style="font-size:26px;font-weight:800;color:var(--orange-400)">${insightNumber(news.mention_count)} 則</div><div style="font-size:11px;color:var(--slate-400)">${insightNumber(news.source_count)} 個來源${news.cross_source ? ' · 跨來源提及' : ''}</div>${articleHtml || emptyNews}${snapshotMeta(news)}</div></div>`;
  }

  box.innerHTML = `<div style="margin-bottom:14px"><strong style="font-size:19px;color:#fff">${escapeRoutingText(identity.symbol || normalizedTicker)} ${escapeRoutingText(displayName)}</strong><span style="margin-left:8px;color:var(--slate-500)">${escapeRoutingText(identity.market || '')}</span>${partialText}</div><div class="grid grid-2"><section data-snapshot-section="price">${priceHtml}</section><section data-snapshot-section="industry">${industryHtml}</section><section data-snapshot-section="ownership">${ownershipHtml}</section><section data-snapshot-section="news">${newsHtml}</section></div>`;
  bindSafeExternalLinks(box);
  applySnapshotView();
  statusBadge.className = res.status === 'success' ? 'badge badge-green' : 'badge badge-orange';
  statusBadge.textContent = res.status === 'success' ? '資料完整' : '部分資料可用';
  button.disabled = false;
}

const marketWindows = [5, 22, 60];
let marketDays = 22;
let selectedMarket = '台灣加權';

// Daily bars identify an exchange date. A US close can be the next day in Taipei.
function marketDateLabel(name, value) {
  const stamp = homeTimestamp(value);
  if (stamp === null) return '日期未提供';
  if (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  const timeZone = name === '台灣加權' ? 'Asia/Taipei' : name === '日經 225' ? 'Asia/Tokyo'
    : name === '韓國綜合' ? 'Asia/Seoul' : 'America/New_York';
  return new Intl.DateTimeFormat('zh-TW', {
    timeZone, year: 'numeric', month: '2-digit', day: '2-digit'
  }).format(stamp);
}

function marketPlot(points, full, name) {
  if (points.length < 2) return '<span class="macro-empty">走勢資料不足</span>';
  const values = points.map(pair => pair[1]);
  const low = Math.min(...values), high = Math.max(...values);
  const line = values.map((price, i) => {
    const y = high === low ? 100 : 188 - 176 * (price - low) / (high - low);
    return `${(600 * i / (values.length - 1)).toFixed(2)},${y.toFixed(2)}`;
  }).join(' ');
  const grid = full ? `<path d="M0 12H600 M0 56H600 M0 100H600 M0 144H600 M0 188H600" stroke="var(--rule)" vector-effect="non-scaling-stroke"/>
    <polygon points="0,200 ${line} 600,200" fill="currentColor" opacity=".08"/>` : '';
  const svg = `<svg aria-hidden="true" viewBox="0 0 600 200" preserveAspectRatio="none">${grid}
    <polyline points="${line}" stroke="currentColor" stroke-width="${full ? 2.4 : 1.5}" fill="none" stroke-linejoin="round" vector-effect="non-scaling-stroke"/></svg>`;
  if (!full) return svg;
  return `${svg}<span class="macro-axis"><span>${marketDateLabel(name, points[0][0])}</span>
    <span>低 ${fmt(low)}　高 ${fmt(high)}</span><span>${points.length} 筆</span></span>`;
}

function homeIndicatorHtml(name, value, index = 0, full = false) {
  const val = value || {};
  const price = homeFinite(val.price), change = homeFinite(val.change), percent = homeFinite(val.pct_change);
  const available = val.available !== false && price !== null && price > 0;
  const signed = number => available && number !== null ? (number > 0 ? '+' : '') + fmt(number) : '—';
  const trend = available && change > 0 ? 'gain' : available && change < 0 ? 'loss' : '';
  const points = available && Array.isArray(val.history) ? val.history.slice(-marketDays).filter(pair =>
    Array.isArray(pair) && homeTimestamp(pair[0]) && Number.isFinite(pair[1]) && pair[1] > 0) : [];
  const previous = homeFinite(val.previous_close);
  const prior = available && previous > 0 ? '前收 ' + fmt(previous) : '前收暫缺';
  const day = marketDateLabel(name, val.as_of);
  const session = !available ? '行情暫缺' : val.session === 'intraday' ? '盤中' : val.session === 'close' ? '收盤' : '日線';
  const state = [val.stale && '舊資料', session, val.fallback && '備援'].filter(Boolean).join(' · ');
  const time = available && ['intraday', 'close'].includes(val.session) && day !== '日期未提供' && day !== val.as_of
    ? homeDateLabel(val.as_of) : '';
  const shortDay = day.replace(/^\d{4}[/-]/, '');
  const clock = val.session === 'intraday' && time ? ' ' + time.split(' ')[1] : '';
  const provenance = escapeRoutingText([
    state, day === '日期未提供' ? day : '交易日 ' + day, time.replace(day + ' ', ''), val.source || '來源未提供',
    available && (change === null || percent === null) && '漲跌暫缺'
  ].filter(Boolean).join(' · '));
  const figures = `<strong>${available ? fmt(price) : '—'}</strong><span class="quote-change ${trend}">${signed(change)} <span>${signed(percent)}${available && percent !== null ? '%' : ''}</span></span>`;
  if (!full) return `<button class="quote-tile" data-market="${index}" aria-pressed="${name === selectedMarket}" title="${prior} · ${provenance}">
    <span>${escapeRoutingText(name)}</span>${figures}<span class="spark ${trend}">${marketPlot(points, false, name)}</span>
    <span class="quote-stamp">${state}${available ? ' · ' + shortDay + clock : ''}</span></button>`;
  const ranges = marketWindows.map((days, i) => `<button data-window="${days}" aria-pressed="${days === marketDays}">${['近週','近月','近季'][i]}</button>`).join('');
  return `<section class="macro-focus"><div class="macro-tools"><h4>${escapeRoutingText(name)}</h4><div>${ranges}</div></div>
    ${figures}<span class="quote-stamp">${prior}</span><div class="macro-plot">${marketPlot(points, true, name)}</div>
    <p>${provenance}</p></section>`;
}

function renderMarketBoard(container, data) {
  const names = ['台灣加權', '費城半導體', 'S&P 500', 'VIX 恐慌', '台積電 ADR', '輝達', '日經 225', '韓國綜合'];
  const quotes = names.map(name => data[name] || (name === '輝達' && data['輝達 NVDA']));
  function render() {
    const selected = names.indexOf(selectedMarket);
    container.innerHTML = `<div class="market-board">
      ${homeIndicatorHtml(selectedMarket, quotes[selected], selected, true)}
      <div class="quote-grid">${names.map((name, i) => homeIndicatorHtml(name, quotes[i], i)).join('')}</div></div>
      <p class="read-meta">日期依各市場交易日，報價時間換算為台北時間。選取指標查看前收與資料來源。近週、近月、近季最多顯示 5、22、60 筆日線，漲跌為單日變動。各市場日期可能不同，並非即時報價。</p>`;
  }
  render();
  container.onclick = event => {
    const button = event.target.closest('button[data-market],button[data-window]');
    if (!button) return;
    const isMarket = button.hasAttribute('data-market');
    if (isMarket) selectedMarket = names[Number(button.dataset.market)];
    else marketDays = Number(button.dataset.window);
    render();
    const selector = isMarket ? '[data-market]' : '[data-window]';
    container.querySelector(selector + '[aria-pressed=true]').focus({preventScroll: true});
    const chart = container.querySelector('.macro-focus');
    if (isMarket && chart.getBoundingClientRect().top < 0) chart.scrollIntoView({block:'center'});
  };
}

let marketBoardVersion = 0;
let savedMarketBoard = null;

function savePublicMarketBoard() {
  if (typeof navigator !== 'undefined' && navigator.serviceWorker) {
    navigator.serviceWorker.ready.then(reg => reg.active?.postMessage('refresh-public-board')).catch(() => {});
  }
}

function replaceMarketBoard(container, previous, result) {
  if (result.status !== 'success' || !result.data) return false;
  const data = result.data;
  for (const [name, prior] of Object.entries(previous)) {
    const row = data[name];
    const stamp = homeTimestamp(row?.as_of);
    if (!row?.available || row.stale || !(row.price > 0) || !(row.previous_close > 0) ||
        homeFinite(row.change) === null || homeFinite(row.pct_change) === null ||
        !Array.isArray(row.history) || row.history.length < 2 ||
        stamp === null || stamp < homeTimestamp(prior?.as_of)) return false;
  }
  const controls = 'button[data-market], button[data-window]';
  const index = Array.from(container.querySelectorAll(controls)).indexOf(document.activeElement);
  renderMarketBoard(container, data);
  if (index >= 0) container.querySelectorAll(controls)[index]?.focus({preventScroll: true});
  savePublicMarketBoard();
  return true;
}

// One quiet follow-up after the server's bounded refresh. Manual updates,
// navigation and failed refreshes must leave the user's current view intact.
function scheduleMarketRefresh(container, previous, version) {
  const active = () => version === marketBoardVersion && !document.hidden && container.closest('.page.active');
  setTimeout(async () => {
    if (!active()) return;
    try {
      const result = await apiCall('/macro');
      if (active()) replaceMarketBoard(container, previous, result);
    } catch (_) {
      // The current board is still usable if the background request fails.
    }
  }, 5000);
}

function initialMarketData() {
  const text = document.getElementById('initial-macro')?.textContent;
  if (!text) return null;
  try {
    const data = JSON.parse(text);
    return data && Object.keys(data).length === 8 ? data : null;
  } catch (_) { return null; }
}

async function revalidateSavedBoard(container, version) {
  const note = document.getElementById('macro-copy-note');
  const label = '裝置快照 · ' + homeDateLabel(savedMarketBoard.time);
  note.hidden = false;
  note.textContent = label + ' · 正在核對最新行情…';
  try {
    const result = await apiCall('/macro');
    if (version !== marketBoardVersion) return;
    if (replaceMarketBoard(container, savedMarketBoard.data, result)) {
      savedMarketBoard = null;
      note.hidden = true;
      if (Object.values(result.data).some(row => row.refreshing)) scheduleMarketRefresh(container, result.data, version);
    }
  } catch (_) {
    // Keep the last known information and indicate that it was not verified.
  } finally {
    if (version === marketBoardVersion && savedMarketBoard) {
      note.textContent = label + ' · 暫時無法確認最新行情，請稍後更新指標。';
    }
  }
}

async function fetchRankings() {
  const container = document.getElementById('rankings-content');
  if (!container || homeMacroLoading) return;
  const version = ++marketBoardVersion;
  homeMacroLoading = true;
  try {
    if (savedMarketBoard) return await revalidateSavedBoard(container, version);
    container.innerHTML = '<p class="home-empty">正在讀取市場指標…</p>';
    const initial = version === 1 && initialMarketData();
    const result = initial ? {status: 'success', data: initial} : await apiCall('/macro');
    if (!['success', 'partial'].includes(result.status) || !result.data || !Object.keys(result.data).length) { container.textContent = result.message || '市場指標暫時沒有可用資料。'; return; }
    renderMarketBoard(container, result.data);
    const copiedAt = initial && document.getElementById('initial-macro')?.dataset?.copiedAt;
    if (copiedAt) {
      savedMarketBoard = {time: Number(copiedAt), data: initial};
      window.addEventListener('online', () => { if (savedMarketBoard) fetchRankings(); });
      return await revalidateSavedBoard(container, version);
    }
    if (result.status === 'success') savePublicMarketBoard();
    if (Object.values(result.data).some(row => row?.refreshing)) scheduleMarketRefresh(container, result.data, version);
  } catch (_) { container.textContent = '市場指標暫時無法取得，請稍後更新指標。'; }
  finally { homeMacroLoading = false; }
}
