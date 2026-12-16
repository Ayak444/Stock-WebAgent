// ============================
// AUTH
// ============================
function showAuthModal(mode = 'login') {
  authMode = mode;
  openModal('auth-modal');
  document.getElementById('auth-error').style.display = 'none';
  const isSignup = mode === 'signup';
  document.getElementById('auth-modal-title').innerText = isSignup ? '註冊' : '登入';
  document.getElementById('auth-name').style.display = isSignup ? 'block' : 'none';
  document.getElementById('auth-name-label').hidden = !isSignup;
  document.getElementById('auth-email').focus();
  document.getElementById('auth-submit-btn').innerText = isSignup ? '註冊' : '登入';
  document.getElementById('auth-toggle-link').innerText = isSignup ? '已有帳號？點此登入' : '還沒有帳號？點此註冊';
}

function toggleAuthMode() { showAuthModal(authMode === 'login' ? 'signup' : 'login'); }

async function handleAuthSubmit() {
  const email = document.getElementById('auth-email').value.trim();
  const password = document.getElementById('auth-password').value.trim();
  const name = document.getElementById('auth-name').value.trim();
  const errDiv = document.getElementById('auth-error');
  if (!email || !password) { errDiv.innerText = '請填寫信箱與密碼'; errDiv.style.display = 'block'; return; }
  if (authMode === 'signup') {
    const res = await apiCall('/auth/signup', 'POST', { email, password, name });
    if (res.status === 'success') { showToast('註冊成功！請登入', 'success'); showAuthModal('login'); }
    else {
      let errMsg = res.detail || res.message || '註冊失敗';
      if (typeof errMsg === 'object') errMsg = JSON.stringify(errMsg);
      errDiv.innerText = errMsg;
      errDiv.style.display = 'block';
    }
  } else {
    const res = await apiCall('/auth/login', 'POST', { email, password });
    if (res.status === 'success') {
      if (currentUser?.id !== res.user?.id) clearAccountPortfolio();
      currentUser = res.user;
      resetNotificationAccount();
      closeModal('auth-modal');
      updateAuthUI();
      loadPositionsFromServer();
      if (document.getElementById('page-volume-settings').classList.contains('active')) loadVolumeSettings();
      showToast(`歡迎回來，${res.user.name || res.user.email}！`, 'success');

      // Trigger dashboard transition if landing is still active
      if (document.getElementById('landing').style.display !== 'none') {
        enterDashboard();
      }
    } else {
      let errMsg = res.detail || res.message || '登入失敗';
      if (typeof errMsg === 'object') errMsg = JSON.stringify(errMsg);
      errDiv.innerText = errMsg;
      errDiv.style.display = 'block';
    }
  }
}

async function logout() {
  const result = await apiCall('/auth/logout', 'POST');
  if (result.status !== 'success') {
    showToast(result.message || '登出失敗，請稍後再試', 'error');
    return;
  }
  currentUser = null;
  clearAccountPortfolio();
  notificationCandidate = '';
  resetNotificationAccount();
  updateAuthUI();
  loadVolumeSettings();
  showToast('已成功登出', 'info');
}

function clearAccountPortfolio() {
  positions = [];
  renderPositions();
  document.getElementById('stress-result').textContent = '';
  document.getElementById('stress-history-content').textContent = '';
  const history = document.getElementById('stress-history-modal');
  if (history.classList.contains('open')) closeModal(history.id);
}

function updateAuthUI() {
  const authSec = document.getElementById('auth-section');
  authSec.replaceChildren();
  if (currentUser) {
    const label = document.createElement('span');
    label.style.cssText = 'color:#fff;font-size:13px;font-weight:700';
    label.textContent = ` ${currentUser.name || currentUser.email}`;
    const button = document.createElement('button');
    button.className = 'btn-ghost';
    button.style.cssText = 'font-size:12px;color:var(--slate-400)';
    button.textContent = '登出';
    button.addEventListener('click', logout);
    authSec.append(label, button);
  } else {
    const button = document.createElement('button');
    button.className = 'btn-analyze';
    button.style.cssText = 'padding:6px 14px;font-size:12px';
    button.textContent = '登入 / 註冊';
    button.addEventListener('click', () => showAuthModal('login'));
    authSec.append(button);
  }
}

async function restoreAuth() {
  const res = await apiCall('/auth/me');
  const restoredUser = res.status === 'success' ? res.user : null;
  if (currentUser?.id !== restoredUser?.id) clearAccountPortfolio();
  currentUser = restoredUser;
  resetNotificationAccount();
  updateAuthUI();
  if (currentUser) loadPositionsFromServer();
  if (document.getElementById('page-volume-settings').classList.contains('active')) loadVolumeSettings();
}

async function loadVolumeSettings() {
  const state = document.getElementById('volume-settings-state');
  const version = ++notificationLoadVersion;
  const account = currentUser?.id || currentUser?.email || null;
  const form = document.getElementById('volume-settings-form');
  form.style.display = 'none';
  document.getElementById('volume-webhook').value = '';
  if (!currentUser) {
    resetNotificationAccount();
    state.textContent = '請先登入，再設定專屬的股票與 Discord Webhook。';
    const login = document.createElement('button'); login.className = 'btn-analyze'; login.textContent = '就地登入 / 註冊';
    login.addEventListener('click', () => showAuthModal('login')); state.appendChild(login);
    return;
  }
  state.textContent = '正在讀取設定…';
  const result = await apiCall('/api/account/volume-alerts');
  if (version !== notificationLoadVersion || account !== (currentUser?.id || currentUser?.email || null)) return false;
  if (result.status === 'error' || !Array.isArray(result.tickers)) {
    state.textContent = result.message || '暫時無法讀取設定';
    renderNotificationProgress();
    const retry = document.createElement('button');
    retry.className = 'btn-outline'; retry.textContent = '重新載入';
    retry.addEventListener('click', loadVolumeSettings); state.appendChild(retry);
    return false;
  }
  notificationSaved = {tickers: Array.isArray(result.tickers) ? result.tickers.slice() : [], webhook_configured: !!result.webhook_configured, webhook_readable: result.webhook_readable, recovery_reason: result.recovery_reason};
  notificationAccount = account;
  document.getElementById('volume-tickers').value = notificationSaved.tickers.join(',');
  document.getElementById('volume-draft-state').textContent = '';
  renderNotificationProgress();
  const needsRecovery = result.webhook_readable === false;
  document.getElementById('volume-webhook-state').textContent = needsRecovery
    ? (result.recovery_reason === 'encryption_not_configured'
      ? '目前無法讀取既有 Webhook；可勾選移除。若要更換，請先聯絡管理員恢復通知加密設定。'
      : '既有 Webhook 無法讀取，通知暫停；請重新輸入網址，或勾選移除現有 Webhook。')
    : result.webhook_configured
    ? '目前已有 Webhook；伺服器不會回傳原始網址。' : '尚未設定 Webhook；可先儲存股票清單。';
  document.getElementById('volume-remove-webhook').checked = false;
  state.textContent = needsRecovery ? '設定已載入，但 Webhook 需要重新設定或移除。' : notificationSaved.tickers.length ? '已讀取伺服器儲存設定；可編輯草稿。' : '追蹤清單目前是空的；先選擇股票，再設定接收方式。';
  form.style.display = 'block';
  applyNotificationCandidate();
  return true;
}

async function saveVolumeSettings() {
  const state = document.getElementById('volume-settings-state');
  const button = document.getElementById('volume-save-btn');
  const tickerText = document.getElementById('volume-tickers').value;
  const webhookInput = document.getElementById('volume-webhook');
  if (!currentUser) { showAuthModal('login'); return; }
  const tickers = tickerText.split(',').map(item => item.trim()).filter(Boolean);
  if (tickers.length > 20) { state.textContent = '最多 20 檔股票；請先移除超出的代號。草稿尚未儲存。'; return; }
  const account = currentUser.id || currentUser.email;
  const version = notificationLoadVersion;
  const saveVersion = ++notificationSaveVersion;
  button.disabled = true;
  state.textContent = '儲存中…';
  try {
    const result = await apiCall('/api/account/volume-alerts', 'PUT', {
      tickers,
      webhook: webhookInput.value || null,
      remove_webhook: document.getElementById('volume-remove-webhook').checked
    });
    if (account !== (currentUser?.id || currentUser?.email) || version !== notificationLoadVersion) return;
    webhookInput.value = '';
    if (result.status === 'error') {
      state.textContent = result.message || '儲存失敗';
    } else {
      const confirmed = await loadVolumeSettings();
      if (confirmed) showToast('通知設定已儲存並重新讀取', 'success');
    }
  } finally {
    if (saveVersion === notificationSaveVersion && account === (currentUser?.id || currentUser?.email)) button.disabled = false;
  }
}

// ============================
// POSITIONS
// ============================
let portfolioLoadVersion = 0;

async function loadPositionsFromServer() {
  const account = currentUser;
  const version = ++portfolioLoadVersion;
  if (!account) { positions = []; renderPositions(); return; }
  const res = await apiCall('/portfolio');
  if (account !== currentUser || version !== portfolioLoadVersion) return;
  if (res?.status !== 'success' || !Array.isArray(res.data)) {
    showToast(res?.message || '持股讀取失敗，原資料仍保留', 'error');
    return;
  }
  positions = res.data;
  renderPositions();
}

async function syncPositions() {
  if (!currentUser) return;
  const portfolio = positions.filter(item => item.code).map(item => ({...item, cost: item.cost === '' ? 0 : item.cost, shares: item.shares === '' ? 0 : item.shares}));
  const result = await apiCall('/portfolio', 'POST', { portfolio });
  if (result.status !== 'success') showToast(result.message || '儲存失敗；伺服器原持股仍保留', 'error');
}

function renderPositions() {
  const types = ['台股', 'ETF'];
  const list = document.getElementById('positions-list');
  list.replaceChildren();
  positions.forEach((p, i) => {
    const row = document.createElement('div');
    row.className = 'position-grid';
    row.style.marginBottom = '8px';
    const code = document.createElement('input');
    code.className = 'input';
    code.setAttribute('aria-label', `第 ${i + 1} 筆持股的股票代號`);
    code.value = p.code ?? '';
    code.placeholder = '例如: 2330';
    code.addEventListener('change', () => {
      positions[i].code = normalizeTicker(code.value);
      syncPositions(); renderPositions();
    });
    const type = document.createElement('select');
    type.className = 'input';
    type.setAttribute('aria-label', `第 ${i + 1} 筆持股的資產類型`);
    types.forEach(label => {
      const option = document.createElement('option');
      option.value = label; option.textContent = label; option.selected = label === p.type;
      type.appendChild(option);
    });
    type.addEventListener('change', () => { positions[i].type = type.value; syncPositions(); });
    const cost = document.createElement('input');
    cost.className = 'input'; cost.type = 'number'; cost.value = p.cost ?? '';
    cost.setAttribute('aria-label', `第 ${i + 1} 筆持股的平均成本`);
    cost.addEventListener('change', () => { positions[i].cost = cost.value; syncPositions(); });
    const shares = document.createElement('input');
    shares.className = 'input'; shares.type = 'number'; shares.value = p.shares ?? '';
    shares.setAttribute('aria-label', `第 ${i + 1} 筆持股的持有股數`);
    shares.addEventListener('change', () => { positions[i].shares = shares.value; syncPositions(); });
    const remove = document.createElement('button');
    remove.className = 'btn-remove'; remove.textContent = '×';
    remove.setAttribute('aria-label', `移除第 ${i + 1} 筆持股`);
    remove.addEventListener('click', () => removePosition(i));
    row.append(code, type, cost, shares, remove);
    list.appendChild(row);
  });
}

function addPosition() {
  if (!currentUser) { showAuthModal('login'); return; }
  positions.push({ code: '', type: '台股', cost: '', shares: '' });
  renderPositions();
  syncPositions();
}

function removePosition(i) { positions.splice(i, 1); renderPositions(); syncPositions(); }
