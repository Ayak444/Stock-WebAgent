// ============================
// STRESS TEST
// ============================
function hasStressQuote(price) {
  return Number.isFinite(price) && price > 0;
}

function renderStressHolding(ticker, quote, pl) {
  const name = escapeRoutingText(displayTicker(ticker));
  if (!hasStressQuote(quote?.price)) {
    return `<div class="card" style="margin-bottom:0"><div class="card-body"><strong>${name}</strong><p class="read-meta">行情暫缺</p></div></div>`;
  }

  const color = pl >= 0 ? 'var(--green-400)' : 'var(--red-400)';
  const hasScore = Number.isFinite(quote.score);
  const adviceColor = !hasScore ? 'badge-orange' : quote.score >= 60 ? 'badge-green' : (quote.score < 40 ? 'badge-red' : 'badge-orange');
  const signals = Array.isArray(quote.signals) ? quote.signals.filter(signal => typeof signal === 'string') : [];
  return `
    <div class="card" style="margin-bottom:0"><div class="card-body">
      <div style="display:flex;justify-content:space-between;margin-bottom:12px">
        <span style="font-size:18px;font-weight:800;color:#fff">${name}</span>
        <span style="font-weight:800;font-size:16px;color:${color}">${pl >= 0 ? '+' : ''}${fmt(pl)}%</span>
      </div>
      <div style="font-size:13px;color:var(--slate-400);margin-bottom:12px">報價 $${fmt(quote.price)} · 估值 ${escapeRoutingText(quote.valuation || '暫缺')}</div>
      <div style="margin-bottom:10px"><span class="badge ${adviceColor}" style="font-size:12px;padding:4px 12px">策略 ${escapeRoutingText(quote.advice || '暫缺')} · ${hasScore ? `${fmt(quote.score, 0)} 分` : '評分暫缺'}</span></div>
      ${quote.exit ? `<div style="font-size:12px;color:var(--red-400);margin-bottom:14px">⚠ ${escapeRoutingText(quote.exit)}</div>` : ''}
      <div style="background:rgba(15,23,42,0.4);padding:12px;border-radius:var(--radius-sm)">
        ${signals.map(s => `<div style="font-size:12px;color:var(--slate-300);margin-bottom:4px">• ${escapeRoutingText(s)}</div>`).join('') || '<span style="font-size:12px;color:var(--slate-500)">無特殊訊號</span>'}
      </div>
    </div></div>`;
}

async function runStressTest() {
  const btn = document.getElementById('btn-stress');
  const resultDiv = document.getElementById('stress-result');
  if (btn.disabled) return;
  const accountId = currentUser?.id ?? null;
  btn.disabled = true;
  resultDiv.innerHTML = '<div class="loading"><div class="spinner"></div><p class="loading-text">正在讀取持股行情並計算技術指標…</p></div>';

  try {
    const holdings = positions.filter(p => p.code).map(p => ({
      ticker: p.code, type: p.type, cost: Number(p.cost ?? 0), shares: Number(p.shares ?? 0)
    }));
    if (!holdings.length) {
      resultDiv.textContent = '';
      showToast('請先新增至少一檔持股', 'warning');
      return;
    }
    if (holdings.some(({cost, shares}) => !Number.isFinite(cost) || !Number.isFinite(shares) || cost < 0 || shares < 0)) {
      resultDiv.textContent = '請確認各檔持股的成本與股數。';
      return;
    }
    // The analysis only needs quotes. Keep the actual fractional units in the snapshot.
    const targets = holdings.map(({ticker, type}) => ({id: ticker, name: '', type, cost: 0, shares: 0}));
    const res = await apiCall('/analyze', 'POST', {targets});
    if (accountId !== (currentUser?.id ?? null)) return;
    if (res?.status !== 'success') {
      resultDiv.textContent = `分析失敗：${res?.message || '暫時無法取得行情'}`;
      return;
    }

    const quotes = new Map();
    for (const row of (Array.isArray(res.data) ? res.data : [])) {
      if (typeof row?.ticker === 'string') quotes.set(row.ticker, row);
    }
    const snapshots = [];
    const cardsHtml = holdings.map(({ticker, cost, shares}) => {
      const quote = quotes.get(ticker);
      if (!hasStressQuote(quote?.price)) return renderStressHolding(ticker, null);
      const pl = cost > 0 ? (quote.price - cost) / cost * 100 : 0;
      snapshots.push({ticker, cost, shares, price: quote.price, pl});
      return renderStressHolding(ticker, quote, pl);
    }).join('');

    const coverage = `<p class="read-meta">可用行情 ${snapshots.length} / ${holdings.length} 檔</p>`;
    if (snapshots.length < holdings.length) {
      resultDiv.innerHTML = `<div class="card"><div class="card-body">${coverage}<p>行情資料不足，投資組合總市值與損益暫缺。</p></div></div><div class="grid grid-2">${cardsHtml}</div>`;
      return;
    }

    const totalCost = snapshots.reduce((total, row) => total + row.cost * row.shares, 0);
    const totalValue = snapshots.reduce((total, row) => total + row.price * row.shares, 0);
    const totalPL = totalCost > 0 ? (totalValue - totalCost) / totalCost * 100 : 0;
    if (![totalCost, totalValue, totalPL].every(Number.isFinite)) {
      resultDiv.textContent = '持股金額超出可計算範圍，請檢查成本與股數。';
      return;
    }
    resultDiv.innerHTML = `
      <div class="card">
        <div class="card-header" style="font-size:16px"> 投資組合總結</div>
        <div class="card-body" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:16px">
          <div>${coverage}<span style="color:var(--slate-400);font-size:13px">外匯狀態 </span><span style="color:#fff;font-size:15px;font-weight:600">${escapeRoutingText(res.fx || '暫缺')}</span></div>
          <div style="text-align:right">
            <div style="font-size:12px;color:var(--slate-500);margin-bottom:4px;font-weight:600">總未實現損益</div>
            <div style="font-size:36px;font-weight:800;color:${totalPL >= 0 ? 'var(--green-400)' : 'var(--red-400)'};letter-spacing:-1px">${totalPL >= 0 ? '+' : ''}${fmt(totalPL)}%</div>
          </div>
        </div>
      </div>
      <div class="grid grid-2">${cardsHtml}</div>`;

    if (accountId) {
      try {
        const saved = await apiCall('/stress_test/save', 'POST', {
          scenario: '常規壓力測試',
          result: {total_cost: totalCost, total_value: totalValue, total_pl: totalPL, portfolio: snapshots}
        });
        if (accountId === currentUser?.id && saved?.status !== 'success') {
          showToast(saved?.message || '分析已完成，歷史紀錄儲存失敗', 'warning');
        }
      } catch {
        if (accountId === currentUser?.id) showToast('分析已完成，歷史紀錄儲存失敗', 'warning');
      }
    }
  } catch {
    if (accountId === (currentUser?.id ?? null)) resultDiv.textContent = '暫時無法完成分析，請稍後重試。';
  } finally {
    btn.disabled = false;
  }
}

async function fetchStressHistory() {
  openModal('stress-history-modal');
  const accountId = currentUser?.id ?? null;
  const content = document.getElementById('stress-history-content');
  content.innerHTML = '<div class="loading"><div class="spinner"></div></div>';
  const res = await apiCall('/stress_test/history').catch(() => null);
  if (accountId !== (currentUser?.id ?? null)) return;
  if (res?.status === 'success') {
    const records = Array.isArray(res.data) ? res.data.filter(record => record && typeof record === 'object') : [];
    if (!records.length) { content.innerHTML = '<p style="color:var(--slate-500);padding:20px;text-align:center">尚無歷史紀錄</p>'; return; }
    content.innerHTML = records.map(r => {
      const rd = r.result || {};
      const holdings = Array.isArray(rd.portfolio) ? rd.portfolio : [];
      const complete = holdings.length > 0 && holdings.every(p => p?.ticker && hasStressQuote(p.price)) &&
        [rd.total_cost, rd.total_value, rd.total_pl].every(Number.isFinite);
      const color = rd.total_pl >= 0 ? 'var(--green-400)' : 'var(--red-400)';
      const sign = rd.total_pl >= 0 ? '+' : '';
      const portHtml = holdings.filter(p => typeof p?.ticker === 'string').map(p => {
        const pl = hasStressQuote(p.price) && Number.isFinite(p.pl)
          ? `<span style="color:${p.pl >= 0 ? 'var(--green-400)' : 'var(--red-400)'}">${p.pl >= 0 ? '+' : ''}${fmt(p.pl)}%</span>`
          : '<span>損益暫缺</span>';
        return `
        <div style="display:flex;justify-content:space-between;font-size:13px;color:var(--slate-300);margin-top:6px;border-bottom:1px dashed var(--slate-700);padding-bottom:6px">
          <span>${escapeRoutingText(displayTicker(p.ticker))} (${escapeRoutingText(p.shares)}股)</span>
          ${pl}
        </div>`;
      }).join('');
      const ts = typeof r.created_at === 'string' ? r.created_at.replace('T', ' ').substring(0, 19) : '';
      return `
        <div style="background:var(--slate-800);padding:20px;border-radius:var(--radius-md);border:1px solid var(--glass-border);margin-bottom:14px">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px">
            <span style="color:var(--slate-400);font-family:monospace;font-size:13px">${escapeRoutingText(ts)} | ${escapeRoutingText(r.scenario || '未知情境')}</span>
            ${complete ? `<span style="font-weight:800;font-size:20px;color:${color}">${sign}${fmt(rd.total_pl)}%</span>` : ''}
          </div>
          ${complete ? `<div style="display:flex;justify-content:space-between;font-size:14px;margin-bottom:14px;color:#fff;font-weight:600">
            <span>總投入 $${fmt(rd.total_cost)}</span>
            <span>現值 $${fmt(rd.total_value)}</span>
          </div>` : '<p class="read-meta">歷史行情或金額資料不完整，總市值與損益無法核對。</p>'}
          <div style="background:rgba(15,23,42,0.4);padding:12px;border-radius:var(--radius-sm)">
            <div style="font-size:11px;color:var(--slate-500);margin-bottom:6px;font-weight:600">資產快照</div>
            ${portHtml}
          </div>
        </div>`;
    }).join('');
  } else {
    content.textContent = res?.message || '暫時無法取得歷史紀錄。';
  }
}

// ============================
// TECH ANALYSIS
// ============================
async function fetchTechAnalysis() {
  const btn = document.getElementById('btn-tech');
  const tbody = document.getElementById('tech-table');
  btn.disabled = true;
  tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;padding:30px"><div class="spinner" style="margin:0 auto"></div><p>正在取得行情；首次啟動可能需要約一分鐘…</p></td></tr>';
  const preset = [
    { id: '2330.TW', name: '台積電', type: '台股', cost: 0, shares: 0 },
    { id: '2317.TW', name: '鴻海', type: '台股', cost: 0, shares: 0 },
    { id: '2454.TW', name: '聯發科', type: '台股', cost: 0, shares: 0 },
    { id: '2382.TW', name: '廣達', type: '台股', cost: 0, shares: 0 },
    { id: '2603.TW', name: '長榮', type: '台股', cost: 0, shares: 0 }
  ];
  const mode = document.getElementById('analysis-mode').value;
  const res = await apiCall('/analyze', 'POST', { targets: preset, mode });
  if (res.status === 'success') {
    techTableData = res.data;
    renderTechTable(res.data);
  } else {
    tbody.innerHTML = `<tr><td colspan="6" style="color:var(--red-400);text-align:center">錯誤: ${escapeRoutingText(res.message)}</td></tr>`;
    const retry = document.createElement('button');
    retry.className = 'btn-outline'; retry.textContent = '重新分析';
    retry.addEventListener('click', fetchTechAnalysis);
    tbody.querySelector('td').appendChild(retry);
  }
  btn.disabled = false;
}

function escapeRoutingText(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[ch]);
}

function bindSafeExternalLinks(root) {
  root.querySelectorAll('a[data-safe-url]').forEach(link => {
    const url = safeNewsUrl(link.dataset.safeUrl);
    if (url) {
      link.setAttribute('href', url);
      link.setAttribute('target', '_blank');
      link.setAttribute('rel', 'noopener noreferrer');
    } else {
      link.replaceWith(document.createTextNode(link.textContent));
    }
    link.removeAttribute('data-safe-url');
  });
}

function renderTechTable(data) {
  document.getElementById('tech-table').innerHTML = data.map(s => {
    const scoreClass = s.score >= 70 ? 'high' : s.score >= 40 ? 'mid' : 'low';
    const scoreColor = s.score >= 70 ? 'var(--green-400)' : s.score >= 40 ? 'var(--yellow-400)' : 'var(--red-400)';
    const adviceBadge = s.score >= 60 ? 'badge-green' : (s.score < 40 ? 'badge-red' : 'badge-orange');
    const scoreWidth = Math.max(0, Math.min(100, Number(s.score) || 0));
    return `
      <tr style="cursor:pointer">
        <td><span style="color:#fff;font-size:14px;font-weight:700">${escapeRoutingText(displayTicker(s.ticker))}</span></td>
        <td style="text-align:right;font-family:monospace;font-size:14px;font-weight:600">$${fmt(s.price)}</td>
        <td style="text-align:center"><span style="font-size:12px;color:var(--slate-300)">${escapeRoutingText(s.valuation)}</span></td>
        <td><div style="font-size:11px;color:var(--slate-400);max-width:200px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${escapeRoutingText((s.signals || []).join(' | '))}</div></td>
        <td style="text-align:right"><div class="score-bar" style="justify-content:flex-end"><div class="score-bar-track" style="width:40px"><div class="score-bar-fill ${scoreClass}" style="width:${scoreWidth}%"></div></div><span style="font-weight:800;font-size:14px;color:${scoreColor};width:32px;text-align:right">${fmt(s.score, 0)}</span></div></td>
        <td style="text-align:right"><span class="badge ${adviceBadge}" style="font-size:11px">${escapeRoutingText(s.advice)}</span></td>
      </tr>`;
  }).join('');
  document.querySelectorAll('#tech-table tr').forEach((row, index) => {
    const item = data[index];
    row.addEventListener('click', () => {
      openWorkspaceKline(item.ticker);
    });
    const route = item.route || {};
    const ai = item.ai_route || {};
    const note = document.createElement('div');
    note.style.cssText = 'font-size:11px;color:var(--slate-400);margin-top:5px';
    note.textContent = `${route.source || '來源未知'} · ${route.asof || '日期未知'} 日線${route.degraded ? ' · 備援' : ''}${route.from_cache ? ' · 快取' : ''}`;
    row.cells[0].appendChild(note);
    const status = document.createElement('div');
    status.style.cssText = note.style.cssText;
    status.textContent = ai.used ? 'AI 分析' : ai.requested === 'deep' ? 'AI 未使用，顯示技術分析' : '技術分析';
    row.cells[5].appendChild(status);
    // Treat AI-generated advice as text, never executable markup.
    row.cells[5].querySelector('span').textContent = item.advice;
  });
}

function sortTechTable(colIdx) {
  if (techTableData.length === 0) return;
  if (techSortCol === colIdx) techSortAsc = !techSortAsc;
  else { techSortCol = colIdx; techSortAsc = true; }
  const keys = ['ticker', 'price', 'valuation', '', 'score', 'advice'];
  const key = keys[colIdx];
  if (!key) return;
  techTableData.sort((a, b) => {
    let va = a[key], vb = b[key];
    if (typeof va === 'number') return techSortAsc ? va - vb : vb - va;
    return techSortAsc ? String(va).localeCompare(String(vb)) : String(vb).localeCompare(String(vb));
  });
  renderTechTable(techTableData);
}
