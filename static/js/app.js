/* ============================================================
   WINGO DASHBOARD — Frontend Logic (Big/Small)
   ============================================================ */

const $ = id => document.getElementById(id);

// ---- State ----
let isLoggedIn = false;
let refreshInterval = null;
let countdownInterval = null;
let _countdownVal = 0;

// ---- Helpers ----
function setStatus(msg) { $('status-msg').textContent = msg; }
function fmt(n) { return typeof n === 'number' ? n.toFixed(2) : (n || '0.00'); }
function fmtTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  return d.toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', second:'2-digit'});
}
function showError(elId, msg) {
  const el = $(elId);
  el.textContent = msg;
  el.classList.remove('hidden');
}
function hideError(elId) { $(elId).classList.add('hidden'); }

// ---- Login ----
$('login-form').addEventListener('submit', async e => {
  e.preventDefault();
  hideError('login-error');
  const btn = $('login-btn');
  btn.querySelector('.btn-text').classList.add('hidden');
  btn.querySelector('.spinner').classList.remove('hidden');
  btn.disabled = true;

  const username = $('login-username').value.trim();
  const password = $('login-password').value.trim();

  try {
    const res = await fetch('/api/login', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({username, password})
    });
    const data = await res.json();
    if (data.ok) {
      showDashboard(data.username);
    } else {
      showError('login-error', data.error || 'Login failed');
    }
  } catch (e) {
    showError('login-error', 'Network error — please try again');
  } finally {
    btn.querySelector('.btn-text').classList.remove('hidden');
    btn.querySelector('.spinner').classList.add('hidden');
    btn.disabled = false;
  }
});

$('logout-btn').addEventListener('click', async () => {
  await fetch('/api/logout', {method: 'POST'});
  clearInterval(refreshInterval);
  clearInterval(countdownInterval);
  isLoggedIn = false;
  $('dashboard').classList.add('hidden');
  $('login-screen').classList.remove('hidden');
  setStatus('Logged out');
});

function showDashboard(username) {
  isLoggedIn = true;
  $('login-screen').classList.add('hidden');
  $('dashboard').classList.remove('hidden');
  $('username-display').textContent = username || '';
  loadBalance();
  refreshStatus();
  if (refreshInterval) clearInterval(refreshInterval);
  refreshInterval = setInterval(refreshStatus, 3000);
  if (countdownInterval) clearInterval(countdownInterval);
  countdownInterval = setInterval(() => {
    if (_countdownVal > 0) {
      _countdownVal--;
      renderCountdown(_countdownVal);
    }
  }, 1000);
}

// ---- Balance ----
async function loadBalance() {
  try {
    const res = await fetch('/api/balance');
    const d = await res.json();
    if (d.ok) {
      $('bal-lottery').textContent = fmt(d.lottery);
      $('bal-argame').textContent = fmt(d.argame);
      $('bal-total').textContent = fmt(d.total);
    }
  } catch(e) {}
}
$('refresh-bal-btn').addEventListener('click', () => { loadBalance(); });

// ---- Main Status Refresh ----
async function refreshStatus() {
  try {
    const res = await fetch('/api/status');
    const d = await res.json();
    if (!d.logged_in) {
      clearInterval(refreshInterval);
      $('dashboard').classList.add('hidden');
      $('login-screen').classList.remove('hidden');
      return;
    }

    // Period + countdown
    $('period-display').textContent = d.current_period ? `#${d.current_period}` : '—';
    _countdownVal = d.countdown || 0;
    renderCountdown(_countdownVal);

    // Prediction — from SizeAI engine
    const pred = d.prediction || {};
    const predSize = (pred.size || '').toLowerCase();
    const predEl = $('pred-size');
    if (predSize === 'big') {
      predEl.textContent = '🟢 BIG';
      predEl.className = 'pred-size pred-big';
    } else if (predSize === 'small') {
      predEl.textContent = '🔴 SMALL';
      predEl.className = 'pred-size pred-small';
    } else {
      predEl.textContent = 'Analyzing...';
      predEl.className = 'pred-size pred-waiting';
    }
    const confEl = $('pred-confidence');
    if (pred.confidence) {
      confEl.textContent = `Confidence: ${pred.confidence}%`;
      confEl.className = 'pred-confidence' + (pred.confidence >= 70 ? ' conf-high' : pred.confidence >= 60 ? ' conf-mid' : '');
    } else {
      confEl.textContent = '';
    }
    $('prob-small-bar').textContent = `🔴 Small ${pred.prob_small ?? '—'}%`;
    $('prob-big-bar').textContent   = `🟢 Big ${pred.prob_big   ?? '—'}%`;
    const metaEl = $('pred-meta');
    if (pred.period) {
      const t = pred.time ? new Date(pred.time).toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', second:'2-digit'}) : '';
      metaEl.textContent = `Period #${(pred.period||'').slice(-6)}${t ? ' · ' + t : ''}`;
    } else {
      metaEl.textContent = 'Waiting for first round data...';
    }

    // Prediction stats
    if (d.prediction_stats) updatePredictionStats(d.prediction_stats);

    // Recent results
    renderResults(d.last_results || []);

    // Stats
    updateStats(d.stats || {});

    // Bet history
    renderHistory(d.bets || []);

    // Bot status
    const running = d.bot_running;
    $('bot-status-dot').className = 'status-dot' + (running ? ' running' : '');
    $('bot-status-text').textContent = running ? 'Running' : 'Stopped';
    $('start-autobet-btn').classList.toggle('hidden', running);
    $('stop-autobet-btn').classList.toggle('hidden', !running);

    // Settings
    if (d.settings) {
      if (document.activeElement !== $('set-amount'))
        $('set-amount').value = d.settings.bet_amount || 10;
      $('set-martingale').checked = !!d.settings.martingale_on;
    }

    setStatus(`Last update: ${new Date().toLocaleTimeString()} • Round ${d.current_period || '—'}`);
  } catch(e) {
    setStatus('Connection error — retrying...');
  }
}

// ---- Countdown Ring ----
const RING_CIRC = 326.7;
function renderCountdown(secs) {
  $('countdown-num').textContent = secs;
  const frac = Math.max(0, Math.min(1, secs / 60));
  const offset = RING_CIRC * (1 - frac);
  const ring = $('countdown-ring');
  ring.style.strokeDashoffset = offset;
  ring.style.stroke = secs <= 10 ? 'var(--red)' : secs <= 20 ? 'var(--gold)' : 'var(--green)';
}

// ---- Recent Results ----
function renderResults(results) {
  const row = $('results-row');
  row.innerHTML = '';
  results.forEach(r => {
    const isBig = (r.size || '').toLowerCase() === 'big';
    const dot = document.createElement('div');
    dot.className = `result-dot ${isBig ? 'big' : 'small'}`;
    dot.title = `#${r.period} | ${(r.size || '').toUpperCase()} (${r.number})`;
    dot.textContent = r.number !== undefined && r.number !== '' ? r.number : (isBig ? 'B' : 'S');
    row.appendChild(dot);
  });
}

// ---- Prediction Stats ----
function updatePredictionStats(ps) {
  $('ps-wins').textContent    = ps.wins    || 0;
  $('ps-losses').textContent  = ps.losses  || 0;
  $('ps-total').textContent   = ps.total   || 0;
  $('ps-winrate').textContent = (ps.win_rate || 0).toFixed(1) + '%';
  $('ps-pending').textContent = ps.pending || 0;

  const latest = ps.latest || {};
  $('ps-period').textContent = latest.period ? ('#' + String(latest.period).slice(-6)) : '—';

  const pct = ps.resolved > 0 ? (ps.wins / ps.resolved * 100) : 0;
  $('ps-wr-fill').style.width = pct + '%';
  $('ps-wr-wins-label').textContent  = (ps.wins   || 0) + '✓';
  $('ps-wr-losses-label').textContent = (ps.losses || 0) + '✗';

  const list = $('pred-history-list');
  if (ps.recent && ps.recent.length) {
    list.innerHTML = ps.recent.map(r => {
      const predCat = (r.predicted_category || '').toLowerCase();
      const isBig = predCat === 'big';
      const sizeTag = isBig
        ? `<span class="tag tag-big">🟢 BIG</span>`
        : `<span class="tag tag-small">🔴 SMALL</span>`;
      const wonVal = r.win ?? r.won;
      let resultTag = `<span class="tag tag-pending">⏳</span>`;
      if (wonVal === 1)      resultTag = `<span class="tag tag-win">✅ WIN</span>`;
      else if (wonVal === 0) resultTag = `<span class="tag tag-loss">❌ LOSS</span>`;
      const periodShort = (r.issue || r.period || '').slice(-6);
      const actualCat = r.actual_category || '';
      const actualTag = actualCat
        ? `<span style="color:var(--muted);font-size:.72rem">→${actualCat}</span>` : '';
      return `<div class="pred-row">
        <span style="font-family:monospace;color:var(--muted);font-size:.76rem">#${periodShort}</span>
        ${sizeTag}${actualTag}${resultTag}
      </div>`;
    }).join('');
  } else {
    list.innerHTML = '<div style="color:var(--muted);font-size:.85rem;padding:.5rem 0">No predictions yet — waiting for first round...</div>';
  }
}

// ---- Stats ----
function updateStats(s) {
  $('stat-wins').textContent = s.wins || 0;
  $('stat-losses').textContent = s.losses || 0;
  $('stat-total').textContent = s.total || 0;

  const total = (s.wins || 0) + (s.losses || 0);
  const wr = total > 0 ? ((s.wins / total) * 100).toFixed(1) : '0.0';
  $('stat-winrate').textContent = wr + '%';

  const profit = s.profit || 0;
  const todayP = s.today_profit || 0;
  $('stat-profit').textContent = (profit >= 0 ? '+' : '') + fmt(profit);
  $('stat-profit').className = 'stat-val ' + (profit >= 0 ? 'green' : 'red');
  $('stat-today-profit').textContent = (todayP >= 0 ? '+' : '') + fmt(todayP);
  $('stat-today-profit').className = 'stat-val ' + (todayP >= 0 ? 'green' : 'red');

  const pct = total > 0 ? (s.wins / total * 100) : 0;
  $('winrate-fill').style.width = pct + '%';
  $('wr-wins-label').textContent = (s.wins || 0) + 'W';
  $('wr-losses-label').textContent = (s.losses || 0) + 'L';
}

// ---- History Table ----
function renderHistory(bets) {
  const tbody = $('history-tbody');
  const empty = $('history-empty');
  $('history-count').textContent = bets.length + ' bets';

  if (!bets.length) {
    tbody.innerHTML = '';
    empty.classList.remove('hidden');
    return;
  }
  empty.classList.add('hidden');

  tbody.innerHTML = bets.map(b => {
    const betType = (b.bet_type || '').toLowerCase();
    const isBig = betType === 'big';
    const sizeTag = isBig
      ? `<span class="tag tag-big">🟢 BIG</span>`
      : `<span class="tag tag-small">🔴 SMALL</span>`;
    const winTag = b.win
      ? `<span class="tag tag-win">WIN</span>`
      : `<span class="tag tag-loss">LOSS</span>`;
    const pl = b.win ? `+${fmt(b.amount)}` : `-${fmt(b.amount)}`;
    const plClass = b.win ? 'green' : 'red';
    const periodShort = (b.period || '').slice(-6);
    return `<tr>
      <td style="font-family:monospace;color:var(--muted);font-size:.78rem">#${periodShort}</td>
      <td>${sizeTag}</td>
      <td>${fmt(b.amount)}</td>
      <td>${winTag}</td>
      <td class="${plClass}" style="font-weight:700">${pl}</td>
      <td style="color:var(--muted)">${fmtTime(b.created_at)}</td>
    </tr>`;
  }).join('');
}

// ---- Auto-Bet ----
$('start-autobet-btn').addEventListener('click', async () => {
  const settings = getSettingsFromForm();
  try {
    const res = await fetch('/api/autobet/start', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(settings)
    });
    const d = await res.json();
    if (d.ok) {
      setStatus('Auto-bet started!');
      refreshStatus();
    } else {
      alert(d.error || 'Failed to start auto-bet');
    }
  } catch(e) { alert('Network error'); }
});

$('stop-autobet-btn').addEventListener('click', async () => {
  try {
    await fetch('/api/autobet/stop', {method: 'POST'});
    setStatus('Auto-bet stopped.');
    refreshStatus();
  } catch(e) {}
});

function getSettingsFromForm() {
  return {
    bet_amount: parseFloat($('set-amount').value) || 10,
    martingale_on: $('set-martingale').checked,
    max_loss: parseFloat($('set-maxloss').value) || 0,
    max_win: 0,
  };
}

// ---- Manual Bet ----
async function manualBet(size) {
  const amount = parseFloat($('manual-amount').value) || 10;
  const result = $('manual-result');
  result.className = 'bet-result info';
  result.textContent = `Placing ${size} bet for ${fmt(amount)}...`;
  result.classList.remove('hidden');

  try {
    const res = await fetch('/api/bet', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({size, amount})
    });
    const d = await res.json();
    if (d.ok) {
      result.className = 'bet-result win';
      result.textContent = `✅ Bet placed! Period #${(d.period || '').slice(-6)} | ${size} | ${fmt(amount)} BDT`;
    } else {
      result.className = 'bet-result fail';
      result.textContent = `❌ ${d.error || 'Bet failed'}`;
    }
  } catch(e) {
    result.className = 'bet-result fail';
    result.textContent = 'Network error';
  }
  setTimeout(() => result.classList.add('hidden'), 6000);
}

$('bet-big-btn').addEventListener('click',   () => manualBet('BIG'));
$('bet-small-btn').addEventListener('click', () => manualBet('SMALL'));

// ---- Reset Stats ----
$('reset-stats-btn').addEventListener('click', async () => {
  if (!confirm('Reset all stats and bet history?')) return;
  await fetch('/api/stats/reset', {method: 'POST'});
  refreshStatus();
});

// ---- Browser Screenshot ----
$('screenshot-btn').addEventListener('click', async () => {
  const img = $('screenshot-img');
  const placeholder = $('screenshot-placeholder');
  $('screenshot-btn').textContent = 'Loading...';
  $('screenshot-btn').disabled = true;
  try {
    const res = await fetch('/api/browser/screenshot');
    const d = await res.json();
    if (d.ok) {
      img.src = d.image;
      img.style.display = 'block';
      placeholder.style.display = 'none';
    } else {
      placeholder.textContent = d.error || 'Could not take screenshot';
      placeholder.style.display = 'block';
      img.style.display = 'none';
    }
  } catch(e) {
    placeholder.textContent = 'Network error';
  } finally {
    $('screenshot-btn').textContent = 'Refresh View';
    $('screenshot-btn').disabled = false;
  }
});

// ---- Init ----
(async () => {
  try {
    const res = await fetch('/api/status');
    const d = await res.json();
    if (d.logged_in) {
      showDashboard(d.username);
    }
  } catch(e) {}
})();
