// ============================
// HOME / WAR PAGE
// ============================
let homeOverviewLoading = false;
let homeNewsLoading = false;
let homeMacroLoading = false;

function homeFinite(value) {
  if (!['number', 'string'].includes(typeof value) || (typeof value === 'string' && !value.trim())) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function homeTimestamp(value) {
  if (typeof value === 'number') return Number.isFinite(value) && value > 0 && value * 1000 <= Date.now() ? value * 1000 : null;
  if (typeof value !== 'string' || !value.trim()) return null;
  let source = value.trim();
  const datePart = source.match(/^\d{4}-\d{2}-\d{2}/);
  if (datePart) {
    const check = new Date(datePart[0] + 'T00:00:00Z');
    if (!Number.isFinite(check.getTime()) || check.toISOString().slice(0, 10) !== datePart[0]) return null;
  }
  if (/^\d{4}-\d{2}-\d{2}$/.test(source)) source += 'T00:00:00+08:00';
  else source = source.replace(/ 台北$/, '+08:00').replace(/ UTC$/, 'Z').replace(' ', 'T');
  if (!/(?:Z|[+-]\d{2}:\d{2})$/.test(source)) return null;
  const timestamp = Date.parse(source);
  return Number.isFinite(timestamp) && timestamp <= Date.now() ? timestamp : null;
}

function homeDateLabel(value) {
  const timestamp = homeTimestamp(value);
  if (timestamp === null) return '日期未提供';
  if (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  return new Intl.DateTimeFormat('zh-TW', {timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'}).format(new Date(timestamp)) + ' 台北';
}

function homeNewsItems(rows) {
  return (Array.isArray(rows) ? rows : []).filter(item => item && typeof item === 'object' && !Array.isArray(item)).map((item, index) => ({item, index, timestamp: homeTimestamp(homeFinite(item.published_ts)) ?? homeTimestamp(item.published)}))
    .sort((a, b) => (b.timestamp ?? -Infinity) - (a.timestamp ?? -Infinity) || a.index - b.index).slice(0, 10);
}

function homeAIBlocks(text) {
  const blocks = []; let paragraph = [], list = [], listKind = '';
  const flushParagraph = () => { if (paragraph.length) { blocks.push({kind: 'p', text: paragraph.join('\n')}); paragraph = []; } };
  const flushList = () => { if (list.length) { blocks.push({kind: listKind, items: list}); list = []; listKind = ''; } };
  String(text).split(/\r?\n/).forEach(line => {
    if (!line.trim()) { flushParagraph(); flushList(); return; }
    const headingLine = line.trim();
    const heading = headingLine.match(/^(#{1,3})\s+(.+)$/);
    const boldHeading = headingLine.match(/^\*\*(.+)\*\*$/);
    const bullet = line.match(/^\s*(?:([-*+])\s+|(\d+)[.)]\s+)(.*)$/);
    if (heading) { flushParagraph(); flushList(); blocks.push({kind: 'h' + (heading[1].length + 2), text: heading[2]}); }
    else if (boldHeading) { flushParagraph(); flushList(); blocks.push({kind: 'h3', text: boldHeading[1]}); }
    else if (bullet) {
      flushParagraph(); const kind = bullet[2] ? 'ol' : 'ul';
      if (listKind && listKind !== kind) flushList();
      listKind = kind; list.push(bullet[3]);
    } else { flushList(); paragraph.push(line); }
  });
  flushParagraph(); flushList(); return blocks;
}

function homeAIPreviewBlocks(blocks) {
  const preview = []; let headings = [], contentCount = 0;
  for (const block of blocks) {
    if (/^h[345]$/.test(block.kind)) { headings.push(block); continue; }
    if (contentCount === 3) break;
    preview.push(...headings, block); headings = []; contentCount++;
  }
  if (!contentCount) preview.push(...headings);
  return preview;
}

function appendHomeAIText(element, text) {
  const value = String(text); const bold = /\*\*([^*\n]+)\*\*/g;
  let previous = 0, match;
  while ((match = bold.exec(value)) !== null) {
    element.appendChild(document.createTextNode(value.slice(previous, match.index)));
    const strong = document.createElement('strong'); strong.textContent = match[1]; element.appendChild(strong);
    previous = bold.lastIndex;
  }
  element.appendChild(document.createTextNode(value.slice(previous)));
}

function appendHomeProvenance(box, visible, explanation) {
  const coverage = document.createElement('p'); coverage.className = 'home-coverage'; coverage.textContent = visible;
  const details = document.createElement('details'); details.className = 'home-more home-data-details';
  const label = document.createElement('summary'); label.textContent = '資料來源與計算方式';
  const body = document.createElement('p'); body.className = 'read-meta'; body.textContent = explanation;
  details.append(label, body); box.append(coverage, details);
}

function renderHomeAI(text, result) {
  const box = document.getElementById('war-ai-summary');
  const original = typeof text === 'string' ? text : '';
  if (!original.trim()) { box.textContent = '摘要暫時無法取得，未收到完整內容。'; return; }
  const preview = document.createElement('div'); preview.className = 'home-ai-blocks';
  homeAIPreviewBlocks(homeAIBlocks(original)).forEach(block => {
    const element = document.createElement(block.kind);
    if (block.items) block.items.forEach(item => { const line = document.createElement('li'); appendHomeAIText(line, item); element.appendChild(line); });
    else appendHomeAIText(element, block.text);
    preview.appendChild(element);
  });
  const full = document.createElement('details'); full.className = 'home-more';
  const summary = document.createElement('summary'); summary.textContent = '展開完整 AI 原文';
  const raw = document.createElement('pre'); raw.className = 'home-ai-original'; raw.textContent = original;
  full.append(summary, raw);
  const provenance = document.createElement('p'); provenance.className = 'read-meta';
  const sources = Array.isArray(result.sources_used) ? result.sources_used.join('、') : '未提供';
  provenance.textContent = `AI 產生：${homeDateLabel(result.generated_at)}；新聞發布範圍：${homeDateLabel(result.news_published_from)} 至 ${homeDateLabel(result.news_published_to)}。來源：${sources || '未提供'}；${result.from_cache ? '先前生成結果' : '本次生成'}。`;
  box.replaceChildren(preview, full, provenance);
}

async function fetchWarData() {
  const button = document.getElementById('btn-war');
  if (button.disabled) return;
  const box = document.getElementById('war-ai-summary');
  button.disabled = true;
  box.innerHTML = '<div class="loading"><div class="spinner"></div><p class="loading-text">正在產生 AI 摘要…</p></div>';
  try {
    const result = await apiCall('/auto_news');
    if (result.status === 'success') renderHomeAI(result.summary, result);
    else box.textContent = result.message || 'AI 摘要暫時無法取得，市場資料與新聞仍可閱讀。';
  } catch (_) { box.textContent = 'AI 摘要暫時無法取得，請稍後再試。'; }
  finally { button.disabled = false; }
}

async function fetchHomeNews() {
  if (homeNewsLoading) return;
  homeNewsLoading = true;
  const button = document.getElementById('btn-home-news');
  const news = document.getElementById('war-news');
  button.disabled = true;
  news.innerHTML = '<div class="loading"><div class="spinner"></div><p class="loading-text">正在讀取最新新聞…</p></div>';
  try {
    const result = await apiCall('/news?limit=10');
    if (result.status !== 'success') { news.textContent = result.message || '新聞來源暫時無法取得，請稍後更新新聞。'; return; }
    const items = homeNewsItems(result.data);
    news.replaceChildren();
    if (!items.length) { news.textContent = '目前沒有可用新聞，請稍後更新新聞。'; return; }
    items.forEach(({item: n, timestamp}) => {
      const details = document.createElement('details'); details.className = 'news-entry';
      const summary = document.createElement('summary');
      const title = document.createElement('span'); title.className = 'news-headline'; title.textContent = n.title || '來源未提供標題';
      const metadata = document.createElement('span'); metadata.className = 'news-meta';
      const source = document.createElement('span'); source.className = 'badge badge-slate'; source.textContent = n.source || '來源未提供';
      const published = document.createElement('span'); published.textContent = timestamp === null ? '發布時間未提供或無法確認' : homeDateLabel(timestamp / 1000);
      metadata.append(source, published); summary.append(title, metadata);
      const body = document.createElement('div'); body.className = 'news-body prose'; body.textContent = n.summary || '來源未提供摘要。';
      const url = safeNewsUrl(n.link);
      if (url && !new URL(url).username && !new URL(url).password) {
        const linkBox = document.createElement('div'); linkBox.style.marginTop = '12px';
        const link = document.createElement('a'); link.href = url; link.target = '_blank'; link.rel = 'noopener noreferrer'; link.className = 'calendar-source'; link.textContent = '閱讀原始新聞 ⭧';
        linkBox.appendChild(link); body.appendChild(linkBox);
      }
      details.append(summary, body); news.appendChild(details);
    });
  } catch (_) { news.textContent = '新聞來源暫時無法取得，請稍後更新新聞。'; }
  finally { homeNewsLoading = false; button.disabled = false; }
}

function industryMeter(value, rows) {
  const peak = Math.max(...rows.map(row => Math.abs(homeFinite(row.average_change) ?? 0)));
  if (value === null) return '';
  const width = peak ? 100 * (Math.abs(value) / peak) : 0;
  return `<span class="industry-meter" aria-hidden="true"><span class="${value < 0 ? 'loss' : 'gain'}" style="width:${width}%"></span></span>`;
}

// Return plain text only. The latest fetch and the trading session can differ.
function quoteSnapshotNotice(snapshot) {
  if (!snapshot) return '';
  const failed = Array.isArray(snapshot.failed_markets) ? snapshot.failed_markets.join('、') : '';
  if (snapshot.state === 'live' && !failed) return '';
  const issue = (failed || '行情') + '更新暫時異常';
  if (snapshot.state === 'unavailable') return issue + '，暫無可用備援。';
  let status;
  if (snapshot.state === 'refreshing') status = failed ? issue + '，背景重試中' : '行情更新中';
  else if (snapshot.state === 'seed' && !failed) status = '行情更新中';
  else if (snapshot.state === 'fallback' || snapshot.state === 'seed') status = issue;
  else return failed ? issue + '。' : '';
  const stamp = homeDateLabel(snapshot.fetched_at);
  const sources = Object.values(snapshot.sources || {}).filter(Boolean).join('、');
  const origin = snapshot.state === 'seed' ? '預存備援' : '最近成功資料';
  return [
    status + '，採用' + origin,
    (snapshot.as_of || '日期未提供') + ' 收盤',
    stamp === '日期未提供' ? '取得時間未提供' : stamp + ' 取得',
    (snapshot.state === 'fallback' ? '備援來源 ' : '') + (sources || '來源未提供')
  ].join(' · ') + '。';
}

function overviewCacheNotice(cache) {
  if (!cache?.degradation) return '';
  const failed = cache.degradation;
  const missing = [...(failed.excluded_markets || []), ...(failed.unavailable_sources || [])];
  const detail = missing.length ? `（${missing.join('、')}）` : '';
  return `更新未完成${detail}，顯示 ${Math.ceil(cache.age_seconds)} 秒前的資料。`;
}

async function fetchHomeOverview() {
  if (homeOverviewLoading) return;
  homeOverviewLoading = true;
  const button = document.getElementById('btn-home-overview'); button.disabled = true;
  const industryBox = document.getElementById('home-industries');
  const trendingBox = document.getElementById('home-trending');
  industryBox.textContent = '正在讀取產業行情…'; trendingBox.textContent = '正在讀取新聞關注資料…';
  try {
    const result = await apiCall('/api/market-insights');
    const snapshotNotice = quoteSnapshotNotice(result.data?.quote_snapshot);
    if (!['success', 'partial'].includes(result.status)) { industryBox.textContent = snapshotNotice || result.message || '產業行情暫時無法取得。'; trendingBox.textContent = '新聞關注資料暫時無法取得。'; return; }
    const notice = overviewCacheNotice(result.cache);
    const data = result.data || {}, industries = data.industries || {}, trending = data.trending || {};
    const industryRows = (Array.isArray(industries.items) ? industries.items : []).filter(item => homeFinite(item.average_change) !== null).slice().sort((a, b) => Number(b.average_change) - Number(a.average_change)).slice(0, 5);
    industryBox.innerHTML = industryRows.length ? `<ol class="home-rank-list">${industryRows.map((item, index) => { const value = Number(item.average_change); return `<li class="home-rank-row"><span class="home-rank-number">${index + 1}</span><div><div class="home-rank-title">${escapeRoutingText(item.industry)}</div><div class="home-rank-note">上漲 ${escapeRoutingText(item.advancers ?? '未提供')} / 樣本 ${escapeRoutingText(item.company_count ?? '未提供')}</div>${industryMeter(value, industryRows)}</div><span class="home-rank-value" style="color:${value > 0 ? 'var(--red-400)' : value < 0 ? 'var(--green-400)' : 'var(--ink)'}">${value > 0 ? '+' : ''}${value.toFixed(2)}%</span></li>`; }).join('')}</ol>` : '<p class="home-empty">目前沒有可用的產業行情。</p>';
    const coverage = industries.coverage || {};
    const excluded = (coverage.excluded_markets || []).length ? `部分市場未納入：${coverage.excluded_markets.join('、')}。` : '';
    appendHomeProvenance(industryBox,
      snapshotNotice && result.data.quote_snapshot.as_of && result.data.quote_snapshot.state !== 'unavailable'
        ? snapshotNotice + excluded :
        `交易日 ${homeDateLabel(industries.as_of)} 收盤 · ${industries.market || '市場範圍未提供'}。${excluded}${snapshotNotice || notice}`,
      `${industries.ranking_method || '計算方法未提供'}。來源：${industries.source || '未提供'}。來源日期：${Object.entries(coverage.market_dates || {}).map(([market, date]) => `${market} ${homeDateLabel(date)}`).join('、') || '未提供'}。${excluded}`);
    const stockRows = (Array.isArray(trending.items) ? trending.items : []).slice(0, 5);
    trendingBox.innerHTML = stockRows.length ? `<ol class="home-rank-list">${stockRows.map((item, index) => `<li class="home-rank-row"><span class="home-rank-number">${index + 1}</span><div><div class="home-rank-title"><button type="button" class="home-stock-entry" data-home-ticker="${escapeRoutingText(item.ticker)}">${escapeRoutingText(item.ticker)} ${escapeRoutingText(item.name)}</button></div><div class="home-rank-note">${escapeRoutingText(item.latest_headline || '未提供相關標題')}</div></div><span class="home-rank-value">${escapeRoutingText(item.mention_count ?? '—')} 則</span></li>`).join('')}</ol>` : '<p class="home-empty">最近新聞沒有可辨識的個股提及。</p>';
    trendingBox.querySelectorAll('button[data-home-ticker]').forEach(button => button.addEventListener('click', () => {
      document.getElementById('quick-search-input').value = button.dataset.homeTicker;
      quickSearch();
    }));
    appendHomeProvenance(trendingBox,
      `${notice}最近 72 小時新聞提及；${(trending.unavailable_sources || []).length ? '部分來源暫缺。' : '僅涵蓋 RSS 來源。'}新聞日期依原始報導，未提供單一更新時間。`,
      `代表新聞關注而非成交量。來源：${(trending.sources || []).join('、') || '未提供'}。每篇同一股票至多計一次，依近期提及與跨來源數排序。${(trending.unavailable_sources || []).length ? `暫缺來源：${trending.unavailable_sources.join('、')}。` : ''}`);
  } catch (_) { industryBox.textContent = '產業行情暫時無法取得，請稍後更新。'; trendingBox.textContent = '新聞關注資料暫時無法取得，請稍後更新。'; }
  finally { homeOverviewLoading = false; button.disabled = false; }
}

function calendarReadableSourceUrl(value) {
  const safe = safeNewsUrl(value);
  if (!safe) return '';
  const url = new URL(safe);
  if (url.username || url.password) return '';
  const readablePages = {
    'https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL': 'https://www.twse.com.tw/zh/announcement/ex-right/twt48u.html',
    'https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule': 'https://www.twse.com.tw/zh/trading/holiday.html'
  };
  return readablePages[url.origin + url.pathname] || safe;
}

async function fetchMarketCalendar() {
  const box = document.getElementById('market-calendar');
  if (!box) return;
  const res = await apiCall('/api/market-calendar');
  const data = res.data || {};
  const items = data.items || [];
  const eventHtml = event => `<li class="calendar-event"><time datetime="${escapeRoutingText(event.date)}">${escapeRoutingText(event.date)}</time><div class="calendar-event-body"><span class="badge badge-orange">${escapeRoutingText(event.kind)}</span><h3>${escapeRoutingText(event.title)}</h3><a class="calendar-source" data-safe-url="${escapeRoutingText(calendarReadableSourceUrl(event.source_url))}">查看官方公告 ⭧</a></div></li>`;
  const additionalEvents = items.length > 6 ? `<details class="calendar-more"><summary><span class="calendar-expand-label">展開其餘 ${items.length - 6} 筆事件</span><span class="calendar-collapse-label">收合其餘事件</span></summary><ol class="calendar-list">${items.slice(6).map(eventHtml).join('')}</ol></details>` : '';
  box.innerHTML = items.length ? `<ol class="calendar-list">${items.slice(0, 6).map(eventHtml).join('')}</ol>${additionalEvents}`
    : '<p>目前沒有可驗證的近期事件；官方資料可能尚未公告或暫時無法取得。</p>';
  const note = document.createElement('div');
  note.className = 'calendar-note';
  note.textContent = `台北日期 · 未來 60 天；範圍僅包含已公告的上市除權息與市場休市${(data.unavailable_sources || []).length ? '；部分來源暫缺' : ''}。`;
  box.appendChild(note);
  const retry = document.createElement('button'); retry.className = 'btn-outline';
  retry.textContent = '更新行事曆'; retry.addEventListener('click', fetchMarketCalendar); box.appendChild(retry);
  bindSafeExternalLinks(box);
}

// Quick Search
function quickSearch() {
  const input = document.getElementById('quick-search-input');
  if (!setWorkspaceTicker(input.value)) return;
  workspaceView = 'overview';
  navigateTo('insights');
  applySnapshotView();
  input.value = '';
}
