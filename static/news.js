// ============================
// NEWS ANALYSIS
// ============================
async function fetchNewsAnalysis() {
  const btn = document.getElementById('btn-news');
  const list = document.getElementById('news-list');
  const statsBox = document.getElementById('news-stats');
  btn.disabled = true;
  statsBox.innerHTML = '';
  list.innerHTML = '<div class="loading"><div class="spinner"></div><p class="loading-text">爬蟲擷取並交由 MaiAgent 批次判讀中...</p></div>';

  const res = await apiCall('/news/analyze_batch', 'POST', { sources: ['yahoo_finance', 'investing'], limit: 3 });

  if (res.status === 'success' && res.data) {
    const displayedNews = res.data.slice(0, 5);
    const localStats = { '利多': 0, '利空': 0, '中立': 0 };
    displayedNews.forEach(n => {
      const s = n.sentiment || '中立';
      if (localStats[s] !== undefined) localStats[s]++; else localStats['中立']++;
    });

    statsBox.innerHTML = `
      <div class="stat-card up" style="display:flex;align-items:center;gap:16px;padding:18px"><span style="font-size:28px">🟢</span><div><p style="font-size:12px;color:var(--slate-500);font-weight:600">AI 判定利多</p><p style="font-size:24px;font-weight:800;color:var(--green-400);margin-top:2px">${localStats['利多']} 則</p></div></div>
      <div class="stat-card" style="display:flex;align-items:center;gap:16px;padding:18px"><span style="font-size:28px">⚪</span><div><p style="font-size:12px;color:var(--slate-500);font-weight:600">AI 判定中立</p><p style="font-size:24px;font-weight:800;color:var(--slate-300);margin-top:2px">${localStats['中立']} 則</p></div></div>
      <div class="stat-card down" style="display:flex;align-items:center;gap:16px;padding:18px"><span style="font-size:28px">🔴</span><div><p style="font-size:12px;color:var(--slate-500);font-weight:600">AI 判定利空</p><p style="font-size:24px;font-weight:800;color:var(--red-400);margin-top:2px">${localStats['利空']} 則</p></div></div>`;

    list.innerHTML = displayedNews.map(n => {
      const sBadge = n.sentiment === '利多' ? 'badge-green' : (n.sentiment === '利空' ? 'badge-red' : 'badge-slate');
      const iBadge = n.impact === '高' ? 'badge-orange' : (n.impact === '中' ? 'badge-blue' : 'badge-slate');
      return `
        <div style="padding:18px 20px;border-bottom:1px solid rgba(51,65,85,.3)">
          <div style="display:flex;gap:10px;margin-bottom:10px;align-items:center;flex-wrap:wrap">
            <span class="badge ${sBadge}" style="font-size:12px;padding:4px 12px">${escapeRoutingText(n.sentiment)}</span>
            <span class="badge ${iBadge}" style="font-size:12px;padding:4px 12px">影響:${escapeRoutingText(n.impact)}</span>
            <span class="news-meta">${escapeRoutingText(n.source)} | ${escapeRoutingText(n.published)}</span>
          </div>
          <a class="news-headline" data-safe-url="${escapeRoutingText(n.link)}" style="margin-bottom:16px">${escapeRoutingText(n.title)}</a>
          <div class="prose" style="background:rgba(59,130,246,.06);padding:18px;border-radius:var(--radius-md);border:1px solid rgba(59,130,246,0.1)">
             AI 解析：${escapeRoutingText(n.ai_reason || n.summary || '無特別說明')}
          </div>
        </div>`;
    }).join('');
    bindSafeExternalLinks(list);
  } else {
    list.innerHTML = `<p style="padding:20px;color:var(--red-400);font-size:15px">分析失敗：${escapeRoutingText(res.message || '無資料')}</p>`;
  }
  btn.disabled = false;
}

// ============================
// SENTIMENT
// ============================
let sentimentRequestVersion = 0;
async function fetchSentiment() {
  const version = ++sentimentRequestVersion;
  const btn = document.getElementById('btn-sentiment');
  const scoreEl = document.getElementById('sentiment-score');
  const labelEl = document.getElementById('sentiment-label');
  const reasonEl = document.getElementById('sentiment-reasoning');
  const grid = document.getElementById('sentiment-news-grid');
  const details = document.getElementById('sentiment-components');
  btn.disabled = true;
  scoreEl.innerText = '…';
  scoreEl.style.color = '#94a3b8';
  scoreEl.style.textShadow = 'none';
  labelEl.innerText = '資料讀取中';
  reasonEl.innerText = '讀取最近可得 VIX 日收盤與 72 小時內財經新聞…';
  grid.innerHTML = '';
  details.innerHTML = '';
  document.getElementById('sentiment-recommend').innerHTML = '';
  const num = value => typeof value === 'number' && Number.isFinite(value) ? value.toFixed(2) : '—';
  const link = (url, label) => {
    try {
      const parsed = new URL(url);
      if (!['https:', 'http:'].includes(parsed.protocol)) return escapeRoutingText(label);
      return '<a target="_blank" rel="noopener noreferrer" href="' + escapeRoutingText(parsed.href) + '">' + escapeRoutingText(label) + '</a>';
    } catch (_) { return escapeRoutingText(label); }
  };
  try {
    const res = await apiCall('/api/sentiment', 'GET');
    if (version !== sentimentRequestVersion) return;
    if (!res || !res.components) throw new Error('unavailable');
    const valid = typeof res.score === 'number' && Number.isFinite(res.score);
    scoreEl.innerText = valid ? res.score : '—';
    scoreEl.style.color = valid && res.score >= 56 ? '#22c55e' : valid && res.score <= 45 ? '#ef4444' : '#94a3b8';
    labelEl.innerText = valid ? res.label : '資料不足，暫不評分';
    reasonEl.innerText = (res.reasoning || '') + '\n' + (res.methodology?.description || '');
    const v = res.components.vix || {}, n = res.components.news || {}, c = res.contributions || {};
    const status = item => item.status === 'available' ? '可用' : '暫缺：' + (item.reason_code || '來源未提供');
    details.innerHTML = '<div class="card"><div class="card-body">' +
      '<h3>VIX 80%</h3><p>最近可得 VIX 日收盤：' + num(v.raw_value) + '；日期 ' + escapeRoutingText(v.as_of || '未知') + '（美國紐約日期，非即時）</p>' +
      '<p>標準化分數 ' + num(v.score) + '；加權貢獻 ' + num(c.vix) + '；' + escapeRoutingText(status(v)) + '</p>' +
      '<p>' + link(v.source_url || '', v.source || 'Cboe VIX') + ' · 抓取時間 ' + escapeRoutingText(v.fetched_at || '未知') + '</p>' +
      '<h3>新聞／消息 20%</h3><p>72 小時內有效新聞 ' + escapeRoutingText(n.eligible_count ?? 0) + ' 則；成功評分 ' + escapeRoutingText(n.scored_count ?? 0) + ' 則</p>' +
      '<p>新聞分數 ' + num(n.score) + '；加權貢獻 ' + num(c.news) + '；' + escapeRoutingText(status(n)) + '</p>' +
      '<p>合成公式：VIX 標準化分數 × 0.8 ＋ 新聞分數 × 0.2，四捨五入。</p>' +
      '<p>專案換算節點（VIX→分數）：10→100、15→75、20→50、30→25、40→0；節點間線性換算，超出截於 0–100。</p>' +
      '<p>VIX 為四個日曆日內的最近可得日收盤；此可用性規則不代表核對最新美國交易日。兩部分皆有效才產生總分。</p></div></div>';
    grid.innerHTML = (res.news_analysis || []).map(n => '<div class="news-tile">' +
      '<span class="sentiment-tag">' + escapeRoutingText(n.sentiment || '尚未評分') + '</span>' +
      '<div class="news-headline">' + escapeRoutingText(n.title || '') + '</div>' +
      '<div class="prose">' + escapeRoutingText(n.summary || '') + '</div>' +
      '<p>' + link(n.link || '', n.source || '原始新聞') + ' · ' + escapeRoutingText(n.published_at || '日期未提供') + '</p></div>').join('');
  } catch (_) {
    if (version !== sentimentRequestVersion) return;
    scoreEl.innerText = '—';
    labelEl.innerText = '暫時無法取得資料';
    reasonEl.innerText = '來源或分析暫時不可用，請稍後重試；未使用中立分數補值。';
  } finally {
    if (version === sentimentRequestVersion) btn.disabled = false;
  }
}
