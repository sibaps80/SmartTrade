const $ = (s, r = document) => r.querySelector(s);
const app = $('#app');
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const fmt = (n, d = 2) => (n == null || isNaN(n)) ? '–' : Number(n).toLocaleString('en-IN', { maximumFractionDigits: d });
async function api(path, method = 'GET', body) {
  const r = await fetch('/api' + path, { method, headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined });
  if (r.status === 401 && !path.startsWith('/auth/')) { location.hash = '#/login'; throw new Error('Session expired'); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || r.statusText);
  return d;
}
let ws, state = { settings: null, me: null, status: null, bars: [], tick: null, log: [], ctx: {}, chart: null, sigs: {}, chartU: null };

/* ---------------- router ---------------- */
async function route() {
  const h = location.hash || '#/dashboard';
  if (ws && h.startsWith('#/login')) { ws.close(); ws = null; }
  if (h.startsWith('#/login')) return loginView();
  try { state.me = await api('/auth/me'); } catch { return (location.hash = '#/login'); }
  state.settings = await api('/settings');
  shell(h);
}
window.addEventListener('hashchange', route);
route();

/* ---------------- login ---------------- */
function loginView() {
  const qerr = decodeURIComponent((location.hash.split('error=')[1] || ''));
  app.innerHTML = `<div class="login">
    <a class="link" href="#/" style="margin:0 0 10px;text-align:left">← Back to home</a>
    <h1>Welcome back</h1><div class="sub">Log in with Dhan</div>
    <div id="oauth">
      <label>Email address</label><input id="email" type="email" placeholder="trader@company.com" autocomplete="email">
      <label>Dhan client ID</label><input id="cid" placeholder="e.g., 1000665876" autocomplete="off">
      <div class="hint">Enter your email and Client ID, then press Login with Dhan. You sign in on Dhan's own page.</div>
      <div class="hint">Dhan powers your login and live market data. Want to place orders through Zerodha instead? Connect it after logging in, from the Settings panel.</div>
      <button class="btn full" id="go">Login with Dhan</button>
      <button class="link" id="tokmode">Use a Dhan access token instead</button>
    </div>
    <div id="tokbox" style="display:none">
      <label>Dhan client ID</label><input id="cid2" autocomplete="off">
      <label>Dhan access token</label><input id="tok" type="password" placeholder="access token from web.dhan.co" autocomplete="off">
      <button class="btn full" id="go2">Login with token</button>
      <button class="link" id="back">Use Dhan login instead</button>
    </div>
    <div class="err" id="err">${esc(qerr)}</div>
    <button class="link" id="demo" style="display:none">Try demo mode (simulated feed, paper only)</button>
  </div>`;
  const fail = e => $('#err').textContent = e.message;
  $('#go').onclick = async () => {
    try { $('#err').textContent = ''; const r = await api('/auth/dhan/start', 'POST', { email: $('#email').value.trim(), client_id: $('#cid').value.trim() }); location.href = r.url; } catch (e) { fail(e); }
  };
  $('#go2').onclick = async () => { try { await api('/auth/dhan', 'POST', { client_id: $('#cid2').value.trim(), access_token: $('#tok').value.trim() }); location.hash = '#/dashboard'; } catch (e) { fail(e); } };
  $('#demo').onclick = async () => { try { await api('/auth/demo', 'POST'); location.hash = '#/dashboard'; } catch (e) { fail(e); } };
  api('/auth/options').then(o => { if (o.demo) $('#demo').style.display = ''; }).catch(() => {});
  $('#tokmode').onclick = () => { $('#oauth').style.display = 'none'; $('#tokbox').style.display = ''; };
  $('#back').onclick = () => { $('#oauth').style.display = ''; $('#tokbox').style.display = 'none'; };
}

/* ---------------- alert sound: a beep when a new signal appears, on any page ---------------- */
const chime = { ctx: null, seen: null, on: localStorage.chime !== 'off' };
function beep(side) {
  if (!chime.on) return;
  try {
    const c = chime.ctx = chime.ctx || new (window.AudioContext || window.webkitAudioContext)();
    if (c.state === 'suspended') c.resume();
    (side === 0 ? [[440, 440], [440, 440]] : [side > 0 ? [660, 880] : [880, 660], [side > 0 ? 880 : 660, side > 0 ? 1100 : 440]]).forEach(([f0, f1], k) => {  // two rising (BUY) or falling (SELL) notes; two flat low notes (side 0) = a warning on a running trade
      const o = c.createOscillator(), v = c.createGain(), t = c.currentTime + k * 0.22;
      o.type = 'sine'; o.frequency.setValueAtTime(f0, t); o.frequency.linearRampToValueAtTime(f1, t + 0.18);
      v.gain.setValueAtTime(0.0001, t); v.gain.exponentialRampToValueAtTime(0.4, t + 0.02); v.gain.exponentialRampToValueAtTime(0.0001, t + 0.2);
      o.connect(v); v.connect(c.destination); o.start(t); o.stop(t + 0.22);
    });
  } catch { /* no audio available */ }
}
document.addEventListener('click', () => { if (chime.on && !chime.ctx) { chime.ctx = new (window.AudioContext || window.webkitAudioContext)(); } }, { once: true });  // browsers allow sound only after a click
async function pollChime() {
  if (!$('#snd')) return;   // not logged in / login page
  const sigs = await api('/signals'), now = [];
  for (const [u, v] of Object.entries(sigs)) for (const x of v.signals) now.push([`${u}:${x.t}`, x, u]);
  if (chime.seen) {
    const fresh = now.filter(([k]) => !chime.seen.has(k));
    if (fresh.length) { beep(fresh[fresh.length - 1][1].side); const [, x, u] = fresh[fresh.length - 1]; chime.last = `${u} ${x.side > 0 ? 'BUY' : 'SELL'} ${x.setup}`; if ($('#snd')) $('#snd').title = 'Last alert: ' + chime.last; }
  }
  chime.seen = new Set(now.map(a => a[0]));
  const warns = now.flatMap(([, x, u]) => (x.warn || []).map((w, k) => w.why.startsWith('opposite') ? `${u}:${x.t}:w${k}` : null).filter(Boolean));  // an opposite reversal setup on a running trade
  if (chime.seenW && warns.some(k => !chime.seenW.has(k))) beep(0);
  chime.seenW = new Set(warns);
}
setInterval(() => { if (!document.hidden) pollChime().catch(() => {}); }, 10000);

/* ---------------- shell ---------------- */
function shell(h) {
  const tab = h.startsWith('#/backtest') ? 'backtest' : h.startsWith('#/settings') ? 'settings' : h.startsWith('#/news') ? 'news' : h.startsWith('#/scanner') ? 'scanner' : 'dashboard';
  const paper = state.settings.paper;
  app.innerHTML = `<nav><b>Smart Trader</b>
    <a href="#/dashboard" class="${tab === 'dashboard' ? 'on' : ''}">Orderflow</a>
    <a href="#/news" class="${tab === 'news' ? 'on' : ''}">News</a>
    <a href="#/scanner" class="${tab === 'scanner' ? 'on' : ''}">Scanner</a>
    <a href="#/backtest" class="${tab === 'backtest' ? 'on' : ''}">Backtest</a>
    <a href="#/settings" class="${tab === 'settings' ? 'on' : ''}">Settings</a><span class="sp"></span>
    <span class="pill ${paper ? 'paper' : 'live'}">${paper ? 'PAPER' : 'LIVE'}</span>
    <a id="snd" title="Beep when a new signal appears"></a><a id="out">Log out</a></nav><main id="main"></main>`;
  const sndLabel = () => { $('#snd').textContent = chime.on ? '🔔 Sound on' : '🔕 Sound off'; };
  sndLabel(); $('#snd').onclick = () => { chime.on = !chime.on; localStorage.chime = chime.on ? 'on' : 'off'; sndLabel(); if (chime.on) beep(1); };
  $('#out').onclick = async () => { await api('/auth/logout', 'POST'); location.hash = '#/login'; };
  ({ dashboard: historyView, backtest, settings: settingsView, news: newsView, scanner: scannerView })[tab]();
}

/* ---------------- news: collected from RSS feeds, tagged and scored by rules (no model yet) ---------------- */
let newsTimer;
async function newsView() {
  $('#main').innerHTML = `<div class="card" style="margin-bottom:16px"><div class="row">
    <div><label>Market</label><select id="nu"><option value="">All</option>${['NIFTY', 'BANKNIFTY', 'CRUDEOIL', 'NATURALGAS'].map(u => `<option>${u}</option>`).join('')}</select></div>
    <div><label>Priority</label><select id="ns"><option value="0">All</option><option value="40">Medium and above</option><option value="60">High and above</option><option value="80">Critical only</option></select></div>
    <div><label>Last</label><select id="nh"><option value="6">6 hours</option><option value="24" selected>24 hours</option><option value="72">3 days</option></select></div></div>
    <div class="hint">One row per event: when several publishers report the same thing they are grouped, and the priority score rises. The score says how much attention the news deserves, not which way the market will move. Updated every 30 seconds.</div>
    <div class="err" id="nerr"></div><div id="nlist" style="overflow:auto"></div></div>
  <div class="card"><h3>Feeds</h3><div id="nfeeds" class="hint" style="overflow:auto">…</div></div>`;
  if (localStorage.newsU) { $('#nu').value = localStorage.newsU; localStorage.removeItem('newsU'); }
  const band = { Critical: 'sell', High: 'sell', Medium: '', Low: 'hint' };
  const load = async () => {
    if (!$('#nlist')) return clearInterval(newsTimer);
    try {
      const list = await api(`/news?instrument=${$('#nu').value}&min_score=${$('#ns').value}&hours=${$('#nh').value}&limit=150`);
      $('#nerr').textContent = '';
      $('#nlist').innerHTML = list.length ? `<table><tr><th>Time</th><th>Priority</th><th>Markets</th><th>Event</th><th>Headline</th><th>Publisher</th></tr>${list.map(x =>
        `<tr><td>${x.undated ? '<span class="hint" title="the feed gave no time: shown at the time we fetched it">~</span>' : ''}${istTime(x.t)}</td>
        <td class="${band[x.band]}"><b>${x.band}</b> <span class="hint">${x.score}</span></td><td>${x.instruments.join(' · ')}</td><td>${esc(x.event_type.replace(/_/g, ' ').toLowerCase())}</td>
        <td><a href="${esc(x.url)}" target="_blank" rel="noopener noreferrer">${esc(x.title)}</a></td>
        <td>${esc(x.publisher)}${x.publishers > 1 ? ` <span class="buy" title="reported by ${x.publishers} publishers">+${x.publishers - 1}</span>` : ''}</td></tr>`).join('')}</table>` : '<div class="hint">Nothing in this period.</div>';
    } catch (e) { $('#nerr').textContent = e.message; }
    try {
      const f = await api('/news/feeds');
      $('#nfeeds').innerHTML = `<table><tr><th>Feed</th><th>State</th><th>Last success</th><th>Items in feed</th><th>New since restart</th><th></th></tr>${f.map(x =>
        `<tr><td>${esc(x.name)} <span class="hint">${esc(x.id)}</span></td><td class="${x.status === 'ok' ? 'buy' : x.status ? 'sell' : 'hint'}">${esc(x.status || 'waiting')}</td>
        <td>${x.last_success ? new Date(x.last_success * 1000).toLocaleTimeString('en-IN', { hour12: false, timeZone: 'Asia/Kolkata' }) : '–'}</td><td>${x.items ?? '–'}</td><td>${x.new_total ?? 0}</td><td class="sell">${esc(x.error || '')}</td></tr>`).join('')}</table>`;
    } catch { /* shown on the next refresh */ }
  };
  $('#nu').onchange = $('#ns').onchange = $('#nh').onchange = load;
  clearInterval(newsTimer); newsTimer = setInterval(load, 30000);
  load();
}

/* ---------------- scanner: F&O stocks whose daily RSI moves up from low, and the entries so far ---------------- */
let scanTimer;
const KAVACH = ' <span class="pill paper" title="KAVACH gave BULLISH on the same candle">KAVACH</span>';
const MY_STOCKS = ['BAJFINANCE', 'HDFCBANK', 'MARUTI', 'TITAN', 'TRENT'];
async function scannerView() {
  $('#main').innerHTML = `<div class="card"><div class="row">
    <div><label>Show</label><select id="sst"><option value="ENTRY">New entries</option><option value="EARLY">Early</option><option value="WATCH">Watch</option><option value="HOLD">Hold</option><option value="">All stocks</option></select></div>
    <div><label>Stocks</label><select id="sgrp"><option value="">All F&amp;O</option><option value="my">My stocks</option></select></div>
    <div><label>Find</label><input id="sq" placeholder="all"></div>
    <div><label>&nbsp;</label><button class="btn sm" id="srun">Scan now</button></div></div>
    <div class="hint">Daily candles, buy side. <b>ENTRY</b>: RSI 9 is above Price (EMA 3 of RSI) and Price above Strength (WMA 21 of RSI); RSI and Price are above 50, Strength is below 50 but rising; the gap is widening and the angle between RSI and Strength is at least 30°. Only the first such candle counts. <b>EARLY</b>: the same, but Price is not above 50 yet; more than half of these never become an ENTRY. <b>HOLD</b>: RSI has stayed above 50 since an entry, or all three are above 50. <b>WATCH</b>: Price is above Strength and Strength is below 50, but no signal on this candle. <b>KAVACH</b> marks an ENTRY where KAVACH also gave BULLISH on the same candle; it is information only. Degrees use a fixed scale, so they will not match every chart zoom. Scans run by themselves at 15:42 and 09:05. In the 2016–2026 test on all F&amp;O stocks these entries did no better than buying any stock on the same day.</div>
    <div class="err" id="scerr"></div><div class="hint" id="sinfo"></div><div id="slist" style="overflow:auto;max-height:560px"></div></div>
    <div class="card" style="margin-top:16px"><h3>Paper trades</h3><div class="hint" id="spinfo"></div><div id="spsum" style="overflow:auto;margin:10px 0 18px"></div><div id="spaper" style="overflow:auto;max-height:560px"></div></div>
    <div class="card" style="margin-top:16px"><h3>Signal history</h3><div class="hint" id="shinfo"></div><div id="shist" style="overflow:auto;max-height:560px"></div></div>`;
  $('#sst').value = localStorage.scanShow ?? 'ENTRY';
  $('#sgrp').value = localStorage.scanGroup || '';
  let r = null, hist = [], trades = [], histOf = null;
  const when = t => new Date(t * 1000).toLocaleString('en-IN', { day: '2-digit', month: 'short', timeZone: 'Asia/Kolkata' });
  const draw = () => {
    const show = $('#sst').value, q = $('#sq').value.trim().toUpperCase(), busy = r && !r.finished, rows = r?.rows || [];
    const mine = x => x.symbol.includes(q) && ($('#sgrp').value !== 'my' || MY_STOCKS.includes(x.symbol));
    $('#srun').disabled = !!busy;
    $('#srun').textContent = busy ? 'Scanning…' : 'Scan now';
    $('#scerr').textContent = r?.error || '';
    const fresh = x => !['ENTRY', 'EARLY'].includes(x.status) || x.t === r.candle, n = s => rows.filter(x => x.status === s && fresh(x)).length;
    $('#sinfo').innerHTML = (busy ? `Scanning… ${r.done} of ${r.total || '?'} stocks. ` : '') + (!rows.length ? (busy ? '' : 'Not scanned yet.') :
      `Candle ${when(r.candle)} · scanned ${when(r.scanned)}, ${istTime(r.scanned)} · ${n('ENTRY')} new entries, ${n('EARLY')} early, ${n('WATCH')} watch, ${n('HOLD')} hold, ${rows.length} stocks${r.provisional ? ' · <span class="sell">today\'s close is the last trade, not the official close: the 09:05 scan next trading day confirms it</span>' : ''}${r.failed.length ? ` · <span class="sell" title="${esc(r.failed.join(', '))}">${r.failed.length} stocks without data</span>` : ''}`);
    const order = { ENTRY: 0, EARLY: 1, WATCH: 2, HOLD: 3, NONE: 4 }, color = { ENTRY: 'buy', HOLD: 'buy' };
    const list = rows.filter(x => (!show || (x.status === show && fresh(x))) && mine(x)).sort((a, b) => order[a.status] - order[b.status] || (b.since || 0) - (a.since || 0) || a.symbol.localeCompare(b.symbol));
    $('#slist').innerHTML = list.length ? `<table><tr><th>Stock</th><th>Status</th><th>Since</th><th>Close then</th><th>Close</th><th>RSI</th><th>Price</th><th>Strength</th><th>Angle</th></tr>${list.map(x =>
      `<tr><td>${esc(x.symbol)}${x.t < r.candle ? ` <span class="hint">(last candle ${when(x.t)})</span>` : ''}</td><td class="${color[x.status] || ''}"><b>${x.status === 'NONE' ? '–' : x.status}</b>${x.kavach ? KAVACH : ''}</td><td>${x.since ? when(x.since) : '–'}</td><td>${fmt(x.since_close)}</td><td>${fmt(x.close)}</td><td>${fmt(x.rsi, 1)}</td><td>${fmt(x.price, 1)}</td><td>${fmt(x.strength, 1)}</td><td>${x.angle == null ? '–' : fmt(x.angle, 0) + '°'}</td></tr>`).join('')}</table>` : rows.length ? '<div class="hint">No stock matches.</div>' : '';
    const now = Object.fromEntries(rows.map(x => [x.symbol, x])), past = hist.filter(mine);
    $('#shinfo').textContent = past.length ? `${past.length} signals in the last 60 days. Move: from the close on the signal day to the latest scanned close, before costs. It is not the result of a trade.` : 'No signals recorded yet.';
    $('#shist').innerHTML = past.length ? `<table><tr><th>Stock</th><th>Signal</th><th>Candle</th><th>Close then</th><th>Latest close</th><th>Move</th><th>RSI above 50</th></tr>${past.map(e => {
      const c = now[e.symbol], m = c ? (c.close / e.close - 1) * 100 : null;
      return `<tr><td>${esc(e.symbol)}</td><td>${e.kind}${e.kavach ? KAVACH : ''}</td><td>${when(e.t)}${e.provisional ? ' <span class="sell" title="based on the last trade, not the official close">?</span>' : ''}</td><td>${fmt(e.close)}</td><td>${fmt(c?.close)}</td><td class="${m > 0 ? 'buy' : m < 0 ? 'sell' : ''}">${m == null ? '–' : fmt(m) + '%'}</td><td>${!c ? '–' : c.above && e.t >= c.above ? 'still on' : 'ended'}</td></tr>`; }).join('')}</table>` : '';
  };
  const drawPaper = () => {
    const q = $('#sq').value.trim().toUpperCase(), list = trades.filter(x => x.symbol.includes(q) && ($('#sgrp').value !== 'my' || MY_STOCKS.includes(x.symbol)));
    const rs = v => `${v < 0 ? '−' : '+'}₹${fmt(Math.abs(v), 0)}`, tone = v => v > 0 ? 'buy' : v < 0 ? 'sell' : '', sum = a => a.reduce((n, x) => n + x.pct, 0);
    $('#spinfo').textContent = 'Every ENTRY and EARLY signal from 1 Jan 2027: bought at the next open, stop at the low of the candle before the signal, sold after 40 trading days at the latest, 0.35% costs taken off. Each signal and target is followed on its own. Rupees are for ₹20,000 a trade.';
    $('#spsum').innerHTML = `<table><tr><th>Signal</th><th>Target</th><th>To buy</th><th>Open</th><th>Open so far</th><th>Closed</th><th>Target hit</th><th>Stopped</th><th>40 days</th><th>Average net</th><th>Closed total</th></tr>${[['ENTRY', 5], ['ENTRY', 10], ['EARLY', 5], ['EARLY', 10]].map(([k, g]) => {
      const t = list.filter(x => x.kind === k && x.goal === g), done = t.filter(x => x.exit_t), open = t.filter(x => x.state === 'OPEN'), n = s => t.filter(x => x.state === s).length;
      return `<tr><td><b>${k}</b></td><td>${g}%</td><td>${n('WAIT')}</td><td>${open.length}</td><td class="${tone(sum(open))}">${open.length ? rs(sum(open) * 200) : '–'}</td><td>${done.length}</td><td>${n('TARGET')}</td><td>${n('STOP')}</td><td>${n('TIME')}</td><td class="${tone(sum(done))}">${done.length ? fmt(sum(done) / done.length) + '%' : '–'}</td><td class="${tone(sum(done))}">${done.length ? rs(sum(done) * 200) : '–'}</td></tr>`; }).join('')}</table>`;
    const label = { WAIT: 'BUY NEXT OPEN', OPEN: 'OPEN', TARGET: 'TARGET', STOP: 'STOP', TIME: '40 DAYS' };
    list.sort((a, b) => b.t - a.t || a.symbol.localeCompare(b.symbol) || a.goal - b.goal);
    $('#spaper').innerHTML = list.length ? `<table><tr><th>Stock</th><th>Signal</th><th>Candle</th><th>Target</th><th>Status</th><th>Bought</th><th>Price</th><th>Target price</th><th>Stop</th><th>Sold</th><th>Price</th><th>Days</th><th>Net</th></tr>${list.map(x =>
      `<tr><td>${esc(x.symbol)}</td><td>${x.kind}${x.kavach ? KAVACH : ''}</td><td>${when(x.t)}</td><td>${x.goal}%</td><td class="${{ TARGET: 'buy', STOP: 'sell' }[x.state] || ''}"><b>${label[x.state]}</b>${x.exit_t && !x.final ? ' <span class="sell" title="from today\'s candle before the official one: may still change">?</span>' : ''}</td><td>${x.buy_t ? when(x.buy_t) : '–'}</td><td>${fmt(x.buy)}</td><td>${x.buy ? fmt(x.buy * (1 + x.goal / 100)) : '–'}</td><td>${fmt(x.stop)}</td><td>${x.exit_t ? when(x.exit_t) : '–'}</td><td>${fmt(x.exit ?? x.last)}</td><td>${x.days || '–'}</td><td class="${tone(x.pct)}">${x.pct == null ? '–' : fmt(x.pct) + '%'}</td></tr>`).join('')}</table>` : '<div class="hint">No trades yet.</div>';
  };
  const load = async () => {
    clearTimeout(scanTimer);
    if (!$('#slist')) return;
    try {
      const x = await api('/scanner'), of = x?.finished;
      const h = of !== histOf && (!x || of) ? await Promise.all([api('/scanner/history'), api('/scanner/trades')]) : null;
      if (!$('#slist')) return;
      r = x;
      if (h) { [hist, trades] = h; histOf = of; }
      draw(); drawPaper();
    } catch (e) { if ($('#scerr')) $('#scerr').textContent = e.message; }
    clearTimeout(scanTimer);
    scanTimer = setTimeout(load, r && !r.finished ? 2000 : 30000);
  };
  $('#sst').onchange = () => { localStorage.scanShow = $('#sst').value; draw(); };
  $('#sgrp').onchange = () => { localStorage.scanGroup = $('#sgrp').value; draw(); drawPaper(); };
  $('#sq').oninput = () => { draw(); drawPaper(); };
  $('#srun').onclick = async () => { try { await api('/scanner', 'POST'); load(); } catch (e) { $('#scerr').textContent = e.message; } };
  load();
}

/* ---------------- settings: engine, strategy settings, order log ---------------- */
async function settingsView() {
  const s = state.settings, of = s.of, m = $('#main');
  m.innerHTML = `<div class="grid g3" style="align-items:start">
      <div class="card"><h3>Engine</h3>
    <div class="row"><button class="btn sm" id="start" style="display:none">Start</button><button class="btn sm sec" id="stop">Stop</button><button class="btn sm red" id="flat">Flatten</button><button class="btn sm sec" id="verify">Verify data</button></div>
    <div class="hint" id="eng"></div><div id="ver" style="overflow:auto;max-height:260px"></div></div>
  <div class="card"><h3>Settings</h3>
    <div class="row"><div><label>Underlying</label><select id="u"><option>NIFTY</option><option>BANKNIFTY</option><option>CRUDEOIL</option></select></div>
    <div><label>Contract</label><select id="inst"><option value="">load…</option></select></div></div>
    <div class="row"><div><label>Timeframe</label><select id="tf">${[60, 180, 300, 900].map(v => `<option value="${v}" ${s.timeframe_sec == v ? 'selected' : ''}>${v / 60}m</option>`)}</select></div>
    <div><label>Lots</label><input id="lots" type="number" min="1" value="${s.lots}"></div>
    <div><label>Max daily loss ₹</label><input id="mdl" type="number" value="${s.max_daily_loss}"></div></div>
    <div class="row"><div><label>Stack n</label><input id="stack" type="number" value="${of.stack}"></div>
    <div><label>Imb ratio</label><input id="ratio" type="number" step="0.5" value="${of.imb_ratio}"></div>
    <div><label>Row size (pts)</label><input id="row" type="number" min="0.05" step="1" value="${s.row_size}"></div>
    <div><label>ADX min</label><input id="adxm" type="number" value="${of.adx_min}"></div></div>
    <div class="row"><div><label>Mode</label><select id="paper"><option value="1" ${s.paper ? 'selected' : ''}>Paper (default)</option><option value="0" ${!s.paper ? 'selected' : ''}>LIVE orders</option></select></div>
    <div><label>Order broker</label><select id="brk"><option value="dhan" ${s.broker == 'dhan' ? 'selected' : ''}>Dhan</option><option value="zerodha" ${s.broker == 'zerodha' ? 'selected' : ''}>Zerodha Kite</option></select></div></div>
    <div class="row" style="margin-top:12px"><button class="btn sm" id="save">Save</button><button class="btn sm sec" id="kite">Connect Kite</button></div>
    <div id="kitebox"></div><div class="err" id="serr"></div></div>
  <div class="card"><h3>Signals &amp; orders</h3><div class="log mono" id="log"></div></div>
  </div>
  <div class="card" style="margin-top:16px" id="optcard"><h3>Option trades on signals</h3>
    <div class="hint">When an alert signal appears, buy the at-the-money option (BUY signal → call, SELL signal → put) with a limit order a few rupees under its last price. When the index trade ends (target, stop, trail or time exit) the option is sold, or the unfilled order is cancelled. Once the option is in profit by the amount below, its stop moves to the buy price. Each market is off, paper (simulated at the option's market price) or LIVE (real orders with real money).</div>
    <table style="max-width:560px"><tr><th style="text-align:left">Market</th><th>Mode</th><th>Lots</th></tr>${['NIFTY', 'BANKNIFTY', 'SENSEX', 'CRUDEOIL'].map(u => { const m = s.options.markets[u] || { mode: 'off', lots: 1 }; return `<tr><td style="text-align:left"><b>${u}</b></td><td><select data-om="${u}">${[['off', 'Off'], ['paper', 'Paper'], ['live', 'LIVE orders']].map(([v, l]) => `<option value="${v}" ${m.mode === v ? 'selected' : ''}>${l}</option>`).join('')}</select></td><td><input data-ol="${u}" type="number" min="1" max="${s.options.max_lots}" value="${m.lots}" style="width:70px"></td></tr>`; }).join('')}</table>
    <div class="row"><div><label>Limit order below last price (₹)</label><input id="ooff" type="number" min="0" step="0.5" value="${s.options.offset}"></div>
    <div><label>Move stop to cost at profit of (₹)</label><input id="olock" type="number" min="1" step="100" value="${s.options.lock_profit}"></div></div>
    <div class="row" style="margin-top:12px"><button class="btn sm" id="osave">Save option settings</button></div><div class="err" id="oerr"></div></div>`;
  $('#osave').onclick = saveOptions;
  $('#u').value = s.underlying;
  loadInstruments();
  $('#u').onchange = () => { s.underlying = $('#u').value; $('#row').value = { NIFTY: 10, BANKNIFTY: 10, CRUDEOIL: 2 }[s.underlying]; loadInstruments(); };
  $('#save').onclick = saveSettings;
  $('#start').onclick = () => act('/engine/start');
  $('#stop').onclick = () => act('/engine/stop');
  $('#flat').onclick = () => act('/engine/flatten');
  $('#kite').onclick = kiteBox;
  $('#verify').onclick = verifyData;
  const st = await api('/engine/status');
  if (st.bars) { state.bars = st.bars; state.log = st.log || []; }
  renderStatus({ ticks: 0, ...st });
  connectWs(); renderLog();
}

async function saveOptions() {
  const body = { offset: +$('#ooff').value, lock_profit: +$('#olock').value, markets: {} };
  document.querySelectorAll('[data-om]').forEach(el => { body.markets[el.dataset.om] = { mode: el.value, lots: +document.querySelector(`[data-ol="${el.dataset.om}"]`).value }; });
  const live = Object.entries(body.markets).filter(([u, m]) => m.mode === 'live' && state.settings.options.markets[u].mode !== 'live').map(([u]) => u);
  if (live.length) {
    if (prompt(`This enables REAL option orders with real money for ${live.join(', ')}. Type LIVE to confirm.`) !== 'LIVE') return;
    body.confirm_live = 'LIVE';
  }
  try { state.settings.options = await api('/options/settings', 'PUT', body); $('#oerr').textContent = ''; $('#oerr').className = 'hint'; $('#oerr').textContent = 'Saved.'; } catch (e) { $('#oerr').className = 'err'; $('#oerr').textContent = e.message; }
}

async function verifyData() {
  const el = $('#ver'); el.textContent = 'Comparing with Dhan candles…';
  try {
    const r = await api('/engine/verify'), s = r.summary;
    const head = s.bars ? `<div class="hint"><b>${s.bars} full bars</b> · median volume captured ${s.median_vol_pct}% · within 5 ticks: high ${s.high_within_5_ticks_pct}%, low ${s.low_within_5_ticks_pct}%, close ${s.close_within_5_ticks_pct}%</div>` : '<div class="hint">No complete bars to compare yet.</div>';
    el.innerHTML = head + `<table><tr><th>Bar</th><th>Ours</th><th>Dhan</th><th>Vol %</th><th>ΔH</th><th>ΔL</th><th>ΔC</th></tr>${r.rows.map(x => `<tr><td>${new Date(x.t * 1000).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', timeZone: 'Asia/Kolkata' })}${x.partial ? ' *' : ''}</td><td>${fmt(x.vol, 0)}</td><td>${fmt(x.official_vol, 0)}</td><td>${x.vol_pct ?? '–'}</td><td>${x.d_high}</td><td>${x.d_low}</td><td>${x.d_close}</td></tr>`).join('')}</table>`;
  } catch (e) { el.innerHTML = `<div class="err">${esc(e.message)}</div>`; }
}

async function act(p) { try { $('#serr').textContent = ''; renderStatus({ ticks: 0, ...await api(p, 'POST') }); } catch (e) { $('#serr').textContent = e.message; } }
function renderStatus(st) {
  state.status = st;
  const e = $('#eng'); if (!e) return;
  // Start is only needed in demo, in LIVE mode (never automatic) or after pressing Stop today
  $('#start').style.display = !st.running && (state.me.demo || !st.paper || st.stopped_today) ? '' : 'none';
  if (!st.running) { e.textContent = !st.paper ? 'Stopped · LIVE mode never starts by itself: press Start' : st.stopped_today ? 'Stopped by you for today · press Start to resume' : state.me.demo ? 'Stopped · press Start' : 'Starts by itself in trading hours once you are logged in with Dhan'; return; }
  const feed = Object.entries(st.feed || {}).map(([n, f]) => `<div class="${f.state === 'error' ? 'sell' : ''}">${n} feed: ${esc(f.state)}${f.detail ? ' · ' + esc(f.detail) : ''}</div>`).join('');
  e.innerHTML = `Running · ${st.simulated ? 'simulated feed' : 'Dhan live feed'} · orders → ${st.paper ? 'paper' : esc(st.broker)}<div>ticks received: <b id="ticks">${st.ticks || 0}</b></div>${feed}`;
}

async function loadInstruments() {
  const sel = $('#inst'); if (!sel) return;
  if (state.me.demo) { sel.innerHTML = '<option>Simulated</option>'; return; }
  try {
    const list = await api('/instruments/' + $('#u').value);
    state.insts = list;
    sel.innerHTML = list.map(i => `<option value="${i.dhan_security_id}">${esc(i.symbol)} (${i.expiry})</option>`).join('');
    const cur = list.find(i => i.dhan_security_id == state.settings.inst.dhan_security_id) || list[0];
    if (cur) sel.value = cur.dhan_security_id;
  } catch (e) { sel.innerHTML = '<option value="">unavailable</option>'; $('#serr').textContent = e.message; }
}

async function saveSettings() {
  const body = {
    underlying: $('#u').value, timeframe_sec: +$('#tf').value, lots: +$('#lots').value, max_daily_loss: +$('#mdl').value,
    row_size: +$('#row').value, broker: $('#brk').value, paper: $('#paper').value === '1',
    of: { ...state.settings.of, stack: +$('#stack').value, imb_ratio: +$('#ratio').value, adx_min: +$('#adxm').value },
  };
  const i = (state.insts || []).find(x => x.dhan_security_id == $('#inst').value);
  if (i) Object.assign(body, { lot_size: i.lot_size, multiplier: i.multiplier, tick: i.tick, inst: { instrument: i.instrument_name, dhan_security_id: i.dhan_security_id, dhan_segment: i.dhan_segment, kite_symbol: i.kite_symbol, kite_exchange: i.kite_exchange } });
  if (!body.paper) {
    if (prompt('This enables REAL orders with real money. Type LIVE to confirm.') !== 'LIVE') return;
    body.confirm_live = 'LIVE';
  }
  try { state.settings = await api('/settings', 'PUT', body); $('#serr').textContent = ''; shell(location.hash); } catch (e) { $('#serr').textContent = e.message; }
}

function kiteBox() {
  $('#kitebox').innerHTML = `<label>Kite API key</label><input id="kk"><label>API secret</label><input id="ks" type="password">
    <div class="row" style="margin-top:10px"><button class="btn sm sec" id="kopen">1. Open Kite login</button></div>
    <label>request_token (from redirect URL)</label><input id="krt"><div class="row" style="margin-top:10px"><button class="btn sm" id="kgo">2. Connect</button></div>`;
  $('#kopen').onclick = async () => { try { const r = await api('/auth/kite/login-url', 'POST', { api_key: $('#kk').value.trim(), api_secret: $('#ks').value.trim() }); window.open(r.url, '_blank'); } catch (e) { $('#serr').textContent = e.message; } };
  $('#kgo').onclick = async () => { try { await api('/auth/kite/session', 'POST', { api_key: $('#kk').value.trim(), api_secret: $('#ks').value.trim(), request_token: $('#krt').value.trim() }); $('#kitebox').innerHTML = '<div class="hint buy">Kite connected for this session.</div>'; } catch (e) { $('#serr').textContent = e.message; } };
}

function connectWs() {
  if (ws && ws.readyState <= 1) return;
  ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws/live');
  ws.onmessage = e => {
    const m = JSON.parse(e.data);
    if (m.type === 'tick') { if ($('#ticks')) $('#ticks').textContent = ++state.status.ticks; }
    else if (m.type === 'feed') renderStatus({ ...state.status, feed: m.feed, ticks: m.ticks });
    else if (m.type === 'event') { state.log.push(m); state.log = state.log.slice(-60); renderLog(); }
  };
  ws.onclose = () => { ws = null; if (location.hash.startsWith('#/settings')) setTimeout(connectWs, 2000); };
}

function renderLog() {
  const l = $('#log'); if (!l) return;
  l.innerHTML = state.log.slice().reverse().map(e => {
    const time = new Date(e.ts * 1000).toLocaleTimeString();
    const side = e.side != null ? (e.side > 0 ? 'buy' : 'sell') : (e.pnl != null ? (e.pnl >= 0 ? 'buy' : 'sell') : '');
    return `<div><span class="${side}"><b>${esc(e.kind)}</b></span> ${esc(e.reason || e.error || '')} ${e.price ? '@ ' + fmt(e.price) : ''} ${e.pnl != null ? '· pnl ' + fmt(e.pnl, 0) : ''} <span style="color:#99a">${state.me.demo ? '' : time}</span></div>`;
  }).join('');
}

/* Volume profile of the given bars. POC = busiest row; value area = 70% of volume grown outward from the POC.
   VAL / VAH are the bottom / top edges of that area; POC is the lower edge of its row, like the footprint. */
function volumeProfile(bars, step) {
  const rows = new Map();
  for (const b of bars) for (const [p, [sv, bv]] of Object.entries(b.levels)) {
    const k = Math.floor(+p / step + 1e-6);
    rows.set(k, (rows.get(k) || 0) + sv + bv);
  }
  if (!rows.size) return null;
  let poc, max = 0, total = 0;
  for (const [k, v] of rows) { total += v; if (v > max) { max = v; poc = k; } }
  const first = Math.min(...rows.keys()), last = Math.max(...rows.keys());
  let lo = poc, hi = poc, inside = max;
  while (inside < total * 0.7 && (lo > first || hi < last)) {
    const up = hi < last ? rows.get(hi + 1) || 0 : -1, down = lo > first ? rows.get(lo - 1) || 0 : -1;
    if (up >= down) { hi++; inside += up; } else { lo--; inside += down; }
  }
  return { rows, max, lo, hi, pocK: poc, poc: poc * step, val: lo * step, vah: (hi + 1) * step };
}
/* two cells: the rule verdict (decides) and the model's answer (comparison only) */
const aiCell = (a, side) => {
  if (!a) return '<td class="hint">–</td><td class="hint">–</td>';
  const ok = a.verdict === 'confirm', expected = ok ? (side > 0 ? 'BUY' : 'SELL') : 'HOLD';
  return `<td title="Decided by the measured rules, not by the model"><b class="${ok ? 'buy' : 'sell'}">${ok ? '✔ confirm' : '✖ reject'}</b> <span class="hint">${esc(a.reasoning)}</span></td>`
    + `<td title="${esc(a.model)} · ${a.ms} ms · for comparison only, never used for trading">${esc(a.model_action)} ${a.model_action === expected ? '<span class="hint">✓ follows rules</span>' : `<span class="sell">⚠ rules require ${expected}</span>`}${a.note ? `<br><span class="hint">${esc(a.note)}</span>` : ''}</td>`;
};
const ptMark = (hit, pt) => hit ? '<b class="buy">✓</b>' : pt.stopped ? '<b class="sell">✗</b>' : '<span class="hint">…</span>';
const ptCell = x => x.pt ? `<td title="Point targets from the entry. ✓ reached before the strategy stop, ✗ stopped first, … still open">T1 ${fmt(x.pt.t1)} ${ptMark(x.pt.hit1, x.pt)}${x.pt.t2 ? `<br>T2 ${fmt(x.pt.t2)} ${ptMark(x.pt.hit2, x.pt)}` : ''}</td>` : `<td>${fmt(x.target)}</td>`;
const signalRows = list => `<table><tr><th>Time</th>${list[0]?.u ? '<th>Market</th>' : ''}<th>Signal</th><th>Setup</th><th>Entry</th><th>Stop</th><th>Target</th><th>Result</th><th>Rule verdict</th><th>AI answer</th></tr>${list.slice().reverse().map(x =>
  `<tr><td>${new Date(x.t * 1000).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Kolkata' })}</td>${x.u ? `<td>${x.u}</td>` : ''}<td class="${x.side > 0 ? 'buy' : 'sell'}"><b>${x.side > 0 ? 'BUY' : 'SELL'}</b></td><td>${x.setup}${x.kavach == null ? '' : `<br><span class="${x.kavach ? 'hint' : 'sell'}" title="KAVACH trend at the signal candle. Information only: it does not block or place a trade.">KAVACH ${x.kavach ? 'agrees' : 'against'}</span>`}</td><td>${fmt(x.entry)}</td><td${x.stop0 != null && x.stop !== x.stop0 ? ` title="Started at ${fmt(x.stop0)}"` : ''}>${fmt(x.stop)}${x.stop0 != null && x.stop !== x.stop0 ? ' <span class="hint">trailing</span>' : ''}</td>${ptCell(x)}<td class="${x.r >= 0 ? 'buy' : 'sell'}">${x.result} ${x.r > 0 ? '+' : ''}${x.r}R${x.warn?.length && x.result === 'open' ? `<br><span class="sell" title="${esc(x.warn.map(w => istTime(w.t + 300) + ' ' + w.why + ' (' + w.r + 'R)').join('\n'))}">⚠ ${esc(x.warn[x.warn.length - 1].why)}</span>` : ''}</td>${aiCell(x.ai, x.side)}</tr>`).join('')}</table>`;
const profileText = p => `POC ${fmt(p.poc)} · VAH ${fmt(p.vah)} · VAL ${fmt(p.val)}`;
/* histogram against the right edge (rows inside the value area darker) + POC / VAH / VAL lines */
const valueLevels = (p, step) => [['VAH', p.vah, '#7c3aed'], ['POC', p.poc + step / 2, '#d97706'], ['VAL', p.val, '#7c3aed']];
function drawProfile(g, p, step, yOf, right, width, lineFrom, maxY, lines = true) {
  for (const [k, v] of p.rows) {
    const y = yOf((k + 1) * step), h = yOf(k * step) - y;
    if (y < -0.5 || y + h > maxY + 0.5) continue;
    g.fillStyle = k === p.pocK ? 'rgba(245,158,11,.75)' : `rgba(42,91,215,${k >= p.lo && k <= p.hi ? 0.4 : 0.15})`;
    g.fillRect(right - v / p.max * width, y + 0.5, v / p.max * width, Math.max(1, h - 1));
  }
  if (!lines) return;
  g.font = '10px sans-serif'; g.textAlign = 'left'; g.textBaseline = 'bottom';
  for (const [label, price, col] of valueLevels(p, step)) {
    const y = yOf(price); if (y < 0 || y > maxY) continue;
    g.strokeStyle = g.fillStyle = col; g.setLineDash([6, 4]); g.beginPath(); g.moveTo(lineFrom, y); g.lineTo(right, y); g.stroke(); g.setLineDash([]);
    g.fillText(label, right - width, y - 1);
  }
}

/* View of the footprint: how many candles are shown (0 = fit the width) and whether the price axis is stretched to include the whole value area */
const FP_AXIS = 86;  // width of the price axis at the right of the footprint
var fpVy = 0;  // vertical drag of the footprint, in pixels from the centred position
var fpOff = 0;  // candles hidden at the right end while looking back in time (0 = follow the latest candle)
let fpView = JSON.parse(localStorage.fpView2 || '{"n":0,"full":false}');
const fpCount = (bw, len = Infinity) => Math.min(len, fpView.n || Math.max(3, Math.floor(bw / 110)));
const fpControls = (scroll) => `<div class="row" style="margin-bottom:10px">${scroll ? '<button class="btn sm sec" data-s="-1">◀ Older</button><button class="btn sm sec" data-s="1">Newer ▶</button><button class="btn sm sec" data-s="0">Latest</button>' : ''}<button class="btn sm sec" data-z="in">+ Zoom in</button><button class="btn sm sec" data-z="out">− Zoom out</button><button class="btn sm sec" data-z="auto">Fit candles</button><button class="btn sm sec" data-z="full">${fpView.full ? 'Fit price to candles' : 'Show value-area edge'}</button>${scroll ? '<span class="hint">pinch (two fingers) to make candles bigger / smaller · two-finger swipe left / right for time, up / down to move the chart (or drag it) · drag the price axis to resize rows · double-click it to reset</span>' : ''}</div>`;
function wireFp(redraw) {
  document.querySelectorAll('[data-s]').forEach(b => b.onclick = () => {
    const cv = $('#hfp'), page = Math.max(1, Math.floor((fpView.n || Math.max(3, Math.floor((cv.clientWidth - 90) / 110))) / 2)), d = +b.dataset.s;
    fpOff = d === 0 ? 0 : Math.max(0, fpOff - d * page); redraw();
  });
  const cv0 = $('#hfp');  // mouse wheel or drag to scroll through the past
  if (cv0 && $('[data-s]')) {
    const step = () => Math.max(1, Math.round(cv0.clientWidth / (fpView.n || Math.max(3, Math.floor((cv0.clientWidth - 90) / 110))) ));
    let acc = 0;
    cv0.onwheel = e => {
      e.preventDefault();
      if (e.ctrlKey) {  // pinch on a trackpad (or ctrl + wheel): bigger / smaller candles and rows together
        const k = Math.exp(-Math.max(-30, Math.min(30, e.deltaY)) * 0.012), cur = fpView.nf || fpView.n || Math.max(3, Math.floor((cv0.clientWidth - 90) / 110));
        fpView.nf = Math.min(80, Math.max(3, cur / k)); fpView.n = Math.round(fpView.nf);
        fpView.rh = Math.min(60, Math.max(3, (+cv0.dataset.rh || 16) * k));
        localStorage.fpView2 = JSON.stringify(fpView); redraw(); return;
      }
      if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) { fpVy -= e.deltaY; redraw(); return; }  // swipe up / down: move the candles up / down
      acc += e.deltaX;  // swipe left / right: one candle per 40 px, so a trackpad swipe is not too fast
      const c = Math.trunc(acc / 40); if (!c) return;
      acc -= c * 40; fpOff = Math.max(0, fpOff - c); redraw();
    };
    let x0 = null, o0 = 0, y0 = null, rh0 = 0, py0 = 0, vy0 = 0;
    const onAxis = e => e.offsetX >= cv0.clientWidth - FP_AXIS;  // the price axis on the right: drag it to stretch / squeeze the rows
    cv0.onmousedown = e => { if (onAxis(e)) { y0 = e.clientY; rh0 = +cv0.dataset.rh || 16; e.preventDefault(); } else { x0 = e.clientX; o0 = fpOff; py0 = e.clientY; vy0 = fpVy; } };
    window.addEventListener('mouseup', () => { if (y0 != null) localStorage.fpView2 = JSON.stringify(fpView); x0 = y0 = null; });
    cv0.ondblclick = e => { if (onAxis(e)) { delete fpView.rh; localStorage.fpView2 = JSON.stringify(fpView); redraw(); } };
    cv0.onmousemove = e => {
      if (y0 != null) { fpView.rh = Math.min(60, Math.max(3, rh0 * Math.exp((e.clientY - y0) / 150))); redraw(); return; }
      if (x0 == null) { cv0.style.cursor = onAxis(e) ? 'ns-resize' : ''; return; }
      fpOff = Math.max(0, o0 + Math.round((e.clientX - x0) / step())); fpVy = vy0 + e.clientY - py0; redraw();
    };
  }
  document.querySelectorAll('[data-z]').forEach(b => b.onclick = () => {
    const cv = $('#hfp'), cur = fpView.n || Math.max(3, Math.floor((cv.clientWidth - 90) / 110)), z = b.dataset.z;
    delete fpView.nf;
    if (z === 'in') fpView.n = Math.max(3, Math.round(cur * 0.7));
    else if (z === 'out') fpView.n = Math.min(80, Math.round(cur * 1.4) + 1);
    else if (z === 'auto') { fpView.n = 0; delete fpView.rh; fpVy = 0; }
    else fpView.full = !fpView.full;
    localStorage.fpView2 = JSON.stringify(fpView);
    if (z === 'full') b.textContent = fpView.full ? 'Fit price to candles' : 'Show value-area edge';
    redraw();
  });
}
/* 13,910 -> 13.9k, 1,250,000 -> 1.3M: used in the footprint when the full number does not fit the cell */
const fmtShort = v => { const a = Math.abs(v); const t = (x, d) => x.toFixed(d).replace(/\.0$/, ''); return a >= 1e6 ? t(v / 1e6, 1) + 'M' : a >= 1000 ? t(v / 1000, a >= 1e5 ? 0 : 1) + 'K' : String(Math.round(v)); };
function renderFootprint(cv, bars, step, pos, prof, emptyText) {
  const dpr = devicePixelRatio || 1, W = cv.clientWidth;
  const size = H => { cv.width = W * dpr; cv.height = H * dpr; cv.style.height = H + 'px'; const g = cv.getContext('2d'); g.scale(dpr, dpr); g.clearRect(0, 0, W, H); return g; };
  const pw = prof ? 90 : 0, ax = FP_AXIS, bw = W - pw - ax;  // right: volume profile strip, then the price axis
  const n = fpCount(bw, bars.length); const vis = bars.slice(-n);
  if (!vis.length) { const g = size(520); g.fillStyle = '#667085'; g.font = '14px sans-serif'; g.fillText(emptyText, 20, 40); return; }
  const rowKey = p => Math.floor(p / step + 1e-6);
  let top = Math.max(...vis.map(b => rowKey(b.h))), bot = Math.min(...vis.map(b => rowKey(b.l)));
  if (fpView.full && prof) {  // so the value-area edge nearest the candles is on the chart (the far edge can be hundreds of rows away)
    const gap = e => e > top ? e - top : e < bot ? bot - e : 0, near = gap(prof.hi) <= gap(prof.lo) ? prof.hi : prof.lo;
    top = Math.max(top, near); bot = Math.min(bot, near);
  }
  const rows = top - bot + 1, rh = fpView.rh || (fpView.full ? Math.max(4, Math.min(16, 900 / rows)) : Math.min(44, 440 / rows)), cw = bw / n; cv.dataset.rh = rh;  // rows get thinner before the chart gets taller than ~900px
  const hdrMode = cw >= 96 ? 2 : cw >= 52 ? 1 : 0, HDR = [0, 50, 70][hdrMode];   // header above each candle: Volume / Delta / Cum Δ
  const H = (fpView.full || fpView.rh ? Math.max(540, rows * rh + 100) : 540) + HDR, g = size(H);
  g.fillStyle = '#fff'; g.fillRect(0, 0, W, H);   // white background
  const cdW = Math.max(6, Math.min(22, cw * 0.13)), pad = cw >= 64 ? 3 : 1, colW = (cw - cdW - 2 * pad - 4) / 2;   // sell column | candle | buy column
  const labels = rh >= 11 && colW >= 28;  // numbers only when they fit
  const rowOf = p => top - rowKey(p);
  const yOf = p => ((top + 1) * step - p) / step * rh;  // exact price position
  const UP = '#2e9e6f', DOWN = '#e5484d', MUTED = '#667085', TEXT = '#1f2937', ZERO = '#b4bac4';
  const avail = H - HDR - 26, base = Math.max(0, (avail - rows * rh) / 2);   // keep the candles in the middle of the canvas; drag up / down to move them
  const oy = Math.max(Math.min(0, avail - rows * rh) - 40, Math.min(base + fpVy, Math.max(0, avail - rows * rh) + 40)); fpVy = oy - base;
  g.translate(0, HDR + oy);  // from here y = 0 is the top of the price grid; the header uses negative y
  g.font = '11px ui-monospace,Menlo,monospace'; g.textBaseline = 'middle';
  // numbers in the cells: full when they fit, 13.9k when only the short form fits (zoom in for the exact figure), none when neither fits
  let maxCell = 0;
  for (const b of vis) { const a = {}; for (const [p, [sv, bv]] of Object.entries(b.levels)) { const r = rowOf(+p); (a[r] ||= [0, 0]); a[r][0] += sv; a[r][1] += bv; } for (const v of Object.values(a)) maxCell = Math.max(maxCell, v[0], v[1]); }
  const fits = t => g.measureText(t).width <= colW - 6;
  const num = !labels ? null : fits(fmt(maxCell, 0)) ? (v => fmt(v, 0)) : fits(fmtShort(maxCell)) ? fmtShort : null;
  const fitNum = (v, w) => { const t = fmt(v, 0); return g.measureText(t).width <= w ? t : fmtShort(v); };
  if (prof) {  // value area shaded, and the VAH / POC / VAL lines BEHIND the cells so they never strike through the numbers
    const y1 = Math.max(0, yOf(prof.vah)), y2 = Math.min(rows * rh, yOf(prof.val));
    if (y2 > y1) { g.fillStyle = 'rgba(124,58,237,.04)'; g.fillRect(0, y1, W - ax, y2 - y1); }
    for (const [, price, col] of valueLevels(prof, step)) {
      const y = yOf(price); if (y < 0 || y > rows * rh) continue;
      g.strokeStyle = col; g.lineWidth = 1.5; g.globalAlpha = 0.9; g.setLineDash([7, 4]); g.beginPath(); g.moveTo(0, y); g.lineTo(W - ax, y); g.stroke(); g.setLineDash([]); g.globalAlpha = 1; g.lineWidth = 1;
    }
  }
  vis.forEach((b, i) => {
    const x = i * cw, mid = x + cw / 2, lx = x + pad, rx = mid + cdW / 2 + 2, agg = {};
    if (i && b.day && vis[i - 1].day && b.day !== vis[i - 1].day) { g.save(); g.strokeStyle = '#98a2b3'; g.setLineDash([4, 4]); g.beginPath(); g.moveTo(x, -HDR - oy); g.lineTo(x, H - HDR - oy); g.stroke(); g.restore(); g.fillStyle = MUTED; g.textAlign = 'left'; g.fillText(b.day, x + 4, 8); }
    for (const [p, [sv, bv]] of Object.entries(b.levels)) { const r = rowOf(+p); (agg[r] ||= [0, 0]); agg[r][0] += sv; agg[r][1] += bv; }
    const maxv = Math.max(1, ...Object.values(agg).flat());
    const buyI = new Set(b.buy_imb.map(p => rowOf(p))), sellI = new Set(b.sell_imb.map(p => rowOf(p)));
    const pocR = b.poc != null ? rowOf(b.poc) : -1;
    for (const [r, [sv, bv]] of Object.entries(agg)) {
      const y = r * rh, h = rh - 2, poc = +r === pocR, bi = buyI.has(+r), si = sellI.has(+r);
      g.fillStyle = poc ? '#fff1cc' : si ? DOWN : `rgba(229,72,77,${0.07 + 0.4 * sv / maxv})`; g.fillRect(lx, y + 1, colW, h);   // sell (bid) side, left
      g.fillStyle = poc ? '#fff1cc' : bi ? UP : `rgba(46,158,111,${0.07 + 0.4 * bv / maxv})`; g.fillRect(rx, y + 1, colW, h);  // buy (ask) side, right
      if (poc) {  // point of control: bright cells in an orange frame, with a marker
        g.strokeStyle = '#f59e0b'; g.lineWidth = 1.5; g.strokeRect(lx, y + 1, rx + colW - lx, h); g.lineWidth = 1;
        g.fillStyle = UP; g.beginPath(); g.moveTo(lx - 7, y + rh / 2 - 4); g.lineTo(lx - 1, y + rh / 2); g.lineTo(lx - 7, y + rh / 2 + 4); g.fill();
      }
      if (!num) continue;
      g.textAlign = 'center'; g.fillStyle = poc ? '#111827' : si ? '#fff' : sv ? TEXT : ZERO; g.fillText(num(sv), lx + colW / 2, y + rh / 2);
      g.fillStyle = poc ? '#111827' : bi ? '#fff' : bv ? TEXT : ZERO; g.fillText(num(bv), rx + colW / 2, y + rh / 2);
    }
    const yT = rowOf(b.h) * rh + 1, yB = (rowOf(b.l) + 1) * rh - 1;   // dashed orange lines at the top and bottom of the candle's range
    g.save(); g.strokeStyle = '#f5a524'; g.lineWidth = 1.5; g.setLineDash([4, 3]); g.beginPath(); g.moveTo(lx, yT); g.lineTo(rx + colW, yT); g.moveTo(lx, yB); g.lineTo(rx + colW, yB); g.stroke(); g.restore();
    const col = b.c >= b.o ? UP : DOWN;   // the candle between the two columns
    g.strokeStyle = col; g.lineWidth = 1.5; g.beginPath(); g.moveTo(mid, yOf(b.h)); g.lineTo(mid, yOf(b.l)); g.stroke(); g.lineWidth = 1;
    g.fillStyle = col; g.fillRect(mid - cdW / 2, Math.min(yOf(b.o), yOf(b.c)), cdW, Math.max(2, Math.abs(yOf(b.c) - yOf(b.o))));
    if (i % Math.ceil(44 / cw) === 0) { g.fillStyle = MUTED; g.textAlign = 'center'; g.fillText(istTime(b.t), mid, H - HDR - oy - 10); }  // time axis
    if (hdrMode) {
      const sg = v => v >= 0 ? UP : DOWN, lc = lx + colW / 2, rc = rx + colW / 2, y0 = rowOf(b.h) * rh - HDR;   // the header sits right above this candle's high
      g.textAlign = 'center';
      if (hdrMode === 2) {
        g.font = '11px ui-sans-serif,system-ui,sans-serif'; g.fillStyle = MUTED; g.fillText('Volume', lc, y0 + 10); g.fillText('Delta', rc, y0 + 10); g.fillText('Cum Δ', mid, y0 + 44);
        g.font = 'bold 13px ui-monospace,Menlo,monospace'; const hw = Math.min(colW + cdW + 2, cw - colW - cdW - 2) - 6; /* two neighbouring header values must not touch */ g.fillStyle = '#111827'; g.fillText(fitNum(b.volume, hw), lc, y0 + 26);
        g.fillStyle = sg(b.delta); g.fillText(fitNum(b.delta, hw), rc, y0 + 26); g.fillStyle = sg(b.cvd); g.fillText(fitNum(b.cvd, cw - 8), mid, y0 + 60);
      } else {
        g.font = '11px ui-monospace,Menlo,monospace'; g.fillStyle = '#344054'; g.fillText('V ' + fitNum(b.volume, cw - 28), mid, y0 + 10);
        g.fillStyle = sg(b.delta); g.fillText('Δ ' + fitNum(b.delta, cw - 20), mid, y0 + 26); g.fillStyle = sg(b.cvd); g.fillText('CVD ' + fitNum(b.cvd, cw - 44), mid, y0 + 42);
      }
      g.font = '11px ui-monospace,Menlo,monospace';
    }
  });
  if (prof) drawProfile(g, prof, step, yOf, W - ax - 2, pw - 6, 0, rows * rh, false);
  // price axis on the right: a label every few rows, plus the last price in a box
  g.fillStyle = '#475467'; g.textAlign = 'left'; g.textBaseline = 'middle'; g.font = '11px ui-monospace,Menlo,monospace';
  g.strokeStyle = '#eaecf0'; g.beginPath(); g.moveTo(W - ax, -HDR - oy); g.lineTo(W - ax, H - HDR - oy); g.stroke();
  for (let r = 0; r <= rows; r += Math.max(1, Math.ceil(14 / rh))) g.fillText(((top + 1 - r) * step).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }), W - ax + 5, r * rh);
  if (prof) for (const [label, price, col] of valueLevels(prof, step)) {  // name and price of each level in a coloured tag on the axis
    const y = yOf(price); if (y < 0 || y > rows * rh) continue;
    g.fillStyle = col; g.fillRect(W - ax + 1, y - 7, ax - 2, 14); g.fillStyle = '#fff'; g.font = '10px ui-monospace,Menlo,monospace'; g.fillText(`${label} ${fmt(price, step < 1 ? 2 : 0)}`, W - ax + 3, y);
  }
  g.font = '11px ui-monospace,Menlo,monospace';
  const lp = vis[vis.length - 1].c, ly = yOf(lp);
  g.fillStyle = '#2a5bd7'; g.fillRect(W - ax + 1, ly - 8, ax - 2, 16); g.fillStyle = '#fff'; g.fillText(fmt(lp, 2), W - ax + 4, ly);
  g.fillStyle = '#667085'; g.textAlign = 'right'; g.textBaseline = 'middle'; g.font = '11px ui-monospace,Menlo,monospace';
  if (pos) for (const [lbl, px, col] of [['SL', pos.sl, '#d93025'], ['TP', pos.tp, '#0f9d58'], ['ENTRY', pos.entry, '#2a5bd7']]) {
    const y = yOf(px); if (y < 0 || y > rows * rh) continue;
    g.strokeStyle = col; g.setLineDash([5, 4]); g.beginPath(); g.moveTo(0, y); g.lineTo(W - ax, y); g.stroke(); g.setLineDash([]); g.fillStyle = col; g.fillText(lbl, W - ax - 4, y - 6);
  }
}
window.addEventListener('resize', () => { $('#hc') && drawHistory(); });

/* ---------------- recorded history ---------------- */
let hist = { days: [], bars: [], prev: [], prevKey: '', end: 0, row: 10, news: [], newsKey: '', newsAt: 0, pins: [] };
const istTime = t => new Date(t * 1000).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Kolkata' });
const defaultRow = u => ({ NIFTY: 5, BANKNIFTY: 10, SENSEX: 10, CRUDEOIL: 2, NATURALGAS: 0.2 })[u];

async function historyView() {
  $('#main').innerHTML = `
  <div class="card" style="margin-bottom:16px">
    <div class="row"><div><label>Market</label><select id="hu">${['NIFTY', 'BANKNIFTY', 'SENSEX', 'CRUDEOIL', 'NATURALGAS'].map(u => `<option>${u}</option>`).join('')}</select></div>
    <div><label>Day</label><select id="hd"></select></div>
    <div><label>Timeframe</label><select id="htf">${[60, 180, 300, 900].map(v => `<option value="${v}" ${v === 300 ? 'selected' : ''}>${v / 60}m</option>`).join('')}</select></div>
    <div><label>Row size (pts)</label><input id="hrow" type="number" min="0.05" step="1" value="10"></div>
    <div><button class="btn sm" id="hgo">Reload</button></div></div>
    <div class="hint" id="hsum"></div><div class="err" id="herr"></div></div>
  <div class="card" style="margin-bottom:16px"><h3>Footprint · bid × ask (aggressor volume) · volume profile</h3>${fpControls(true)}<canvas id="hfp" height="540"></canvas><div class="hint mono" id="hvp"></div></div>
  <div class="card" style="margin-bottom:16px"><h3>Price (OHLC), volume and volume profile · click a candle to move the footprint there · <span style="color:#9c27b0">⚡</span> click for news</h3><canvas id="hc" height="300"></canvas><div class="hint mono" id="hinfo"></div></div>
  <div class="card" style="margin-bottom:16px"><h3>Auction strategy signals for this day</h3><div class="hint" id="hsig"></div>
    <h3 style="margin-top:16px">Alerts · all markets, checked in the background (no orders placed)</h3><div id="sig" class="hint" style="overflow:auto;max-height:240px">No signal yet today.</div></div>
  <div class="card" style="margin-bottom:16px"><h3>KAVACH + orderflow · Nifty, Bank Nifty, crude, natural gas · 5-minute candles (paper only, no orders placed)</h3><div id="kof" class="hint" style="overflow:auto;max-height:300px">No signal yet.</div></div>
  <div class="card" style="margin-bottom:16px"><h3>Option trades on signals</h3><div id="opt" class="hint" style="overflow:auto;max-height:300px">None yet. Switch a market on in Settings.</div></div>
  <div class="card"><h3>Recorder</h3><div id="rec" class="hint">…</div></div>`;
  wireFp(drawHistory);
  const fillDays = () => {
    const rows = hist.days.filter(d => d.underlying === $('#hu').value);
    const keep = $('#hd').value;
    $('#hd').innerHTML = rows.map(d => `<option value="${d.day}">${d.day} · ${esc(d.symbol)}</option>`).join('');
    if (rows.some(d => d.day === keep)) $('#hd').value = keep;
    if (!keep) $('#hrow').value = defaultRow($('#hu').value);
  };
  $('#hu').value = localStorage.chartU || 'NIFTY';
  hist.fillDays = fillDays;
  $('#hu').onchange = () => { localStorage.chartU = $('#hu').value; $('#hd').innerHTML = ''; fillDays(); loadHistory(); };
  $('#hd').onchange = $('#htf').onchange = $('#hrow').onchange = $('#hgo').onclick = loadHistory;
  $('#hc').onclick = $('#hc').onmousemove = e => {
    const pin = hist.pins.find(p => Math.hypot(e.offsetX - p.x, e.offsetY - p.y) <= 11);
    $('#hc').style.cursor = pin ? 'pointer' : '';
    if (e.type === 'click') { if (pin) return showNews(pin); closeNews(); }
    if (pin) return;
    if (!hist.bars.length) return;
    const i = Math.min(hist.bars.length - 1, Math.floor(e.offsetX / ($('#hc').clientWidth - 110) * hist.bars.length)), b = hist.bars[i];
    $('#hinfo').textContent = `${istTime(b.t)}  O ${fmt(b.o)}  H ${fmt(b.h)}  L ${fmt(b.l)}  C ${fmt(b.c)}  Vol ${fmt(b.volume, 0)}  Delta ${fmt(b.delta, 0)}`;
    if (e.type === 'click') { fpOff = hist.bars.length - (i + 1); drawHistory(); }
  };
  try {
    const r = await api('/recorder/status');
    $('#rec').innerHTML = `<b class="${r.state === 'recording' ? 'buy' : 'sell'}">${esc(r.state)}</b> ${esc(r.detail)}` +
      r.instruments.map(i => `<div>${esc(i.symbol)}: ${fmt(i.ticks, 0)} trades since restart${i.last ? ' · last ' + istTime(i.last) : ''}</div>`).join('') +
      r.chain.underlyings.map(i => `<div>${i.underlying} option chain${i.expiry ? ' (' + i.expiry + ')' : ''}: ${i.snapshots} snapshots since restart${i.last ? ' · last ' + istTime(i.last) : ' · records 09:15–15:30'}</div>`).join('') +
      (r.chain.detail ? `<div class="sell">option chain: ${esc(r.chain.detail)}</div>` : '');
    hist.days = await api('/history/days'); fillDays(); loadHistory(); loadOptionTrades().catch(() => {}); loadKavachFlow().catch(() => {});
  } catch (e) { $('#herr').textContent = e.message; }
}

async function loadChartNews(sel) {  // news of this market and day for the price chart: reloaded when the market/day changes, else once a minute
  const key = `${$('#hu').value}|${sel.day}`;
  if (hist.newsKey === key && Date.now() - hist.newsAt < 60000) return;
  try {
    const t0 = Date.parse(sel.day + 'T00:00:00+05:30') / 1000, u = $('#hu').value === 'SENSEX' ? 'NIFTY' : $('#hu').value;
    hist.news = await api(`/news?instrument=${u}&min_score=40&start=${t0}&end=${t0 + 86400}&limit=300`);
  } catch { hist.news = []; }
  hist.newsKey = key; hist.newsAt = Date.now();
}
const ago = t => { const m = Math.max(0, Math.round((Date.now() / 1000 - t) / 60)); return m < 60 ? `${m} min ago` : m < 2880 ? `${Math.round(m / 60)} hours ago` : `${Math.round(m / 1440)} days ago`; };
function closeNews() { const p = $('#npop'); if (p) p.remove(); }
function showNews(pin) {  // card like TradingView's "Latest updates", above the clicked marker
  closeNews();
  const cv = $('#hc'), box = cv.parentElement; box.style.position = 'relative';
  const d = document.createElement('div'); d.id = 'npop';
  d.style.cssText = 'position:absolute;z-index:5;width:310px;background:#131313;color:#d1d4dc;border-radius:14px;border-left:6px solid #9c27b0;padding:14px 16px;box-shadow:0 6px 24px rgba(0,0,0,.45);font-size:13px';
  d.innerHTML = `<div style="display:flex;align-items:center;gap:10px;margin-bottom:10px"><span style="width:26px;height:26px;border-radius:50%;border:2px solid #9c27b0;color:#9c27b0;display:flex;align-items:center;justify-content:center">⚡</span><b style="font-size:17px">Latest updates</b><span style="margin-left:auto;cursor:pointer;color:#888" id="nclose">✕</span></div>` +
    pin.items.slice(0, 4).map(x => `<div style="margin-bottom:12px"><div style="color:#8a8f99;font-size:12px">${ago(x.t)} · ${istTime(x.t)} · ${esc(x.publisher)}${x.publishers > 1 ? ` +${x.publishers - 1}` : ''} · ${x.band}</div>
      <a href="${esc(x.url)}" target="_blank" rel="noopener noreferrer" style="color:#e8eaed;font-size:15px;font-weight:600;text-decoration:none;line-height:1.35;display:block;margin-top:2px">${esc(x.title)}</a></div>`).join('') +
    `<a href="#/news" id="nall" style="color:#d1d4dc;text-decoration:none">${pin.items.length > 4 ? `+${pin.items.length - 4} more · ` : ''}See all ›</a>`;
  box.appendChild(d);
  d.querySelector('#nclose').onclick = closeNews;
  d.querySelector('#nall').onclick = () => { localStorage.newsU = $('#hu').value === 'SENSEX' ? 'NIFTY' : $('#hu').value; };
  const left = Math.min(Math.max(8, cv.offsetLeft + pin.x - 155), cv.offsetLeft + cv.clientWidth - 320);
  d.style.left = left + 'px'; d.style.top = Math.max(4, cv.offsetTop + pin.y - d.offsetHeight - 14) + 'px';
}

async function loadHistory(quiet) {  // quiet = live refresh: keep what is on screen and the scroll position
  const sel = hist.days.find(d => d.underlying === $('#hu').value && d.day === $('#hd').value);
  if (!quiet) { fpOff = 0; hist.bars = []; hist.prev = []; hist.prevKey = ''; hist.signals = []; hist.news = []; hist.newsKey = ''; hist.pins = []; closeNews(); $('#herr').textContent = ''; $('#hsum').textContent = ''; $('#hinfo').textContent = ''; $('#hsig').textContent = ''; }
  if (!sel) { $('#hsum').textContent = 'Nothing recorded yet for this underlying.'; return drawHistory(); }
  try {
    hist.row = +$('#hrow').value;
    const r = await api(`/history/bars?security_id=${sel.security_id}&day=${sel.day}&tf=${$('#htf').value}&row=${hist.row}&u=${$('#hu').value}`);
    hist.bars = r.bars; hist.signals = r.signals || [];
    for (const b of hist.bars) b.day = sel.day;
    const pd = hist.days.filter(d => d.underlying === sel.underlying && d.day < sel.day).sort((a, b) => b.day.localeCompare(a.day))[0];  // the previous recorded day, shown to the left of the footprint
    const pk = pd ? `${pd.day}|${$('#htf').value}|${hist.row}` : '';
    if (pk !== hist.prevKey) {
      hist.prevKey = pk; hist.prev = [];
      if (pd) try { hist.prev = (await api(`/history/bars?security_id=${pd.security_id}&day=${pd.day}&tf=${$('#htf').value}&row=${hist.row}&u=${$('#hu').value}`)).bars; for (const b of hist.prev) b.day = pd.day; } catch { hist.prevKey = ''; }
    }
    await loadChartNews(sel);
    const total = hist.signals.reduce((a, x) => a + x.r, 0);
    $('#hsig').innerHTML = hist.signals.length ? `${hist.signals.length} signals · total ${fmt(total)}R before costs` + signalRows(hist.signals) : 'No signal on this day.';
    const s = r.summary;
    const live = sel.day === istDay();
    if (s) $('#hsum').textContent = `${live ? '● LIVE · refreshes every 5 s · ' : ''}${istTime(s.first)}–${istTime(s.last)} · ${fmt(s.ticks, 0)} trades · volume ${fmt(s.volume, 0)} · ${s.empty_minutes} minutes with no trade in between`;
    drawHistory();
  } catch (e) { if (!quiet) $('#herr').textContent = e.message; }
}
async function loadOptionTrades() {
  const el = $('#opt'); if (!el) return;
  const r = await api('/options/trades?days=2');
  const warn = r.unmanaged_live.length ? `<div class="err">Not logged in to Dhan: live option trades are NOT being managed (${r.unmanaged_live.map(esc).join(', ')}). Log in again or close them in Dhan.</div>` : '';
  const bad = r.trades.filter(t => t.state === 'exit_failed' || t.state === 'rejected').length ? '<div class="err">A live order failed: check the Dhan order book and close any open option by hand.</div>' : '';
  const hhmm = ts => new Date(ts * 1000).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Kolkata' });
  el.innerHTML = warn + bad + (r.trades.length ? `<table><tr><th>Time</th><th>Market</th><th>Mode</th><th>Option</th><th>Limit</th><th>Bought</th><th>Last</th><th>Stop</th><th>Sold</th><th>P&amp;L ₹</th><th>State</th></tr>${r.trades.map(t => {
    const open = t.state === 'filled' || t.state === 'exiting', pnl = t.pnl ?? (open && t.last ? Math.round((t.last - t.fill) * t.qty * t.mult) : null);
    return `<tr title="${esc(t.log.map(l => hhmm(l[0]) + ' ' + l[1]).join('\n'))}"><td>${hhmm(t.t)}</td><td>${t.u}</td><td class="${t.mode === 'live' ? 'sell' : ''}">${t.mode}</td><td>${esc(t.symbol)} ×${t.qty}</td><td>${fmt(t.limit)}</td><td>${t.fill != null ? fmt(t.fill) : ''}</td><td>${open || t.state === 'pending' ? fmt(t.last) : ''}</td><td>${t.locked ? fmt(t.sl) + ' <span class="hint">cost</span>' : ''}</td><td>${t.exit != null ? fmt(t.exit) : ''}</td><td class="${pnl >= 0 ? 'buy' : 'sell'}">${pnl != null ? fmt(pnl, 0) : ''}</td><td>${esc(t.state)}${t.exit_reason ? ' · ' + esc(t.exit_reason) : ''}${t.note ? `<br><span class="hint">${esc(t.note)}</span>` : ''}</td></tr>`;
  }).join('')}</table>` : 'None yet. Switch a market on in Settings.');
}
async function loadKavachFlow() {  // KAVACH signals that the order flow confirms; the unconfirmed ones only appear in the comparison line
  const all = await api('/signals/kavach'), el = $('#kof'); if (!el) return;
  const ok = all.filter(x => x.ok), sum = l => { const d = l.filter(x => x.result !== 'open'); return d.length ? `${d.length} closed, average ${fmt(d.reduce((a, x) => a + x.net, 0) / d.length)}R` : 'none closed yet'; };
  el.innerHTML = `<div>A KAVACH breakout where net delta of the last 3 candles is at least 30% of the known volume on the same side. R is after estimated costs.<br>So far: confirmed ${sum(ok)} · KAVACH without confirmation ${sum(all.filter(x => !x.ok))}</div>` +
    (ok.length ? `<table><tr><th>Candle</th><th>Market</th><th>Signal</th><th>Entry</th><th>Stop</th><th>Delta</th><th>Known volume</th><th>Result</th></tr>${ok.slice(0, 40).map(x =>
      `<tr><td>${new Date(x.t * 1000).toLocaleString('en-IN', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Kolkata' })}</td><td>${x.u}</td><td class="${x.side > 0 ? 'buy' : 'sell'}"><b>${x.side > 0 ? 'BUY' : 'SELL'}</b></td><td>${fmt(x.entry)}</td><td>${fmt(x.stop)}</td><td>${Math.round(x.flow * 100)}%</td><td>${x.known}%</td><td class="${x.net >= 0 ? 'buy' : 'sell'}">${esc(x.exit || 'open')} ${x.net > 0 ? '+' : ''}${fmt(x.net)}R</td></tr>`).join('')}</table>` : '<div>No confirmed signal yet.</div>');
}
const istDay = () => new Date(Date.now() + 19800000).toISOString().slice(0, 10);
let liveN = 0;
setInterval(async () => {  // live: re-read today's recorded bars, the all-market alerts and (every minute) the list of days
  if (!$('#hc') || document.hidden) return;
  try {
    if (++liveN % 12 === 0) { hist.days = await api('/history/days'); hist.fillDays(); }
    if ($('#hd').value === istDay()) await loadHistory(true);
    await loadOptionTrades();
    if (liveN % 6 === 0) await loadKavachFlow();
    const sigs = await api('/signals');
    const all = Object.entries(sigs).flatMap(([u, v]) => v.signals.map(x => ({ ...x, u }))).sort((a, b) => a.t - b.t).slice(-15);
    if ($('#sig') && all.length) $('#sig').innerHTML = signalRows(all);
  } catch { /* try again in 5 s */ }
}, 5000);

function drawHistory() {
  const cv = $('#hc'); if (!cv) return;
  const dpr = devicePixelRatio || 1, W = cv.clientWidth, H = 300, ph = 220;
  cv.width = W * dpr; cv.height = H * dpr;
  const g = cv.getContext('2d'); g.scale(dpr, dpr); g.clearRect(0, 0, W, H);
  const n0 = hist.bars.length, np = hist.prev.length, all = hist.prev.concat(hist.bars);  // footprint: yesterday's candles, then today's
  const off = fpOff = Math.max(0, Math.min(fpOff, all.length - 3)), endAll = all.length - off, end = hist.end = Math.max(0, endAll - np);
  const fw = $('#hfp'), prof = volumeProfile(endAll > np ? hist.bars.slice(0, end) : hist.prev.slice(0, endAll), hist.row);   // value area of the day being looked at
  const shown = fpCount(fw.clientWidth - (prof ? 90 : 0));
  renderFootprint(fw, all.slice(0, endAll).slice(-shown), hist.row, null, prof, 'No data');
  const n = hist.bars.length;
  $('#hvp').textContent = prof ? `Up to ${istTime(all[endAll - 1].t)} candle: ${profileText(prof)}${off ? ` · ${off} candles back, press Latest to follow live` : ''}` : '';
  if (!n) return;
  const tg = hist.signals.filter(x => x.pt && hist.bars.findIndex(b => b.t === x.t) < hist.end).flatMap(x => [x.pt.t1, x.pt.t2]).filter(v => v != null);  // targets stay on the scale
  const hi = Math.max(...hist.bars.map(b => b.h), ...tg), lo = Math.min(...hist.bars.map(b => b.l), ...tg), maxV = Math.max(...hist.bars.map(b => b.volume));
  const pw = 110, cw = (W - pw) / n, Y = p => 8 + (hi - p) / ((hi - lo) || 1) * (ph - 16);
  g.fillStyle = 'rgba(42,91,215,.08)'; g.fillRect(Math.max(0, hist.end - shown) * cw, 0, Math.min(shown, hist.end) * cw, H);
  hist.bars.forEach((b, i) => {
    const x = i * cw + cw / 2, col = b.c >= b.o ? '#0f9d58' : '#d93025', w = Math.max(1, cw * 0.7);
    g.strokeStyle = g.fillStyle = col; g.beginPath(); g.moveTo(x, Y(b.h)); g.lineTo(x, Y(b.l)); g.stroke();
    g.fillRect(x - w / 2, Math.min(Y(b.o), Y(b.c)), w, Math.max(1, Math.abs(Y(b.c) - Y(b.o))));
    const vh = b.volume / maxV * (H - ph - 14); g.globalAlpha = 0.5; g.fillRect(x - w / 2, H - 14 - vh, w, vh); g.globalAlpha = 1;
  });
  g.font = '14px sans-serif'; g.textAlign = 'center'; g.textBaseline = 'middle';
  for (const x of hist.signals) {  // markers only up to the selected candle
    const i = hist.bars.findIndex(b => b.t === x.t); if (i < 0 || i >= hist.end) continue;
    g.fillStyle = x.side > 0 ? '#0f9d58' : '#d93025';
    g.fillText(x.side > 0 ? '▲' : '▼', i * cw + cw / 2, x.side > 0 ? Y(hist.bars[i].l) + 10 : Y(hist.bars[i].h) - 10);
  }
  hist.pins = [];  // news: one purple ⚡ per candle that has news, under the price area
  const tf0 = +$('#htf').value, pinAt = new Map();
  for (const x of hist.news) {
    const i = hist.bars.findIndex(b => x.t >= b.t && x.t < b.t + tf0); if (i < 0 || i >= hist.end) continue;
    if (!pinAt.has(i)) pinAt.set(i, []); pinAt.get(i).push(x);
  }
  for (const [i, items] of pinAt) {
    const px = i * cw + cw / 2, py = ph - 5;
    hist.pins.push({ x: px, y: py, items: items.sort((a, b) => b.t - a.t) });
    g.fillStyle = '#9c27b0'; g.beginPath(); g.arc(px, py, 8, 0, 7); g.fill();
    g.fillStyle = '#fff'; g.beginPath(); [[1.5, -5], [-3.5, 1], [-0.5, 1], [-1.5, 5], [3.5, -1.5], [0.5, -1.5]].forEach(([dx, dy], k) => k ? g.lineTo(px + dx, py + dy) : g.moveTo(px + dx, py + dy)); g.fill();
    if (items.length > 1) { g.fillStyle = '#d93025'; g.beginPath(); g.arc(px + 7, py - 7, 5, 0, 7); g.fill(); g.fillStyle = '#fff'; g.font = '8px sans-serif'; g.textAlign = 'center'; g.fillText(items.length, px + 7, py - 6); }
  }
  g.textAlign = 'left'; g.textBaseline = 'alphabetic'; g.font = '10px sans-serif'; g.setLineDash([4, 3]);
  for (const x of hist.signals) {  // point targets: a dotted line from the signal candle to where it was reached (or to the latest candle)
    const i = hist.bars.findIndex(b => b.t === x.t); if (i < 0 || i >= hist.end || !x.pt) continue;
    const j = x.pt.end ? Math.max(i, hist.bars.findIndex(b => b.t === x.pt.end)) : n - 1;
    for (const [k, px, hit] of [['T1', x.pt.t1, x.pt.hit1], ['T2', x.pt.t2, x.pt.hit2]]) {
      if (px == null) continue;
      const x0 = i * cw + cw / 2, x1 = j * cw + cw / 2, y = Y(px);
      g.strokeStyle = g.fillStyle = hit ? '#0f9d58' : '#98a2b3';
      g.beginPath(); g.moveTo(x0, y); g.lineTo(Math.max(x1, x0 + 12), y); g.stroke();
      g.fillText(`${k} ${fmt(px)}${hit ? ' ✓' : ''}`, x0 + 3, y - 3);
    }
  }
  g.setLineDash([]);
  g.fillStyle = '#667085'; g.font = '11px sans-serif';
  g.fillText(fmt(hi), 2, 10); g.fillText(fmt(lo), 2, ph); g.fillText(istTime(hist.bars[0].t), 2, H - 2);
  g.textAlign = 'right'; g.fillText(istTime(hist.bars[n - 1].t), W - pw, H - 2);
  if (prof) drawProfile(g, prof, hist.row, Y, W - 2, pw - 8, 0, ph);
}

/* ---------------- backtest ---------------- */
async function backtest() {
  const m = $('#main');
  const meta = await api('/backtest/strategies');
  const strat = meta.strategies, common = meta.common;
  m.innerHTML = `<div class="grid g2" style="grid-template-columns:1fr 2fr">
    <div class="card"><h3>Configuration</h3>
      <label>Strategy</label><select id="st">${Object.entries(strat).map(([k, v]) => `<option value="${k}">${esc(v.label)}</option>`)}</select>
      <label>Data</label><select id="src"><option value="synthetic">Synthetic (demo)</option>${state.me.dhan ? '<option value="dhan">Dhan historical</option>' : ''}</select>
      <div id="dhanbox" style="display:none">
        <label>Instrument</label><select id="pick"><option>loading…</option></select>
        <div class="row"><div><label>Or search</label><select id="skind"><option value="equity">NSE stock</option><option value="stock_future">Stock future</option><option value="index">Index</option></select></div>
        <div style="flex:2"><label>&nbsp;</label><input id="sq" placeholder="type 2+ letters e.g. RELI" autocomplete="off"></div></div>
        <div class="hint" id="sel"></div></div>
      <div class="row"><div><label>Interval (min)</label><select id="iv"><option>1</option><option>5</option><option>15</option></select></div><div><label>Days</label><input id="days" type="number" value="40"></div></div>
      <div class="row"><div><label>Qty</label><input id="qty" type="number" value="75"></div><div><label>Cost / side (pts)</label><input id="cost" type="number" step="0.1" value="1"></div></div>
      <h3 style="margin-top:18px">Parameter grid <span style="text-transform:none;letter-spacing:0">(comma-separated values)</span></h3><div id="params"></div>
      <button class="btn full" id="run">Run backtest</button><div class="hint" id="bmsg"></div><div class="err" id="berr"></div></div>
    <div class="grid" style="align-content:start">
      <div class="card"><h3>Results · ranked by net P&L</h3><div style="overflow:auto;max-height:340px"><table id="res"><thead></thead><tbody></tbody></table></div></div>
      <div class="card"><h3>Equity curve (selected row)</h3><canvas id="eq" height="240"></canvas></div>
      <div class="card"><h3>Trades (selected row)</h3><div style="overflow:auto;max-height:260px"><table id="tr"></table></div></div>
    </div></div>`;
  const renderParams = () => {
    const sp = { ...strat[$('#st').value].params, ...common };
    $('#params').innerHTML = `<div class="row">${Object.entries(sp).map(([k, v]) => `<div><label>${k}</label><input data-p="${k}" value="${v}"></div>`).join('')}</div>`;
  };
  $('#st').onchange = renderParams; renderParams();
  let chosen = null;
  const choose = i => { chosen = i; $('#sel').textContent = i ? `${i.symbol} · id ${i.dhan_security_id} · ${i.dhan_segment}/${i.instrument} · lot ${i.lot_size}` : ''; if (i) $('#qty').value = i.lot_size * (i.multiplier || 1); };
  const loadCatalog = async () => {
    try {
      const cat = await api('/instruments/catalog'); state.cat = cat;
      $('#pick').innerHTML = cat.map((c, i) => `<option value="${i}">${esc(c.label)}</option>`).join(''); choose(cat[0]);
    } catch (e) { $('#pick').innerHTML = '<option>unavailable</option>'; $('#berr').textContent = e.message; }
  };
  $('#pick').onchange = () => choose(state.cat[+$('#pick').value]);
  let tmr; $('#sq').oninput = () => { clearTimeout(tmr); tmr = setTimeout(async () => {
    const q = $('#sq').value.trim(); if (q.length < 2) return;
    try {
      const r = await api(`/instruments/search?q=${encodeURIComponent(q)}&kind=${$('#skind').value}`);
      if (!r.length) return $('#sel').textContent = 'no match';
      state.cat = r; $('#pick').innerHTML = r.map((c, i) => `<option value="${i}">${esc(c.label)}${c.expiry ? ' · ' + c.expiry : ''}</option>`).join(''); choose(r[0]);
    } catch (e) { $('#berr').textContent = e.message; } }, 350); };
  $('#src').onchange = () => { const d = $('#src').value === 'dhan'; $('#dhanbox').style.display = d ? '' : 'none'; if (d && !state.cat) loadCatalog(); };
  $('#run').onclick = async () => {
    const grid = {};
    document.querySelectorAll('[data-p]').forEach(i => grid[i.dataset.p] = i.value.split(',').map(x => +x.trim()).filter(x => !isNaN(x)));
    const combos = Object.values(grid).reduce((a, v) => a * Math.max(1, v.length), 1);
    $('#berr').textContent = ''; $('#bmsg').textContent = `Running ${combos} combinations…`; $('#run').disabled = true;
    try {
      const r = await api('/backtest/run', 'POST', { strategy: $('#st').value, grid, source: $('#src').value, security_id: chosen?.dhan_security_id || '', segment: chosen?.dhan_segment || 'NSE_FNO', instrument: chosen?.instrument || 'FUTIDX', interval: +$('#iv').value, days: +$('#days').value, qty: +$('#qty').value, cost: +$('#cost').value });
      $('#bmsg').textContent = `${r.candles} candles · ${r.from.slice(0, 10)} → ${r.to.slice(0, 10)} · ${r.combos} combinations`;
      showResults(r.results);
    } catch (e) { $('#berr').textContent = e.message; $('#bmsg').textContent = ''; }
    $('#run').disabled = false;
  };
}

function showResults(results) {
  const keys = Object.keys(results[0].params).filter(k => new Set(results.map(r => r.params[k])).size > 1);
  const cols = ['net', 'trades', 'win_rate', 'profit_factor', 'max_dd', 'avg_trade', 'sharpe'];
  $('#res thead').innerHTML = `<tr><th>#</th>${keys.map(k => `<th>${k}</th>`).join('')}${cols.map(c => `<th>${c.replace('_', ' ')}</th>`).join('')}</tr>`;
  $('#res tbody').innerHTML = results.slice(0, 200).map((r, i) => `<tr data-i="${i}"><td>${i + 1}</td>${keys.map(k => `<td>${r.params[k]}</td>`).join('')}${cols.map(c => `<td class="${c === 'net' ? (r.net >= 0 ? 'buy' : 'sell') : ''}">${fmt(r[c])}</td>`).join('')}</tr>`).join('');
  const pick = i => {
    document.querySelectorAll('#res tbody tr').forEach(t => t.classList.toggle('sel', +t.dataset.i === i));
    const r = results[i];
    if (!r.equity) { $('#tr').innerHTML = '<tr><td>Detail kept only for the top 20 results</td></tr>'; drawEquity([]); return; }
    drawEquity(r.equity);
    $('#tr').innerHTML = '<tr><th>Entry</th><th>Side</th><th>In</th><th>Out</th><th>P&L</th><th>Exit</th></tr>' + r.trade_list.map(t => `<tr><td>${t.entry_time.replace('T', ' ').slice(0, 16)}</td><td>${t.side}</td><td>${t.entry}</td><td>${t.exit}</td><td class="${t.pnl >= 0 ? 'buy' : 'sell'}">${fmt(t.pnl)}</td><td>${t.reason}</td></tr>`).join('');
  };
  document.querySelectorAll('#res tbody tr').forEach(t => t.onclick = () => pick(+t.dataset.i));
  pick(0);
}

function drawEquity(eq) {
  const cv = $('#eq'), dpr = devicePixelRatio || 1, W = cv.clientWidth, H = 240;
  cv.width = W * dpr; cv.height = H * dpr; const g = cv.getContext('2d'); g.scale(dpr, dpr); g.clearRect(0, 0, W, H);
  if (eq.length < 2) return;
  const ys = eq.map(e => e[1]), lo = Math.min(0, ...ys), hi = Math.max(0, ...ys), pad = 24;
  const X = i => pad + i / (eq.length - 1) * (W - pad * 2), Y = v => H - pad - (v - lo) / ((hi - lo) || 1) * (H - pad * 2);
  g.strokeStyle = '#e4e7ee'; g.beginPath(); g.moveTo(pad, Y(0)); g.lineTo(W - pad, Y(0)); g.stroke();
  g.strokeStyle = ys[ys.length - 1] >= 0 ? '#0f9d58' : '#d93025'; g.lineWidth = 2; g.beginPath();
  ys.forEach((v, i) => i ? g.lineTo(X(i), Y(v)) : g.moveTo(X(i), Y(v))); g.stroke();
  g.fillStyle = '#667085'; g.font = '11px sans-serif'; g.fillText(fmt(hi, 0), 2, 12); g.fillText(fmt(lo, 0), 2, H - 4);
}
