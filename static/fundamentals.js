async function fetchFundamentalsAndChips(ticker, request) {
  const fundDiv = document.getElementById('kline-fundamentals');
  fundDiv.style.display = 'block';

  document.getElementById('fund-eps').textContent = '讀取中...';
  document.getElementById('fund-pe').textContent = '讀取中...';
  document.getElementById('fund-yield').textContent = '讀取中...';
  document.getElementById('fund-rev').textContent = '讀取中...';
  document.getElementById('fund-cap').textContent = '讀取中...';
  document.getElementById('chip-content').innerHTML = '<span style="color:var(--slate-500)">讀取中...</span>';

  // Fundamentals
  apiCall(`/api/fundamentals/${ticker}`).then(res => {
    if (!researchRequestCurrent(request)) return;
    if(res.status === 'success' && res.data) {
      document.getElementById('fund-eps').textContent = res.data.eps ?? '—';
      document.getElementById('fund-pe').textContent = res.data.pe ?? '—';
      document.getElementById('fund-yield').textContent = res.data.dividendYield != null ? (res.data.dividendYield * 100).toFixed(2) + '%' : '—';
      document.getElementById('fund-rev').textContent = res.data.revenueGrowth != null ? (res.data.revenueGrowth * 100).toFixed(2) + '%' : '—';
      document.getElementById('fund-cap').textContent = res.data.marketCap != null ? (res.data.marketCap / 100000000).toFixed(2) + ' 億' : '—';
    } else {
      ['fund-eps', 'fund-pe', 'fund-yield', 'fund-rev', 'fund-cap'].forEach(id => { document.getElementById(id).textContent = '來源暫缺'; });
    }
  });

  // Chips
  apiCall('/api/chips').then(res => {
    if (!researchRequestCurrent(request)) return;
    if(res.data && res.data[ticker]) {
      const data = res.data[ticker];
      const forColor = data.Foreign > 0 ? 'var(--red-400)' : 'var(--green-400)';
      const truColor = data.Trust > 0 ? 'var(--red-400)' : 'var(--green-400)';
      document.getElementById('chip-content').innerHTML = `
        <div style="margin-bottom:12px">
          <div style="font-size:12px;color:var(--slate-400);margin-bottom:4px">外資買賣超</div>
          <div style="font-size:18px;font-weight:700;color:${forColor}">${data.Foreign > 0 ? '+' : ''}${fmt(data.Foreign / 1000, 2)} 張</div>
        </div>
        <div>
          <div style="font-size:12px;color:var(--slate-400);margin-bottom:4px">投信買賣超</div>
          <div style="font-size:18px;font-weight:700;color:${truColor}">${data.Trust > 0 ? '+' : ''}${fmt(data.Trust / 1000, 2)} 張</div>
        </div>
        <p style="font-size:11px;color:var(--slate-400)">交易日 ${escapeRoutingText(data.as_of)} · ${escapeRoutingText(data.market)}官方單日資料（1 張 = 1,000 股），不代表連續買超。<a data-safe-url="${escapeRoutingText(data.source)}">官方來源</a></p>
      `;
      bindSafeExternalLinks(document.getElementById('chip-content'));
    } else {
      document.getElementById('chip-content').innerHTML = '<span style="color:var(--slate-500)">無近期籌碼資料 (可能為盤後或假日無資料)</span>';
    }
  });
}
