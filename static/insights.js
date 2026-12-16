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
  document.getElementById('industry-as-of').textContent = industries.as_of ? `${industries.as_of} · ${industries.market || ''}` : '資料暫缺';
  if (industryItems.length) {
    industriesBox.innerHTML = `<div style="overflow-x:auto"><table class="data-table">
      <thead><tr><th>#</th><th>產業</th><th style="text-align:right">平均</th><th style="text-align:right">上漲/樣本</th></tr></thead>
      <tbody>${industryItems.map((item, index) => {
        const change = Number(item.average_change) || 0;
        const color = change >= 0 ? 'var(--red-400)' : 'var(--green-400)';
        const leader = (item.leaders || [])[0];
        return `<tr>
          <td>${index + 1}</td>
          <td><strong style="color:#fff">${escapeRoutingText(item.industry)}</strong><br><span style="font-size:11px;color:var(--slate-500)">${leader ? `領漲 ${escapeRoutingText(leader.ticker)} ${escapeRoutingText(leader.name)} ${Number(leader.pct_change) >= 0 ? '+' : ''}${Number(leader.pct_change).toFixed(2)}%` : ''}</span></td>
          <td style="text-align:right;color:${color};font-weight:700">${change >= 0 ? '+' : ''}${change.toFixed(2)}%<br><span style="font-size:10px;color:var(--slate-500);font-weight:400">中位 ${Number(item.median_change).toFixed(2)}%</span></td>
          <td style="text-align:right">${insightNumber(item.advancers)} / ${insightNumber(item.company_count)}</td>
        </tr>`;
      }).join('')}</tbody></table></div>
      <div style="font-size:11px;color:var(--slate-500);margin-top:12px">${escapeRoutingText(industries.ranking_method || '')}；資料來源：${escapeRoutingText(industries.source || '')}</div>`;
  } else {
    industriesBox.innerHTML = `<span style="color:var(--red-400)">${escapeRoutingText(industries.error || '目前沒有可用的產業行情')}</span>`;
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
      return `<div style="display:grid;grid-template-columns:34px 1fr auto;gap:10px;align-items:center;padding:11px 0;border-bottom:1px solid var(--glass-border)">
        <div style="width:30px;height:30px;border-radius:50%;display:flex;align-items:center;justify-content:center;background:rgba(249,115,22,.12);color:var(--orange-400);font-weight:800">${index + 1}</div>
        <div><div style="color:#fff;font-weight:700">${escapeRoutingText(item.ticker)} ${escapeRoutingText(item.name)}</div><div style="font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:300px">${headlineHtml}</div></div>
        <div style="text-align:right"><strong style="color:var(--orange-400)">${insightNumber(item.mention_count)} 則</strong><br><span style="font-size:10px;color:var(--slate-500)">${insightNumber(item.source_count)} 個來源</span></div>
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
  coverageNote.textContent = `採用交易日 ${coverage.as_of || '暫缺'}；來源日期 ${Object.entries(coverage.market_dates || {}).map(([market,date]) => `${market} ${date}`).join('、')}。${(coverage.excluded_markets || []).length ? `未納入：${coverage.excluded_markets.join('、')}（日期不同或來源暫缺）。` : ''} 可用新聞來源：${(trending.sources || []).join('、') || '暫缺'}；${(trending.unavailable_sources || []).length ? '部分來源暫缺，熱度只涵蓋可用來源。' : '僅涵蓋上述 RSS 來源。'}`;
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

function homeIndicatorHtml(name, value, primary = false) {
  const val = value || {};
  const price = homeFinite(val.price), change = homeFinite(val.change), percent = homeFinite(val.pct_change);
  const available = val.available !== false && price !== null && price > 0;
  const color = available && change !== null ? (change > 0 ? 'var(--red-400)' : change < 0 ? 'var(--green-400)' : 'var(--slate-400)') : 'var(--slate-400)';
  const changeText = available && change !== null ? `${change > 0 ? '+' : ''}${fmt(change)}` : '—';
  const percentText = available && percent !== null ? `${percent > 0 ? '+' : ''}${fmt(percent)}%` : '—';
  const dateParts = homeDateLabel(val.as_of).split(/\s+/).map(part => `<span class="home-date-part">${escapeRoutingText(part)}</span>`).join(' ');
  return `<article class="stat-card home-indicator${primary ? ' primary' : ''}"><h4 class="home-indicator-name">${escapeRoutingText(name)}</h4><div class="home-indicator-value">${available ? fmt(price) : '—'}</div><div class="home-indicator-change" style="color:${color}">${changeText} <span>（${percentText}）</span></div><p class="home-indicator-meta">資料日：${dateParts}<br>${escapeRoutingText(val.source || '來源未提供')}${!available ? '；行情暫缺' : change === null || percent === null ? '；缺少可比較的前值' : ''}</p></article>`;
}

async function fetchRankings() {
  const container = document.getElementById('rankings-content');
  if (!container || homeMacroLoading) return;
  homeMacroLoading = true;
  container.innerHTML = '<p class="home-empty">正在讀取市場指標…</p>';
  try {
    const result = await apiCall('/macro');
    if (result.status !== 'success' || !result.data || !Object.keys(result.data).length) { container.textContent = result.message || '市場指標暫時沒有可用資料。'; return; }
    const data = result.data;
    const primary = ['台灣加權', '費城半導體', 'S&P 500', 'VIX 恐慌'];
    const main = primary.map((name, index) => homeIndicatorHtml(name, data[name], index === 0)).join('');
    const remaining = Object.entries(data).filter(([name]) => !primary.includes(name));
    container.innerHTML = `<div class="home-market-grid">${main}</div>${remaining.length ? `<details class="home-more"><summary>其他市場指標（${remaining.length} 項）</summary><div class="grid grid-4">${remaining.map(([name, value]) => homeIndicatorHtml(name, value)).join('')}</div></details>` : ''}<p class="read-meta">依各來源最近可用的日線資料顯示；不同市場日期可能不同，並非即時報價。</p>`;
  } catch (_) { container.textContent = '市場指標暫時無法取得，請稍後更新指標。'; }
  finally { homeMacroLoading = false; }
}
