// ============================
// GLOBAL STATE
// ============================
// Same-origin in production; local static/Vite previews use the local FastAPI port.
const apiMetaBase = document.querySelector('meta[name="api-base"]')?.content?.trim();
const localFrontendPorts = new Set(['5173', '5500', '5501']);
const API_BASE = (apiMetaBase || (
  location.protocol === 'file:' || localFrontendPorts.has(location.port)
    ? 'http://127.0.0.1:8000'
    : location.origin
)).replace(/\/$/, '');
window.STOCK_API_BASE = API_BASE;
let currentChatbotId = null;
let screenerTargets = [];
let positions = [];
let currentUser = null;
localStorage.removeItem('trade_user');
let authMode = 'login';
let klineDays = 180;
let currentKlineTicker = '';
let klineChart = null;
let currentKlineData = null;
let techTableData = [];
let techSortCol = -1;
let techSortAsc = true;

const fmt = (num, d = 2) => Number(num).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });

// ============================
// STOCK UTILS
// ============================
const stockNames = {
  "2330": "台積電", "2317": "鴻海", "2454": "聯發科", "2382": "廣達", "2603": "長榮",
  "2311": "日月光", "2325": "矽品", "3711": "日月光投控"
};

function normalizeTicker(val) {
  val = val.trim().toUpperCase();
  if (/^\d{4}$/.test(val)) return val + ".TW";
  return val;
}

function displayTicker(ticker) {
  const code = ticker.split('.')[0];
  const name = stockNames[code] || stockNames[ticker];
  return name ? `${ticker} ${name}` : ticker;
}

async function fetchStockNames() {
  try {
    const res = await apiCall('/api/stock_names');
    if (res.status === 'success' && res.data) {
      Object.assign(stockNames, res.data);
    }
  } catch(e) {}
}

// ============================
// API HELPER
// ============================
async function apiCall(endpoint, method = 'GET', body = null, attempt = 0) {
  let m = 'GET';
  if (typeof method === 'string') {
    m = method.toUpperCase();
  } else if (method && typeof method === 'object') {
    // Failsafe: if body was accidentally passed as second argument
    body = method;
    m = 'POST';
  }

  const opts = {
    method: m,
    credentials: 'same-origin',
    headers: {
      'Accept': 'application/json',
      'Content-Type': 'application/json'
    },
    signal: AbortSignal.timeout(['/analyze', '/backtest'].includes(endpoint) ? 65000 : 40000)
  };

  if (body) {
    opts.body = JSON.stringify(body);
  }

  try {
    const res = await fetch(API_BASE + endpoint, opts);
    const contentType = res.headers.get('content-type') || '';
    const payload = contentType.includes('application/json')
      ? await res.json()
      : { message: (await res.text()).trim() };
    if (!res.ok) {
      const retryableRead = m === 'GET' && attempt === 0 && [502,503,504].includes(res.status)
        && !endpoint.startsWith('/api/account/') && !endpoint.startsWith('/auth/');
      if (retryableRead) return apiCall(endpoint, m, body, attempt + 1);
      const rawDetail = payload.detail || payload.message || res.statusText;
      const detail = Array.isArray(rawDetail) ? rawDetail.map(x => x.msg || '輸入無效').join('；')
        : typeof rawDetail === 'object' ? (rawDetail.message || '服務暫時無法使用') : rawDetail;
      const retryAfter = res.status === 429 ? Number(res.headers.get('Retry-After')) : 0;
      const retryHint = Number.isFinite(retryAfter) && retryAfter > 0 ? `（${Math.ceil(retryAfter)} 秒後可重試）` : '';
      return { status: 'error', detail, message: `HTTP ${res.status}: ${detail}${retryHint}` };
    }
    return payload;
  } catch (e) {
    if (m === 'GET' && attempt === 0 && !endpoint.startsWith('/api/account/') && !endpoint.startsWith('/auth/')) {
      return apiCall(endpoint, m, body, attempt + 1);
    }
    const timedOut = e && e.name === 'TimeoutError';
    return {
      status: 'error',
      message: timedOut
        ? '伺服器啟動或資料讀取超時，請稍後按重新執行。'
        : '暫時無法連線，請確認網路後重新執行。',
      detail: e?.message || 'Network Error'
    };
  }
}

// ============================
// TOAST SYSTEM
// ============================
function showToast(message, type = 'info', duration = 4000) {
  const container = document.getElementById('toast-container');
  const icons = { success: '✅', error: '❌', warning: '⚠', info: 'ℹ' };
  if (type === 'success') container.querySelector?.('.toast.success')?.remove();
  const toast = document.createElement('div');
  toast.className = `toast ${type}`;
  const body = document.createElement('span');
  body.textContent = `${icons[type] || ''} ${message}`;
  const close = document.createElement('button');
  close.className = 'toast-close';
  close.textContent = '✕';
  close.addEventListener('click', () => toast.remove());
  toast.append(body, close);
  container.appendChild(toast);
  setTimeout(() => {
    toast.style.animation = 'toastOut .3s ease forwards';
    setTimeout(() => toast.remove(), 300);
  }, duration);
}

// ============================
// NAVIGATION
// ============================
const pageTitles = {
  heatmap: '市場熱力圖', watchlist: '自選股看板', compare: '多股比較',
  war: '市場總覽', stress: '資產壓力測試', tech: '全市場技術分析',
  kline: '個股 K 線圖', backtest: '策略回測', news: '新聞知識圖譜',
  sentiment: '市場情緒雷達', insights: '市場洞察', screener: 'AI 關聯選股',
  valuation: '價格與估值檢視',
  'volume-settings': '成交量通知設定'
};

let marketInsightsLoaded = false;

function navigateTo(pageName) {
  if (!Object.prototype.hasOwnProperty.call(pageTitles, pageName)) return;
  leaveChartPage(pageName);
  document.getElementById('landing').hidden = true;
  document.getElementById('landing').style.display = 'none';
  document.querySelector('.app').classList.add('active');
  document.querySelectorAll('#nav .nav-btn[data-page]').forEach(b => {
    b.classList.toggle('active', b.dataset.page === pageName);
  });
  document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
  const target = document.getElementById('page-' + pageName);
  if (target) target.classList.add('active');
  document.title = `${pageTitles[pageName] || ''} - 股金往來`;
  if (pageName === 'insights' && !marketInsightsLoaded) fetchMarketInsights();
  if (pageName === 'volume-settings') openNotificationSettings();
  renderWorkspace();
  document.querySelector('.content').scrollTop = 0;
  if (typeof activateMarketPage === 'function') activateMarketPage(pageName);
  requestAnimationFrame(resizeWorkspaceCharts);
  // Close sidebar on mobile
  if (window.innerWidth <= 768) {
    document.getElementById('sidebar').classList.remove('open');
    document.getElementById('sidebar-overlay').classList.remove('visible');
    document.getElementById('sidebar-overlay').style.display = 'none';
    document.getElementById('mobile-toggle').setAttribute('aria-expanded', 'false');
  }
}

document.querySelectorAll('#nav .nav-btn[data-page]').forEach(btn => {
  btn.addEventListener('click', () => navigateTo(btn.dataset.page));
});

// ============================
// MOBILE SIDEBAR
// ============================
function toggleSidebar() {
  const sidebar = document.getElementById('sidebar');
  const overlay = document.getElementById('sidebar-overlay');
  const isOpen = sidebar.classList.contains('open');
  sidebar.classList.toggle('open');
  document.getElementById('mobile-toggle').setAttribute('aria-expanded', String(!isOpen));
  if (!isOpen) {
    overlay.style.display = 'block';
    requestAnimationFrame(() => overlay.classList.add('visible'));
  } else {
    overlay.classList.remove('visible');
    setTimeout(() => overlay.style.display = 'none', 250);
  }
}

// ============================
// MODAL HELPERS
// ============================
function closeModal(id) {
  document.getElementById(id).classList.remove('open');
  document.getElementById(id).style.display = 'none';
  if (typeof modalReturnFocus !== 'undefined') modalReturnFocus.get(id)?.focus();
}
function openModal(id) {
  const el = document.getElementById(id);
  if (typeof modalReturnFocus !== 'undefined') modalReturnFocus.set(id, document.activeElement);
  el.style.display = 'flex';
  el.classList.add('open');
  el.querySelector('button, input, a[href]')?.focus();
}

// ============================
// CLOCK & MARKET STATUS
// ============================
function updateClock() {
  const now = new Date();
  document.getElementById('clock').textContent = now.toLocaleTimeString('zh-TW', { hour12: false });
}

async function fetchMarketStatus() {
  const badge = document.getElementById('market-badge');
  const dot = document.getElementById('market-dot');
  const text = document.getElementById('market-text');
  try {
    const res = await apiCall('/market_status');
    if (res.status === 'success') {
      if (res.is_open) {
        badge.className = 'market-badge open';
        dot.style.background = 'var(--green-400)';
        text.textContent = '盤中交易';
      } else {
        badge.className = 'market-badge closed';
        dot.style.background = 'var(--slate-500)';
        text.textContent = '已收盤';
      }
    }
  } catch (e) {
    // Fallback: estimate locally
    const now = new Date();
    const day = now.getDay();
    const h = now.getHours();
    const m = now.getMinutes();
    const mins = h * 60 + m;
    const isOpen = day >= 1 && day <= 5 && mins >= 540 && mins <= 810;
    badge.className = isOpen ? 'market-badge open' : 'market-badge closed';
    dot.style.background = isOpen ? 'var(--green-400)' : 'var(--slate-500)';
    text.textContent = isOpen ? '盤中交易' : '已收盤';
  }
}

// ============================
// HEALTH CHECK
// ============================
async function checkHealth() {
  const dotApi = document.getElementById('dot-api');
  const dotAi = document.getElementById('dot-ai');
  dotApi.className = 'status-dot';
  dotAi.className = 'status-dot';
  document.getElementById('api-status-text').textContent = 'API 確認中';
  document.getElementById('ai-status-text').textContent = 'AI 確認中';
  const res = await apiCall('/health');
  if (res.status === 'ok') {
    dotApi.classList.remove('err');
    if (!res.maiagent) dotAi.classList.add('err');
    document.getElementById('api-status-text').textContent = 'API 正常';
    document.getElementById('ai-status-text').textContent = res.maiagent ? 'AI 正常' : 'AI 暫缺';
  } else {
    dotApi.classList.add('err');
    dotAi.classList.add('err');
    document.getElementById('api-status-text').textContent = 'API 暫缺';
    document.getElementById('ai-status-text').textContent = 'AI 待確認';
    showToast(`連線失敗: ${res.message} (${API_BASE})`, 'error');
  }
}
