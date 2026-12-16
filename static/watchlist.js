// ============================
// SCREENER
// ============================
function addScreenerTarget() {
  const input = document.getElementById('screener-target-input');
  let val = input.value.trim();
  if (val) {
    val = normalizeTicker(val);
    if (!screenerTargets.includes(val)) { screenerTargets.push(val); renderScreenerTargets(); }
  }
  input.value = '';
}

function importFromPortfolio() {
  if (positions.length === 0) { showToast('投資組合目前是空的！請先新增部位。', 'warning'); return; }
  let added = 0;
  positions.forEach(p => { if (p.code && !screenerTargets.includes(p.code)) { screenerTargets.push(p.code); added++; } });
  if (added > 0) { renderScreenerTargets(); showToast(`已匯入 ${added} 檔標的`, 'success'); }
  else showToast('投資組合內的標的皆已在清單中', 'info');
}

function removeScreenerTarget(idx) { screenerTargets.splice(idx, 1); renderScreenerTargets(); }

function renderScreenerTargets() {
  const list = document.getElementById('screener-target-list');
  list.replaceChildren();
  if (screenerTargets.length === 0) {
    const empty = document.createElement('span');
    empty.style.cssText = 'color:var(--slate-500);font-size:13px;line-height:30px';
    empty.textContent = '尚未設定目標標的...';
    list.appendChild(empty);
    return;
  }
  screenerTargets.forEach((ticker, i) => {
    const chip = document.createElement('div');
    chip.style.cssText = 'background:var(--slate-800);padding:5px 14px;border-radius:var(--radius-full);font-size:13px;font-weight:600;display:flex;align-items:center;gap:8px;color:#fff;border:1px solid var(--slate-700)';
    const label = document.createElement('span');
    label.textContent = displayTicker(ticker);
    const remove = document.createElement('button');
    remove.style.cssText = 'background:var(--slate-700);border:none;color:var(--slate-400);width:20px;height:20px;border-radius:50%;cursor:pointer';
    remove.textContent = '✕';
    remove.addEventListener('click', () => removeScreenerTarget(i));
    chip.append(label, remove);
    list.appendChild(chip);
  });
}
