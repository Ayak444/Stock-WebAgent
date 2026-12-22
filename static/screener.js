// ============================
// SCREENER
// ============================
function renderStockListHTML(title, emoji, stocks) {
  if (!stocks || stocks.length === 0) return '';
  return `
    <div style="margin-top:16px;background:rgba(15,23,42,0.3);border:1px solid var(--glass-border);border-radius:var(--radius-md);padding:16px">
      <div style="color:#fff;font-size:14px;font-weight:700;margin-bottom:12px;display:flex;align-items:center;gap:6px">
        <span>${escapeRoutingText(emoji)}</span> ${escapeRoutingText(title)}
      </div>
      ${stocks.map(fs => `
        <div style="margin-bottom:10px;border-bottom:1px dashed var(--slate-700);padding-bottom:10px;display:flex;flex-direction:column;gap:6px">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:4px">
            <span class="screener-stock-link" data-screener-ticker="${escapeRoutingText(fs.ticker)}" style="color:#fff;font-weight:700;font-size:14px;cursor:pointer">${escapeRoutingText(displayTicker(fs.ticker))} ${escapeRoutingText(fs.name || '')}</span>
            <span style="color:var(--slate-400);font-size:12px">現價：${escapeRoutingText(fs.price)} | 近5日：<span style="color:${fs.pct_5d >= 0 ? 'var(--green-400)' : 'var(--red-400)'}">${fs.pct_5d > 0 ? '+' : ''}${escapeRoutingText(fs.pct_5d)}%</span></span>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:6px">
            ${(fs.tags || []).length > 0 ? fs.tags.map(t => `<span class="badge ${t.includes('買超') || t.includes('強勢') ? 'badge-green' : (t.includes('賣超') || t.includes('錯殺') ? 'badge-red' : 'badge-orange')}">${escapeRoutingText(t)}</span>`).join('') : '<span class="badge badge-slate">觀察中</span>'}
          </div>
          ${fs.main_force ? `
          <div style="margin-top:6px;background:rgba(15,23,42,0.45);border:1px solid var(--glass-border);border-radius:var(--radius-sm);padding:10px">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px">
              <span style="font-size:12px;color:var(--slate-300)"> 主力動向：${escapeRoutingText(fs.main_force.bias || '無法判斷')}</span>
              <span style="font-size:11px;color:var(--orange-400)">動能 ${escapeRoutingText(fs.main_force.score ?? 0)}/100</span>
            </div>
            <div style="font-size:11px;color:var(--slate-500);line-height:1.5;margin-bottom:6px">${escapeRoutingText(fs.main_force.summary || '無資料')}</div>
            <div style="font-size:11px;color:var(--slate-300);line-height:1.6">
              ${(fs.main_force.patterns || []).map(p => `• ${escapeRoutingText(p)}`).join('<br>')}
            </div>
          </div>` : ''}
        </div>`).join('')}
    </div>`;
}

const screenerCharts = [];

async function runScreener() {
  if (screenerTargets.length === 0) { showToast('請在上方設定至少一檔目標標的', 'warning'); return; }
  const btn = document.getElementById('btn-screener');
  const resBox = document.getElementById('screener-result');
  const version = ++workspaceRequests.screener;
  for (const chart of screenerCharts.splice(0)) chart.dispose();
  btn.disabled = true;
  resBox.innerHTML = '<div class="loading"><div class="spinner"></div><p class="loading-text" style="margin-top:12px">正在分析產業族群、建構供應鏈並彙整主力動能...</p></div>';

  const res = await apiCall('/screener/analyze', 'POST', {
    source: 'manual',
    targets: screenerTargets,
    filters: []
  });

  if (version !== workspaceRequests.screener) return;
  if (res.status === 'success') {
    const data = res.data || [];
    if (data.length === 0) {
      resBox.innerHTML = '<div class="card"><div class="card-body" style="color:var(--slate-500);text-align:center">目前沒有可分析資料</div></div>';
      btn.disabled = false;
      return;
    }

    resBox.innerHTML = data.map((item, index) => {
      const ev = item.evaluated_stocks || [];
      const strongStocks = ev.filter(s => s.pct_5d >= 10 || (s.main_force && s.main_force.score >= 70));
      const weakStocks = ev.filter(s => s.pct_5d <= -10 || (s.main_force && s.main_force.score <= 30));
      const otherStocks = ev.filter(s => !strongStocks.includes(s) && !weakStocks.includes(s));
      const graphId = 'graph-' + index;

      return `
        <details style="background:var(--glass-bg);border:1px solid var(--glass-border);padding:20px;border-radius:var(--radius-lg);margin-bottom:16px;backdrop-filter:blur(8px)" open>
          <summary style="cursor:pointer;outline:none;display:flex;align-items:center;font-size:17px;font-weight:800;color:#fff;gap:8px">
            🎯 目標標的：${escapeRoutingText(displayTicker(item.target.ticker))} ${escapeRoutingText(item.target.name || '')}
          </summary>
          <div style="margin-top:20px;display:grid;gap:14px">
            <div id="${graphId}" style="width:100%;background:rgba(15,23,42,0.3);border:1px solid var(--glass-border);border-radius:var(--radius-md)">
              <span>關聯圖尚未載入。</span>
              <button type="button" class="btn-outline" data-retry-graph>重新載入關聯圖</button>
            </div>
            <div style="background:rgba(15,23,42,0.3);padding:14px;border-radius:var(--radius-sm);border-left:4px solid var(--blue-500)">
              <div style="color:var(--slate-500);font-size:11px;margin-bottom:4px;font-weight:600">所屬產業族群</div>
              <div style="color:var(--blue-400);font-size:15px;font-weight:700">${escapeRoutingText(item.group)}</div>
            </div>
            <div class="grid grid-2">
              <div style="background:rgba(15,23,42,0.3);padding:14px;border-radius:var(--radius-sm)">
                <div style="color:var(--slate-500);font-size:11px;margin-bottom:8px;font-weight:600">🔗 相關概念</div>
                <div style="display:flex;flex-wrap:wrap;gap:6px">
                  ${(item.concepts || []).map(c => `<span class="badge badge-purple">${escapeRoutingText(c)}</span>`).join('')}
                </div>
              </div>
              <div style="background:rgba(15,23,42,0.3);padding:14px;border-radius:var(--radius-sm)">
                <div style="color:var(--slate-500);font-size:11px;margin-bottom:8px;font-weight:600">⚙ 供應鏈</div>
                <div style="font-size:13px;color:var(--slate-300);line-height:1.8">
                  上游：${(item.supply_chain.upstream || []).map(t => escapeRoutingText(displayTicker(t))).join('、') || '無'}<br>
                  中游：${(item.supply_chain.midstream || []).map(t => escapeRoutingText(displayTicker(t))).join('、') || '無'}<br>
                  下游：${(item.supply_chain.downstream || []).map(t => escapeRoutingText(displayTicker(t))).join('、') || '無'}
                </div>
              </div>
            </div>
            ${renderStockListHTML(' 強勢指標股', '', strongStocks)}
            ${renderStockListHTML('📉 弱勢/錯殺股', '📉', weakStocks)}
            ${renderStockListHTML(' 其他關聯標的', '', otherStocks)}
          </div>
        </details>`;
    }).join('');

    resBox.querySelectorAll('[data-screener-ticker]').forEach(link => {
      link.addEventListener('click', () => {
        openWorkspaceKline(link.dataset.screenerTicker);
      });
    });

    btn.disabled = false;
    // Keep retry controls with these results if navigation invalidates the draw.
    resBox.querySelectorAll('[data-retry-graph]').forEach(button => {
      button.addEventListener('click', () => {
        if (resBox.contains(button)) drawScreenerCharts(data, ++workspaceRequests.screener);
      });
    });
    await drawScreenerCharts(data, version);
    return;
  } else {
    resBox.innerHTML = `<div class="card"><div class="card-body" style="color:var(--red-400)">分析發生錯誤：${escapeRoutingText(res.message)}</div></div>`;
  }
  btn.disabled = false;
}

async function drawScreenerCharts(data, version) {
  const charts = await loadECharts();
  if (version !== workspaceRequests.screener) return;
  data.forEach((item, index) => {
    const graphId = 'graph-' + index;
    const chartDom = document.getElementById(graphId);
    if (!chartDom) return;
    if (!charts) {
      chartDom.querySelector('span').textContent = '圖表元件暫缺，請稍後重試。';
      return;
    }
    chartDom.replaceChildren();
    chartDom.style.height = '420px';
    const myChart = charts.init(chartDom, 'dark');
    screenerCharts.push(myChart);
    const nodes = [], links = [], seenNodes = new Set();
    const centerName = item.target.ticker + ' ' + (item.target.name || '');
    nodes.push({ name: centerName, symbolSize: 60, itemStyle: { color: dawnChart.peach, borderColor: dawnChart.text, borderWidth: 2 } });
    seenNodes.add(centerName);

    if (item.supply_chain) {
      (item.supply_chain.upstream || []).forEach(x => {
        if (!seenNodes.has(x)) { nodes.push({ name: x, symbolSize: 44, itemStyle: { color: dawnChart.sky } }); seenNodes.add(x); }
        links.push({ source: x, target: centerName, value: '上游原料' });
      });
      (item.supply_chain.midstream || []).forEach(x => {
        if (!seenNodes.has(x)) { nodes.push({ name: x, symbolSize: 44, itemStyle: { color: dawnChart.lavender } }); seenNodes.add(x); }
        if (x !== centerName) links.push({ source: x, target: centerName, value: '同業中游' });
      });
      (item.supply_chain.downstream || []).forEach(x => {
        if (!seenNodes.has(x)) { nodes.push({ name: x, symbolSize: 44, itemStyle: { color: dawnChart.pink } }); seenNodes.add(x); }
        links.push({ source: centerName, target: x, value: '下游客戶' });
      });
    }
    (item.evaluated_stocks || []).forEach(s => {
      const sName = s.ticker + ' ' + (s.name || '');
      if (!seenNodes.has(sName)) {
        nodes.push({ name: sName, symbolSize: 32, itemStyle: { color: dawnChart.edge } });
        seenNodes.add(sName);
        links.push({ source: centerName, target: sName, value: '產業關聯' });
      }
    });

    myChart.setOption({
      backgroundColor: dawnChart.panel,
      tooltip: { trigger: 'item', renderMode: 'richText', formatter: params => String(params.name ?? ''),
        backgroundColor: dawnChart.panel, borderColor: dawnChart.lavender, textStyle: { color: dawnChart.text } },
      series: [{
        type: 'graph', layout: 'force', roam: true, draggable: true,
        edgeSymbol: ['none', 'arrow'], edgeSymbolSize: [4, 7],
        label: { show: true, position: 'right', color: dawnChart.text, fontSize: 12, textBorderColor: dawnChart.panel, textBorderWidth: 3 },
        force: { repulsion: 450, edgeLength: 120, gravity: 0.1 },
        data: nodes, links: links,
        lineStyle: { color: dawnChart.edge, opacity: 1, width: 1.5, curveness: 0.1 }
      }]
    });
  });
}
