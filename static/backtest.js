// ============================
// BACKTEST (NEW)
// ============================
function resetBacktestCosts() {
  document.getElementById('backtest-commission').value = '0.1425';
  document.getElementById('backtest-min-commission').value = '20';
  document.getElementById('backtest-sell-tax').value = '0.3';
}

function readBacktestCosts() {
  const read = (id, label, max, unit) => {
    const raw = document.getElementById(id).value.trim();
    const value = Number(raw);
    if (!raw || !Number.isFinite(value) || value < 0 || value > max) {
      throw new Error(`${label}必須是 0 至 ${max}${unit}的有效數值`);
    }
    return value;
  };
  return {
    commission_rate: read('backtest-commission', '手續費率', 10, '%') / 100,
    min_commission: read('backtest-min-commission', '最低手續費', 100000, ' 元'),
    sell_tax_rate: read('backtest-sell-tax', '賣出稅率', 10, '%') / 100
  };
}

async function runBacktest() {
  const btn = document.getElementById('btn-backtest');
  const resultDiv = document.getElementById('backtest-result');
  let ticker = document.getElementById('backtest-ticker').value.trim();
  const days = parseInt(document.getElementById('backtest-days').value, 10);
  if (!ticker) { showToast('請輸入股票代號', 'warning'); return; }
  let costs;
  try { costs = readBacktestCosts(); } catch (error) { showToast(error.message, 'warning'); return; }
  if (!setWorkspaceTicker(ticker)) return;
  ticker = workspaceTicker;
  const request = researchRequest('backtest');
  document.getElementById('backtest-ticker').value = ticker;
  btn.disabled = true;
  resultDiv.innerHTML = '<div class="loading"><div class="spinner"></div><p class="loading-text">取得行情並計算成本中；首次啟動可能需要約一分鐘…</p></div>';
  const res = await apiCall('/backtest', 'POST', { ticker, days, ...costs });
  if (!researchRequestCurrent(request)) return;
  if (res.ticker && validWorkspaceTicker(res.ticker) !== ticker) { resultDiv.textContent = '回傳股票與查詢不符，請重新執行回測。'; btn.disabled = false; return; }
  const numeric = value => value !== null && value !== undefined && Number.isFinite(Number(value)) ? Number(value) : null;
  const money = value => numeric(value) === null ? '—' : `NT$${numeric(value).toLocaleString('zh-TW', {maximumFractionDigits: 2})}`;
  const percent = (value, unit = '%') => numeric(value) === null ? '—' : `${numeric(value) >= 0 ? '+' : ''}${numeric(value).toFixed(2)}${unit}`;
  if (res.status === 'success') {
    const trades = Array.isArray(res.trades) ? res.trades : [];
    const costs = res.costs || {};
    const limitations = Array.isArray(res.limitations) ? res.limitations : [];
    resultDiv.innerHTML = `
      <div class="grid grid-4" style="margin-bottom:20px">
        <div class="backtest-stat"><div class="label">策略報酬率</div><div class="value">${percent(res.strategy_return)}</div></div>
        <div class="backtest-stat"><div class="label">買入持有報酬率</div><div class="value">${percent(res.buy_hold_return)}</div></div>
        <div class="backtest-stat"><div class="label">相對買入持有</div><div class="value">${percent(res.outperformance, ' %pt')}</div></div>
        <div class="backtest-stat"><div class="label">最大回撤 / 已平倉勝率</div><div class="value" style="font-size:22px">${percent(res.max_drawdown)} / ${percent(res.win_rate)}</div></div>
      </div>
      <div class="card"><div class="card-body" style="line-height:1.8;color:var(--slate-300)">
        <strong>模擬條件</strong><br>
        ${escapeRoutingText(res.window_start)} 至 ${escapeRoutingText(res.window_end)}，來源 ${escapeRoutingText(res.source)}，資料截至 ${escapeRoutingText(res.as_of)}；未還原日線。<br>
        初始 ${money(res.initial_capital)}；期末策略資產 ${money(res.final_value)}（現金 ${money(res.ending_cash)}、持股 ${numeric(res.ending_shares) ?? '—'} 股）；買入持有期末 ${money(res.buy_hold_final_value)}。<br>
        手續費率 ${percent(numeric(costs.commission_rate) === null ? null : costs.commission_rate * 100)}、最低 ${money(costs.min_commission)}；賣出稅率 ${percent(numeric(costs.sell_tax_rate) === null ? null : costs.sell_tax_rate * 100)}。共 ${trades.length} 筆成交、${numeric(res.closed_trade_count) ?? '—'} 筆已平倉交易。最後一日訊號 ${escapeRoutingText(res.latest_signal || 'NEUTRAL')}（尚未成交）。
      </div></div>
      ${trades.length > 0 ? `
      <div class="card"><div class="card-header"> 交易紀錄（${trades.length} 筆）</div>
        <div class="table-scroll" tabindex="0" role="region" aria-label="回測交易紀錄，可左右捲動"><table class="data-table"><thead><tr><th>動作</th><th>日期</th><th>股數</th><th>價格</th><th>手續費 / 稅</th><th>已平倉報酬</th></tr></thead><tbody>
          ${trades.map(t => `<tr><td>${escapeRoutingText(t.action)}</td><td>${escapeRoutingText(t.date)}</td><td>${numeric(t.shares) ?? '—'}</td><td>${money(t.price)}</td><td>${money(t.commission)} / ${money(t.tax)}</td><td>${percent(t.return_pct)}</td></tr>`).join('')}
        </tbody></table></div></div>` : '<div class="card"><div class="card-body">此窗口沒有成交；勝率不適用（—）。</div></div>'}
      <div class="card"><div class="card-body" style="color:var(--slate-400)">${limitations.map(item => `<div>• ${escapeRoutingText(item)}</div>`).join('')}</div></div>`;
    showToast('回測完成', 'success');
  } else {
    resultDiv.innerHTML = `<div class="card"><div class="card-body"><p style="color:var(--red-400)">回測失敗：${escapeRoutingText(res.message || '未知錯誤')}</p></div></div>`;
    const retry = document.createElement('button');
    retry.className = 'btn-outline'; retry.textContent = '重新執行';
    retry.addEventListener('click', runBacktest);
    resultDiv.querySelector('.card-body').appendChild(retry);
    showToast('回測執行失敗', 'error');
  }
  btn.disabled = false;
}
