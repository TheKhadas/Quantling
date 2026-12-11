// Quantling dashboard. Plain JS, no external libraries, so it runs offline.
const $ = (s, el = document) => el.querySelector(s);
const SVGNS = "http://www.w3.org/2000/svg";
const COLORS = ["var(--s1)", "var(--s2)", "var(--s3)", "var(--s4)"];
const stratColor = {};
const colorFor = s => stratColor[s] ??= COLORS[Object.keys(stratColor).length % COLORS.length];

const api = async path => {
  try {
    const r = await fetch(path);
    if (!r.ok) throw new Error(r.status);
    setConn(true);
    return await r.json();
  } catch (e) { setConn(false); throw e; }
};
function setConn(ok) {
  const el = $("#conn");
  el.className = "conn " + (ok ? "ok" : "bad");
  el.textContent = ok ? "live" : "dashboard server unreachable";
}
const fmt = (n, d = 3) => n == null ? "–" : Number(n).toFixed(d);
const signed = (n, d = 3) => n == null ? "–" : (n >= 0 ? "+" : "") + Number(n).toFixed(d);
const cls = n => n > 0 ? "pos" : n < 0 ? "neg" : "";
const usd = n => n == null ? "–" : "$" + Math.round(n).toLocaleString();
const t = ts => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
const ago = ts => { const s = Date.now() / 1000 - ts; return s < 60 ? `${s | 0}s ago` : s < 3600 ? `${(s / 60) | 0}m ago` : `${(s / 3600) | 0}h ago`; };
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

// ---------------- market (memecoin or crypto) ----------------
let UNIT = "SOL", META = { market: "memecoin" };
// SOL / USD display (memecoins): amounts are stored in SOL and converted at today's SOL price
let SOLUSD = null, CUR = new URLSearchParams(location.search).get("cur") || localStorage.getItem("q-cur") || "native";
const inUsd = () => !isCrypto() && CUR === "usd" && !!SOLUSD;
const mv = x => x == null ? x : (inUsd() ? x * SOLUSD : x);
const MU = () => inUsd() ? "USD" : UNIT;
const MDP = () => inUsd() ? 2 : DP();
const money = (x, d) => x == null ? "–" : signed(mv(x), d ?? MDP());
function syncCur() {
  const t = $("#cur-toggle");
  t.hidden = isCrypto();
  t.querySelectorAll("button").forEach(b => {
    b.classList.toggle("on", b.dataset.cur === (inUsd() ? "usd" : "native"));
    if (b.dataset.cur === "usd") b.disabled = !SOLUSD;
  });
  t.title = SOLUSD ? `Profits in SOL or US dollars · 1 SOL = $${SOLUSD.toFixed(2)}` : "SOL price not available yet";
  const th = $("#th-pnl"); if (th) th.textContent = `P/L (${MU()})`;
}
document.querySelectorAll("#cur-toggle button").forEach(b => b.onclick = () => {
  CUR = b.dataset.cur; localStorage.setItem("q-cur", CUR); syncCur(); tapeKey = ""; refresh();
});
const CRYPTO_NODES = {
  sources:   { sub: "Binance public market data" },
  collector: { sub: "1-minute candles per coin" },
  filter:    { title: "Coin filter", sub: "top volume, no stablecoins" },
  rejected:  { sub: "coins left out" },
  rescreen:  { sub: "coin list re-checked / 30 min" },
};
async function loadMeta() {
  try { META = await api("/api/meta"); } catch (e) { return; }
  UNIT = META.unit;
  document.querySelectorAll("nav [data-only], .bsec[data-only], .card[data-only]").forEach(b => b.hidden = b.dataset.only !== META.market);
  document.title = META.title + " · Paper Trading";
  $("#brand-name").innerHTML = `Quantling <span class="brand-mode">${META.market === "crypto" ? "Crypto" : "Memecoins"}</span>`;
  $("#th-pnl").textContent = `P/L (${UNIT})`;
  syncCur();
  setMode(META.market);
  if (META.other) { $("#mode-toggle").hidden = false; requestAnimationFrame(placeThumb); }
  if (META.market === "crypto") {
    for (const [k, v] of Object.entries(CRYPTO_NODES)) Object.assign(NODES[k], v);
    Object.entries({ "sources>collector": "candles", "collector>filter": "coins", "filter>strategy": "tradable",
      "filter>rejected": "left out", "rescreen>collector": "back in" }).forEach(([k, v]) => EDGES[k].label = v);
    document.querySelector('nav button[data-tab="tokens"]').textContent = "Coins";
  }
  // live trading is memecoin-only: no Live tab, LIVE tag, kill/flatten or wallet on the crypto dashboard
  document.querySelector('nav button[data-tab="live"]').hidden = META.market === "crypto";
  document.querySelectorAll("#tab-live, #live-tag").forEach(el => { if (META.market === "crypto") el.hidden = true; });
  const lvLink = document.querySelector("#lv-link-card"); if (lvLink) lvLink.hidden = META.market === "crypto";
}
const isCrypto = () => META.market === "crypto";
const DP = () => isCrypto() ? 2 : 3;          // decimals for amounts
const RP = () => isCrypto() ? 2 : 1;          // decimals for % returns
const px = p => p == null ? "–" : p >= 1000 ? "$" + p.toLocaleString(undefined, { maximumFractionDigits: 2 })
  : p >= 10 ? "$" + p.toFixed(2) : p >= 1 ? "$" + p.toFixed(3) : "$" + Number(p).toPrecision(4);
const pct = v => v == null ? "–" : (v >= 0 ? "+" : "") + Number(v).toFixed(2) + "%";
const usdM = v => v == null ? "–" : v >= 1e9 ? "$" + (v / 1e9).toFixed(2) + "B" : "$" + (v / 1e6).toFixed(1) + "M";
function setKpi(i, label, value, sub) {
  const k = document.querySelectorAll(".kpi")[i];
  k.querySelector("label").textContent = label;
  k.querySelector("b").innerHTML = value;
  k.querySelector("small").innerHTML = sub;
}

// ---------------- mode switching (toggle + warp transition) ----------------
const MODES = {
  memecoin: { glyph: "◎", title: "Quantling Memecoins", sub: "Solana memecoins · paper SOL", glow: "247,185,85" },
  crypto:   { glyph: "₿", title: "Quantling Crypto", sub: "Major coins · paper USDT",     glow: "212,175,55" },
};
const warp = $("#warp"), root = document.documentElement;
function setMode(mode) {
  if (typeof STAGE_THEME !== "undefined" && STAGE_THEME[mode]) Object.assign(STAGE_COLOR, STAGE_THEME[mode]);
  document.body.classList.remove("mode-memecoin", "mode-crypto");
  document.body.classList.add("mode-" + mode);
  $("#logo").textContent = MODES[mode].glyph;
  $("#mode-toggle").dataset.mode = mode;
}
function placeThumb() {
  const tog = $("#mode-toggle"), on = tog.querySelector(`button[data-mode="${tog.dataset.mode}"]`);
  tog.querySelectorAll("button").forEach(b => b.classList.toggle("on", b === on));
  if (!on) return;
  const th = tog.querySelector(".thumb");
  th.style.width = on.offsetWidth + "px";
  th.style.transform = `translateX(${on.offsetLeft}px)`;
}
function setWarp(mode) {
  const m = MODES[mode];
  warp.style.setProperty("--wg", m.glow);
  $("#warp-glyph").textContent = m.glyph; $("#warp-title").textContent = m.title; $("#warp-sub").textContent = m.sub;
}
function warpOrigin() {
  const r = $("#mode-toggle").getBoundingClientRect();
  const x = r.width ? r.left + r.width / 2 : innerWidth / 2, y = r.height ? r.top + r.height / 2 : 30;
  warp.style.setProperty("--wx", x + "px"); warp.style.setProperty("--wy", y + "px");
}
function toast(html, ms = 4500) {
  const t = $("#toast"); t.innerHTML = html; t.classList.add("show");
  clearTimeout(t._t); t._t = setTimeout(() => t.classList.remove("show"), ms);
}
let switching = false;
async function switchMode(target) {
  if (switching || !META.other || target === META.market) return;
  switching = true;
  const tog = $("#mode-toggle"); tog.dataset.mode = target; placeThumb();
  const url = META.other.url;
  const up = await fetch(url + "api/meta", { mode: "no-cors", cache: "no-store" }).then(() => true, () => false);
  if (!up) {
    setTimeout(() => { tog.dataset.mode = META.market; placeThumb(); }, 350);
    toast(`${MODES[target].title} isn't running. Start it with <code>./start.sh${target === "crypto" ? " crypto" : ""}</code>`);
    switching = false; return;
  }
  setWarp(target); warpOrigin();
  warp.className = "warp show"; void warp.offsetWidth; warp.classList.add("expand");
  setTimeout(() => { location.href = url + "#overview&sw=" + target; }, 1050);
}
document.querySelectorAll("#mode-toggle button").forEach(b => b.onclick = () => switchMode(b.dataset.mode));
window.addEventListener("resize", placeThumb);

// arriving from the other dashboard: start fully covered, then open the iris once data is drawn
const arriveMode = (location.hash.match(/sw=(\w+)/) || [])[1];
const arriveStart = performance.now();
if (arriveMode && MODES[arriveMode]) {
  setWarp(arriveMode);
  warp.className = "warp show full";
  root.classList.add("arriving");
  document.body.classList.add("mode-" + arriveMode);
} else {
  document.body.classList.add(location.port === "8051" ? "mode-crypto" : "mode-memecoin");
}
function arrive() {
  if (!root.classList.contains("arriving")) return;
  const wait = Math.max(0, 650 - (performance.now() - arriveStart));
  setTimeout(() => {
    root.classList.remove("arriving");
    document.querySelectorAll(".kpi, .dash .card").forEach((el, i) => el.style.setProperty("--d", (0.25 + i * 0.06) + "s"));
    root.classList.add("arrive");
    warpOrigin();
    warp.classList.remove("full"); void warp.offsetWidth; warp.classList.add("collapse");
    setTimeout(() => { warp.className = "warp"; root.classList.remove("arrive"); }, 1500);
  }, wait);
}

// ---------------- tabs ----------------
let activeTab = "overview";
// Memecoins: the Overview tab lives inside the Control Centre (one home tab). Crypto keeps its Overview tab.
const onOverview = () => activeTab === "overview" || (activeTab === "control" && !isCrypto());
document.querySelectorAll("nav button").forEach(b => b.onclick = () => {
  document.querySelectorAll("nav button").forEach(x => x.classList.toggle("active", x === b));
  document.querySelectorAll(".tab").forEach(x => x.classList.toggle("active", x.id === "tab-" + b.dataset.tab));
  activeTab = b.dataset.tab;
  history.replaceState(null, "", "#" + activeTab);
  setPageHead(activeTab);
  refresh();
});

// ---------------- page headers: every page says what it is in one line ----------------
const PAGES = {
  home: ["Today", "What the bot made, what needs your decision, and what it holds right now."],
  pnl: ["P/L by desk", "How each desk's paper balance moved. Honest P/L takes off the cost a real fill would have paid."],
  positions: ["Open positions", "Everything every desk holds. Sell closes a paper position at market."],
  trades: ["Trades", "Every buy and sell on every desk, newest first."],
  ladder: ["Strategy ladder", "Every strategy climbs the same steps: newbie, your Promote, candidate, lab, and live only if you choose."],
  newbies: ["Newbies", "Strategies that passed every research check, trading 12 h on their own paper desk before your call."],
  candidates: ["Candidates", "Strategies you promoted. They earn a lab slot in the main trader once their record holds up."],
  leaders: ["Leaderboard", "Desks ranked by what they made, how steadily, and whether they are fit to go live."],
  tokens: ["Tokens", "Coins the bot found, what the safety checks said, and which ones it trades."],
  live: ["Live wallet", "Real money. The wallet, its balance, and the kill switch."],
  migrate: ["Migrating", "Move a proven desk from paper to dry-run to live, one step at a time."],
  control: ["Controls", "Pause or resume trading, run research, restart workers, and watch the pipeline."],
  brain: ["Brain", "What the learning systems believe and how sure they are."],
  overview: ["Overview", "Equity, the live pipeline and recent activity."],
  desk: ["Desk", "One desk in detail."],
};
function setPageHead(tab) {
  const [t, d] = PAGES[tab] || ["", ""];
  const h = $("#page-h"); if (!h) return;
  h.hidden = !t; $("#page-t").textContent = t; $("#page-d").textContent = d;
}
function goTab(t) { const b = document.querySelector(`nav button[data-tab="${t}"]`); if (b && !b.hidden) b.click(); }
document.addEventListener("click", e => {
  const a = e.target.closest("#tab-home [data-go], #tab-home a[href^='#']");
  if (!a) return;
  e.preventDefault();
  goTab(a.dataset.go || a.getAttribute("href").slice(1));
});

// ---------------- Today (memecoins): the landing page ----------------
async function loadHome() {
  if (isCrypto()) return;
  const [p, ld, cc] = await Promise.all([api("/api/positions"), api("/api/grad/ladder").catch(() => null), api("/api/control").catch(() => null)]);
  const R = p.realized || {}, td = R.today || {}, all = R.all || {};
  const big = $("#hm-today");
  big.textContent = money(td.honest);
  big.className = "hm-big " + cls(td.honest);
  $("#hm-unit").textContent = MU();
  const n = td.n || 0, wr = n ? Math.round(100 * (td.wins || 0) / n) : 0;
  const dir = (td.honest || 0) >= 0 ? "Up" : "Down";
  $("#hm-line").textContent = n
    ? `${dir} ${money(Math.abs(td.honest)).replace(/^[+-]/, "")} ${MU()} today after real-world costs, over ${n} closed trades with ${wr}% winners. On paper it reads ${money(td.pnl)}.`
    : "No trades have closed today yet.";
  const fact = (k, v, c = "") => `<div><dt>${k}</dt><dd class="${c}">${v}</dd></div>`;
  $("#hm-facts").innerHTML =
    fact("Open now", `${p.n} position${p.n === 1 ? "" : "s"}, ${money(p.exposure_sol).replace(/^\+/, "")} ${MU()} in`) +
    fact("If sold now", money(p.honest_upnl_sol), cls(p.honest_upnl_sol)) +
    fact("All time, honest", `${money(all.honest)}${all.honest_pct != null ? ` <small>${signed(100 * all.honest_pct, 1)}% of ${all.staked.toFixed(0)} ${MU()} staked</small>` : ""}`, cls(all.honest)) +
    fact("You sold by hand today", `${(R.manual_today || {}).n || 0} trades, ${money((R.manual_today || {}).honest)}`, cls((R.manual_today || {}).honest));

  // needs you
  const need = [];
  if (cc && cc.control.pause_all) need.push(["warn", "All paper trading is paused.", "control", "Open controls"]);
  (cc ? cc.workers.filter(w => !w.up) : []).forEach(w => need.push(["bad", `The ${w.name} worker is down.`, "control", "Restart it"]));
  if (cc && cc.awaiting.length) need.push(["warn", `${cc.awaiting.length} newbie${cc.awaiting.length === 1 ? " has" : "s have"} finished 12 h and wait${cc.awaiting.length === 1 ? "s" : ""} for Promote or Drop.`, "newbies", "Decide"]);
  const strat = ld ? ld.strategies : [];
  const soon = strat.filter(x => x.stage === "newbie" && /^[0-2]\.\d h left/.test(x.detail || ""));
  if (soon.length) need.push(["info", `${soon.map(x => x.name).join(", ")} finish${soon.length === 1 ? "es" : ""} the newbie stage within 3 h. Promote early to keep ${soon.length === 1 ? "it" : "them"} trading.`, "newbies", "Review"]);
  const ready = strat.filter(x => x.stage === "candidate" && (x.detail || "").startsWith("ready"));
  if (ready.length) need.push(["info", `${ready.map(x => x.name).join(", ")} met the bar for a lab slot.`, "ladder", "Open ladder"]);
  if (ld && ld.strategies.every(x => x.stage !== "candidate")) need.push(["info", "No candidates yet, so nothing new can reach a lab slot. Promote a newbie that is doing well.", "newbies", "See newbies"]);
  const waiting = (p.limit_sells || []).length;
  if (waiting) need.push(["info", `${waiting} sell${waiting === 1 ? " is" : "s are"} waiting on a limit price.`, "positions", "See them"]);
  $("#hm-need").innerHTML = need.length
    ? need.map(([k, t, go, b]) => `<div class="hm-n hm-${k}"><p>${esc(t)}</p><button data-go="${go}">${b}</button></div>`).join("")
    : `<p class="hm-empty">Nothing needs you. Every worker is up and no decision is waiting.</p>`;
  const nb = $("#nav-need"); if (nb) nb.textContent = need.filter(x => x[0] !== "info").length || "";

  // ladder
  if (ld) {
    const by = {}; strat.forEach(x => by[x.stage] = (by[x.stage] || 0) + 1);
    const steps = [["newbie", "Newbies"], ["awaiting", "Your call"], ["candidate", "Candidates"], ["lab", "Lab"]];
    const top = strat.filter(x => x.stage !== "core").slice().sort((a, b) => (b.honest || 0) - (a.honest || 0)).slice(0, 5);
    $("#hm-ladder").innerHTML = `<ol class="hm-rungs">${steps.map(([k, l]) => `<li class="${!by[k] ? "empty" : k === "awaiting" ? "warn" : ""}"><b>${by[k] || 0}</b>${l}</li>`).join("")}</ol>
      <table class="hm-t"><tbody>${top.map(x => `<tr><td><b>${esc(x.id ? "#" + x.id : x.name)}</b></td><td class="muted">${esc(x.stage === "lab" ? "lab" : x.stage)}</td>
        <td class="r">${x.trades} trades</td><td class="r ${cls(x.honest)}">${money(x.honest)}</td></tr>`).join("")}</tbody></table>`;
  }
  // holding now
  const pos = p.positions.slice().sort((a, b) => (b.size_sol || 0) - (a.size_sol || 0)).slice(0, 8);
  $("#hm-pos").innerHTML = pos.length ? `<div class="strips">${pos.map(x => {
      const r = x.ret || 0, to = r >= 0 ? (x.take_profit ? Math.min(1, r / x.take_profit) : 0) : (x.stop_loss ? Math.min(1, -r / x.stop_loss) : 0);
      return `<div class="strip ${r >= 0 ? "up" : "dn"}"><b>${esc(x.symbol || "?")}</b><span class="muted">${esc(x.desk)} · ${Math.round(x.held_min)} min</span>
        <span class="strip-bar" title="${r >= 0 ? "share of the way to take profit" : "share of the way to the stop"}"><i style="width:${Math.round(100 * to)}%"></i></span>
        <span class="r ${cls(r)}">${signed(100 * r, 1)}%</span><span class="r ${cls(x.honest_upnl_sol)}">${money(x.honest_upnl_sol)}</span></div>`; }).join("")}</div>`
    : `<p class="hm-empty">Nothing open. The desks are waiting for a signal.</p>`;
  // just closed
  const rec = (p.recent || []).slice(0, 8);
  $("#hm-closed").innerHTML = rec.length ? `<table class="hm-t"><tbody>${rec.map(x => `<tr><td><b>${esc(x.symbol || "?")}</b></td><td class="muted">${esc(x.desk)}</td>
      <td class="muted">${esc((x.exit_reason || "").replace(/ \(.*$/, ""))}</td><td class="r ${cls(x.ret)}">${signed(100 * (x.ret || 0), 1)}%</td>
      <td class="r ${cls(x.honest_sol)}">${money(x.honest_sol)}</td></tr>`).join("")}</tbody></table>` : `<p class="hm-empty">Nothing has closed yet.</p>`;
}


// ---------------- overview ----------------
let lastStrats = {};
async function loadMetaBrain() {
  const v = await api("/api/metabrain");
  const pct = x => x == null ? "–" : (x >= 0 ? "+" : "") + (100 * x).toFixed(isCrypto() ? 2 : 1) + "%";
  const corr = x => x == null ? "–" : (x >= 0 ? "+" : "") + x.toFixed(2);
  const bar = x => { const w = Math.min(50, Math.abs(x || 0) * 50 / 0.4); return `<span class="mb-bar"><i class="${(x || 0) >= 0 ? "up" : "dn"}" style="width:${w}%;${(x || 0) >= 0 ? "left:50%" : `left:${50 - w}%`}"></i></span>`; };
  $("#meta-sub").textContent = v.why || "";
  const rowsH = (v.inputs || []).map(i => `<tr><td>${esc(i.label)}</td><td class="num">${corr(i.corr)}</td><td>${bar(i.corr)}</td>
     <td class="num">${pct(i.weight)}</td><td class="num">${i.used}</td><td><span class="mb-v v-${i.verdict.replace(/ /g, "-")}">${esc(i.verdict)}</span></td></tr>`).join("");
  const rec = (v.recent || []).map(r => `<tr><td>${esc(r.symbol || "")}</td><td>${esc(r.strategy)}</td><td class="num">${pct(r.pred)}</td>
     <td class="num">×${(r.mult || 1).toFixed(2)}${r.active ? "" : " <span class='muted'>(watching)</span>"}</td>
     <td class="num ${cls(r.pnl_sol)}">${r.status === "closed" ? pct(r.pnl_sol / r.size_sol) : "open"}</td></tr>`).join("");
  $("#meta").innerHTML = `<div class="mb-top">
      <div class="mb-stat"><b>${v.informed ?? v.n}</b><small>closed trades where a brain had a say (needs ${v.min_trades}) · ${v.n} in all</small></div>
      <div class="mb-stat"><b>${corr(v.skill)}</b><small>out-of-sample skill (needs +0.10)</small></div>
      <div class="mb-stat"><b class="${v.active ? "pos" : ""}">${v.active ? "acting" : "watching"}</b><small>${v.active ? "sizes buys ×0.5–1.5, skips clear losers" : "records its score on every buy"}</small></div></div>
    <div class="mb-grid"><table><thead><tr><th>Brain</th><th class="num">Link to results</th><th></th><th class="num">Weight / sd</th><th class="num">Trades</th><th>Verdict</th></tr></thead><tbody>${rowsH || `<tr><td colspan="6" class="muted">Needs 8 closed trades with inputs.</td></tr>`}</tbody></table>
    <table><thead><tr><th>Recent buy</th><th>Desk</th><th class="num">Predicted</th><th class="num">Size</th><th class="num">Result</th></tr></thead><tbody>${rec || `<tr><td colspan="5" class="muted">No scored buys yet.</td></tr>`}</tbody></table></div>`;
}

async function loadGuard() {
  const r = await api("/api/risk");
  const used = r.limit ? Math.max(0, -r.day_pnl) / r.limit : 0, ex = r.exposure / r.cap;
  const bar = (f, bad) => `<span class="g-bar"><i style="width:${Math.min(100, 100 * f).toFixed(0)}%" class="${bad ? "bad" : f > 0.7 ? "warn" : ""}"></i></span>`;
  const pct = x => x == null ? "–" : (100 * x).toFixed(2) + "%";
  const fl = r.fills, fills = fl.on ? `<span class="g-item"><b>Fills</b> Jupiter live quotes · ${fl.n ? `${fl.n} buys, avg cost ${pct(fl.buy_slip)} (old estimate ${pct(fl.model_slip)})${fl.sells ? ` · ${fl.sells} sells, avg ${pct(fl.sell_slip)}` : ""}` : "waiting for the first trade"}</span>` : "";
  $("#guard").className = "guard" + (r.paused ? " paused" : "");
  $("#guard").innerHTML = `<span class="g-title">Guardrails</span>
    <span class="g-item"><b>Today</b> <span class="${cls(r.day_pnl)}">${money(r.day_pnl)}</span> ${MU()}${r.limit ? ` of −${fmt(r.limit, DP())} ${UNIT} limit ${bar(used, r.paused)}` : " · no daily loss limit"}</span>
    <span class="g-item"><b>Exposure</b> ${fmt(mv(r.exposure), MDP())} / ${fmt(mv(r.cap), MDP())} ${MU()} ${bar(ex, ex >= 1)}</span>
    <span class="g-item"><b>One per coin</b> ${r.one_per_coin ? "on" : "off"}</span>${fills}
    ${r.paused ? `<span class="g-why">${esc(r.why)}</span>` : ""}`;
}

async function loadOverview() {
  const s = await api("/api/summary");
  s.strategies.forEach(x => colorFor(x.strategy));
  if (s.sol_usd) { const had = !!SOLUSD; SOLUSD = s.sol_usd; if (!had) syncCur(); }
  const pnl = s.realized + s.unrealized;
  const split = `<span class="pl-split">Realized <span class="kv ${cls(s.realized)}">${money(s.realized)}</span> · Unrealized <span class="kv ${cls(s.unrealized)}">${money(s.unrealized)}</span></span>`;
  const pctTxt = s.total_start ? `${signed(100 * pnl / s.total_start, 2)}%` : "";
  $("#k-equity").textContent = fmt(mv(s.total_start + pnl), 2) + " " + MU();  // start + realized + unrealized, same numbers as the P/L card
  $("#k-equity-sub").textContent = `started with ${fmt(mv(s.total_start), 2)} ${MU()}` + (inUsd() ? ` · 1 SOL = $${SOLUSD.toFixed(2)}` : "");
  $("#k-pnl").innerHTML = `<span class="${cls(pnl)}">${money(pnl)} ${MU()}</span>`;
  $("#k-pnl-sub").innerHTML = split + pctTxt;
  $("#k-open").textContent = s.open_positions;
  $("#k-tokens").textContent = s.tokens_seen;
  $("#k-tokens-sub").textContent = `${s.tokens_passed} passed · ${s.tokens_rejected} rejected`;
  if (isCrypto() && s.metrics) {
    const m = s.metrics, eqTot = s.total_equity || 1;
    $("#k-pnl-sub").innerHTML = split + `${pctTxt} · max drawdown ${fmt(m.max_drawdown, 2)} ${UNIT}`;
    setKpi(2, "Exposure", `${fmt(m.exposure, 0)} <span class="unit">${UNIT}</span>`,
      `${s.open_positions} open · ${(100 * m.exposure / eqTot).toFixed(1)}% of equity`);
    setKpi(3, "Win rate", m.win_rate == null ? "–" : (100 * m.win_rate).toFixed(0) + "%",
      `${m.closed} closed · profit factor ${m.profit_factor == null ? "–" : m.profit_factor.toFixed(2)} · avg ${m.avg_trade == null ? "–" : signed(m.avg_trade, 2)}`);
  }
  lastStrats = Object.fromEntries(s.strategies.map(x => [x.strategy, x]));
  loadGuard();
  if (false) $("#strat-table tbody").innerHTML = s.strategies.map(x => `
    <tr><td><i style="display:inline-block;width:9px;height:9px;border-radius:2px;background:${colorFor(x.strategy)};margin-right:8px"></i>${esc(x.strategy)}</td>
    <td class="num">${fmt(x.equity)}</td><td class="num ${cls(x.pnl)}">${signed(x.pnl)}</td>
    <td class="num">${x.closed}</td><td class="num">${x.win_rate == null ? "–" : (100 * x.win_rate).toFixed(0) + "%"}</td>
    <td class="num">${x.open}</td></tr>`).join("") || `<tr><td colspan="6" class="muted">No data yet. Start the demo or the bot.</td></tr>`;
  if ($("#eq-chart").offsetParent || isCrypto()) await loadEqChart();
}
const EQ_HIDE = new Set(JSON.parse(localStorage.getItem("eqHide") || "[]"));
const EQ_SMALL = 0.05;  // SOL: a desk that moved less than this in the chart's window counts as quiet
let EQ_ALL = localStorage.getItem("eqAll") === "1";
async function loadEqChart() {
  const eq = await api("/api/equity?minutes=" + $("#eq-range").value);
  if (inUsd()) {  // same chart, in dollars
    for (const k in eq.series || {}) { const v = eq.series[k]; v.pts = v.pts.map(p => [p[0], mv(p[1])]); v.open = mv(v.open); v.realized = mv(v.realized); }
    eq.total = (eq.total || []).map(p => [p[0], mv(p[1])]);
  }
  if (!isCrypto()) { HON = await api("/api/honest").catch(() => HON); pnlHonestBar(); }
  const all = eq.series || {};
  // desks that barely moved in this window (|P/L| under EQ_SMALL, nothing open) are folded away unless asked for:
  // dozens of retired lab desks drew flat lines stacked on zero
  const small = k => !isCrypto() && Math.abs(all[k].pts.at(-1)[1]) < mv(EQ_SMALL) && !all[k].open;
  const shown = k => !EQ_HIDE.has(k) && (EQ_ALL || !small(k));
  drawLineChart($("#eq-chart"), { ...eq, series: Object.fromEntries(Object.entries(all).filter(([k]) => shown(k))) });
  eq.series = all;
  const ser = eq.series || {}, ks = Object.keys(ser).sort((a, b) => ser[b].pts.at(-1)[1] - ser[a].pts.at(-1)[1]);
  const tot = eq.total && eq.total.length ? eq.total.at(-1)[1] : 0;
  const nSmall = ks.filter(small).length;
  $("#eq-legend").innerHTML = (ks.length > 1 ? `<span class="lg-total"><i style="background:var(--text)"></i>All desks <b class="${cls(tot)}">${signed(tot, MDP())}</b></span>` : "") +
    ks.filter(k => EQ_ALL || !small(k)).map(k => { const v = ser[k].pts.at(-1)[1]; return `<span data-eqk="${esc(k)}" class="${EQ_HIDE.has(k) ? "eq-off" : ""}" title="${ser[k].trades} closed in this window · open ${signed(ser[k].open, MDP())} · click to show/hide"><i style="background:${colorFor(k)}"></i>${esc(k)} <b class="${cls(v)}">${signed(v, MDP())}</b></span>`; }).join("") +
    (nSmall ? `<button class="cc-mini eq-more" data-eqall="1">${EQ_ALL ? "hide" : "show"} ${nSmall} quiet desk${nSmall === 1 ? "" : "s"}</button>` : "");
}
$("#eq-range").onchange = () => loadEqChart().catch(() => {});
$("#eq-legend").addEventListener("click", e => {
  if (e.target.closest("[data-eqall]")) {
    EQ_ALL = !EQ_ALL; localStorage.setItem("eqAll", EQ_ALL ? "1" : "0");
    return loadEqChart().catch(() => {});
  }
  const k = e.target.closest("[data-eqk]")?.dataset.eqk;
  if (!k) return;
  EQ_HIDE.has(k) ? EQ_HIDE.delete(k) : EQ_HIDE.add(k);
  localStorage.setItem("eqHide", JSON.stringify([...EQ_HIDE]));
  loadEqChart().catch(() => {});
});

function niceTicks(lo, hi, n = 4) {
  const span = hi - lo || 1, raw = span / n, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(s => s >= raw) || raw;
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-12; v += step) out.push(+v.toFixed(10));
  return { out, step };
}

function drawLineChart(el, data) {
  const W = el.clientWidth || 900, H = el.clientHeight || 280, P = { l: 50, r: 10, t: 8, b: 22 };
  const S = data.series || {}, names = Object.keys(S);
  if (!names.length) { el.innerHTML = `<div class="muted" style="padding:20px">No trades in this window yet.</div>`; return; }
  const x0 = data.since, x1 = data.now;
  const vals = [0, ...data.total.map(p => p[1]), ...names.flatMap(k => S[k].pts.map(p => p[1]))];
  let y0 = Math.min(...vals), y1 = Math.max(...vals);
  const pad = (y1 - y0) * 0.12 || 0.5; y0 -= pad; y1 += pad;
  const X = x => P.l + (x - x0) / (x1 - x0) * (W - P.l - P.r);
  const Y = y => P.t + (1 - (y - y0) / (y1 - y0)) * (H - P.t - P.b);
  const dp = isCrypto() || inUsd() ? (y1 - y0 < 5 ? 2 : 0) : (y1 - y0 < 0.5 ? 2 : 1);
  let g = "";
  const { out: ticks } = niceTicks(y0, y1, 4);
  for (const v of ticks) {
    const y = Y(v);
    g += `<line x1="${P.l}" x2="${W - P.r}" y1="${y}" y2="${y}" stroke="var(--line)" stroke-dasharray="${v === 0 ? "" : "2 4"}" ${v === 0 ? 'stroke-width="1.2" stroke-opacity="1"' : 'stroke-opacity=".7"'}/>` +
      `<text x="${P.l - 7}" y="${y + 4}" fill="var(--muted)" font-size="10.5" text-anchor="end">${v === 0 ? "0" : (v > 0 ? "+" : "") + v.toFixed(dp)}</text>`;
  }
  const span = x1 - x0, opts = { hour: "2-digit", minute: "2-digit", hour12: false };
  for (let i = 0; i <= 4; i++) {
    const v = x0 + span * i / 4, d = new Date(v * 1000);
    const lab = span > 2 * 86400 ? d.toLocaleDateString([], { weekday: "short" }) + " " + d.toLocaleTimeString([], opts) : d.toLocaleTimeString([], opts);
    g += `<text x="${X(v)}" y="${H - 5}" fill="var(--muted)" font-size="10.5" text-anchor="${i === 0 ? "start" : i === 4 ? "end" : "middle"}">${i === 4 ? "now" : lab}</text>`;
  }
  // step lines: P/L only changes when a trade closes; the last stretch (dashed) adds open positions at today's prices
  const path = pts => {
    let d = `M${X(pts[0][0]).toFixed(1)} ${Y(pts[0][1]).toFixed(1)}`;
    for (let i = 1; i < pts.length - 1; i++) d += `H${X(pts[i][0]).toFixed(1)}V${Y(pts[i][1]).toFixed(1)}`;
    return d;
  };
  const tail = pts => { const a = pts[pts.length - 2], b = pts[pts.length - 1];
    return `M${X(a[0]).toFixed(1)} ${Y(a[1]).toFixed(1)}H${X(b[0]).toFixed(1)}` + (Math.abs(b[1] - a[1]) > 1e-12 ? `V${Y(b[1]).toFixed(1)}` : ""); };
  const order = names.sort((a, b) => S[a].pts.at(-1)[1] - S[b].pts.at(-1)[1]);
  for (const k of order) {
    const c = colorFor(k), pts = S[k].pts;
    g += `<path d="${path(pts)}" fill="none" stroke="${c}" stroke-width="1.6" stroke-opacity=".85" stroke-linejoin="round"/>` +
      `<path d="${tail(pts)}" fill="none" stroke="${c}" stroke-width="1.6" stroke-opacity=".85" stroke-dasharray="3 3"/>` +
      `<circle cx="${X(x1)}" cy="${Y(pts.at(-1)[1])}" r="2.6" fill="${c}"/>`;
  }
  const T = data.total;
  if (names.length > 1) {
    g += `<path d="${path(T)}" fill="none" stroke="var(--text)" stroke-width="2.4" stroke-linejoin="round"/>` +
      `<path d="${tail(T)}" fill="none" stroke="var(--text)" stroke-width="2.4" stroke-dasharray="4 3"/>` +
      `<circle cx="${X(x1)}" cy="${Y(T.at(-1)[1])}" r="3.2" fill="var(--text)"/>`;
  }
  g += `<line id="eq-x" x1="0" x2="0" y1="${P.t}" y2="${H - P.b}" stroke="var(--muted)" stroke-opacity=".6" visibility="hidden"/>`;
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}">${g}</svg><div class="eq-tip" hidden></div>`;
  // hover: value of every line at that moment
  const svg = el.querySelector("svg"), tip = el.querySelector(".eq-tip"), xl = el.querySelector("#eq-x");
  const at = (pts, t) => { let v = pts[0][1]; for (let i = 1; i < pts.length - 1 && pts[i][0] <= t; i++) v = pts[i][1]; return t >= x1 - 1 ? pts.at(-1)[1] : v; };
  svg.onmousemove = e => {
    const r = svg.getBoundingClientRect(), px = (e.clientX - r.left) * W / r.width;
    if (px < P.l || px > W - P.r) { svg.onmouseleave(); return; }
    const t = x0 + (px - P.l) / (W - P.l - P.r) * span, isNow = t >= x1 - span * 0.01;
    xl.setAttribute("x1", px); xl.setAttribute("x2", px); xl.setAttribute("visibility", "visible");
    const rowsH = [...(names.length > 1 ? [["All desks", "var(--text)", at(T, isNow ? x1 : t)]] : []),
      ...[...order].reverse().map(k => [k, colorFor(k), at(S[k].pts, isNow ? x1 : t)])];
    tip.innerHTML = `<b>${isNow ? "now (incl. open)" : new Date(t * 1000).toLocaleTimeString([], opts)}</b>` +
      rowsH.map(([k, c, v]) => `<div><i style="background:${c}"></i>${esc(k)}<span class="${cls(v)}">${signed(v, MDP())}</span></div>`).join("");
    tip.hidden = false;
    const left = (e.clientX - r.left) / r.width * el.clientWidth;
    tip.style.left = (left > el.clientWidth / 2 ? left - tip.offsetWidth - 12 : left + 12) + "px";
  };
  svg.onmouseleave = () => { tip.hidden = true; xl.setAttribute("visibility", "hidden"); };
}

// ---------------- trades / tokens / tuning ----------------
const sideTag = r => r && r.side === "short" ? ` <span class="pill short" title="paper short: sold first, bought back later">SHORT</span>`
  : (isCrypto() ? ` <span class="pill long">LONG</span>` : "");
async function loadTrades() {
  const rows = await api("/api/trades?limit=200&status=" + $("#trade-filter").value + "&desks=" + ($("#trade-desks")?.value || "all"));
  const hon = !isCrypto();
  $("#th-honest").hidden = !hon;
  $("#trade-table tbody").innerHTML = rows.map(r => {
    const px = r.status === "open" ? r.last_price : r.exit_price;
    const ret = px && r.entry_price ? (px / r.entry_price - 1) * (r.side === "short" ? -1 : 1) : null;
    return `<tr><td>${t(r.exit_ts || r.entry_ts)}</td><td><i class="op-dot" style="background:${colorFor(r.strategy)}"></i>${esc(r.strategy)}</td><td><b>${esc(r.symbol)}</b>${sideTag(r)}</td>
      <td><span class="pill ${r.status}">${r.status}</span></td><td class="num">${fmt(r.size_sol, 2)}</td>
      <td class="num ${cls(r.ev)}" title="${evTip(r.ev_detail)}">${r.ev == null ? "–" : signed(100 * r.ev, RP()) + "%"}</td>
      <td class="num ${cls(ret)}">${ret == null ? "–" : signed(100 * ret, RP()) + "%"}</td>
      <td class="num ${cls(r.pnl_sol)}">${money(r.pnl_sol)}</td>${hon ? `<td class="num ${cls(r.honest_sol)}">${r.honest_sol == null ? "–" : money(r.honest_sol)}</td>` : ""}
      <td>${esc(r.exit_reason || "")}</td></tr>`;
  }).join("") || `<tr><td colspan="10" class="muted">No trades yet.</td></tr>`;
}
$("#trade-filter").onchange = loadTrades;
if ($("#trade-desks")) $("#trade-desks").onchange = loadTrades;
function evTip(d) {
  if (!d) return "";
  try { d = JSON.parse(d); } catch (e) { return ""; }
  const p = x => x == null ? "–" : (100 * x).toFixed(1) + "%";
  return esc(`win ${p(d.p)} × ${p(d.win)} − loss ${p(1 - d.p)} × ${p(d.loss)} − costs ${p(d.cost)}${d.news ? ` + news ${p(d.news)}` : ""} · from ${(d.n || 0).toFixed(1)} similar trades`);
}

function rangeBar(lo, hi, p) {
  if (!lo || !hi || hi <= lo || p == null) return "–";
  const k = Math.max(0, Math.min(1, (p - lo) / (hi - lo)));
  return `<div class="rng" title="24h low ${px(lo)} · high ${px(hi)}"><i style="left:calc(${(100 * k).toFixed(1)}% - 2px)"></i></div>`;
}
async function loadTokens() {
  const rows = await api("/api/tokens?limit=100");
  if (isCrypto()) {
    $("#tab-tokens h2").textContent = "Coin universe · ranked by 24h volume";
    $("#token-table thead").innerHTML = `<tr><th>#</th><th>Coin</th><th>Price</th><th>1h</th><th>24h</th><th>24h volume</th><th>24h range</th><th>Result</th><th>Why</th></tr>`;
    $("#token-table tbody").innerHTML = rows.map(r => `<tr><td class="num muted">${r.rank ?? "–"}</td><td><b>${esc(r.symbol)}</b></td>
      <td class="num">${px(r.price)}</td><td class="num ${cls(r.change_h1)}">${pct(r.change_h1)}</td><td class="num ${cls(r.change_24h)}">${pct(r.change_24h)}</td>
      <td class="num">${usdM(r.vol_24h)}</td><td>${rangeBar(r.low_24h, r.high_24h, r.price)}</td>
      <td><span class="pill ${r.status}">${r.status === "passed" ? "watching" : r.status}</span></td><td class="muted">${esc(r.rug_flags.join(", "))}</td></tr>`).join("")
      || `<tr><td colspan="9" class="muted">No coins yet.</td></tr>`;
    return;
  }
  $("#token-table tbody").innerHTML = rows.map(r => `<tr><td>${ago(r.first_seen)}</td><td><b>${esc(r.symbol)}</b></td><td>${esc(r.source)}</td>
    <td class="num">${usd(r.liquidity_usd)}</td><td class="num">${usd(r.volume_5m_usd)}</td>
    <td><span class="pill ${r.status}">${r.status}</span></td><td class="muted">${esc(r.rug_flags.join(", "))}</td></tr>`).join("")
    || `<tr><td colspan="7" class="muted">No tokens yet.</td></tr>`;
}

async function loadTuning() {
  const [L, rows] = await Promise.all([api("/api/learning"), api("/api/params?limit=300")]);
  const pct = v => v == null ? "–" : signed(100 * v, 2) + "%";
  const crypto = isCrypto();

  // capital allocation
  $("#alloc").innerHTML = Object.entries(L.weights).map(([s, w]) => {
    const x = Math.min(100, w.weight / 2 * 100);
    return `<div class="alloc-row"><span class="alloc-name"><i style="background:${colorFor(s)}"></i>${esc(s)}</span>
      <span class="alloc-bar"><b style="width:${x}%;background:${colorFor(s)}"></b><em></em></span>
      <span class="alloc-w ${w.weight > 1.005 ? "pos" : w.weight < 0.995 ? "neg" : ""}">×${w.weight.toFixed(2)}</span>
      <span class="muted alloc-meta">${w.n ? `${w.n} trade${w.n === 1 ? "" : "s"} · avg ${pct(w.mean_ret)}` : "no trades yet"}</span></div>`;
  }).join("") + `<div class="muted" style="margin-top:8px">×1.00 = normal size (the tick mark). Few trades count for little, so sizes move slowly. Losing desks shrink; nothing grows from losses.</div>`;

  // regime (crypto) or promotion rules (memecoin)
  const c = L.config;
  const rules = `<ol class="rules">
      <li>Recent data is cut into <b>${c.segments}</b> time slices. The newest <b>${c.holdout}</b> are hidden from the search.</li>
      <li>Candidates start from the <b>${c.memory}</b> best remembered settings, plus tweaks and a few random picks.</li>
      <li>Ranked by consistency across slices (average minus spread), not one lucky stretch.</li>
      <li>Goes live only if it beats current settings on <b>each</b> hidden slice.</li>
      <li>After <b>${c.rollback_min}</b> live trades, if it loses money and trails the version before it, it is rolled back.</li></ol>`;
  if (crypto && L.regime) {
    const r = L.regime, er = r.efficiency;
    $("#side-h").textContent = "Market regime";
    $("#side-sub").textContent = `${r.symbol}, last ${r.lookback_min} min`;
    $("#side").innerHTML = `<div class="regime"><span class="regime-tag ${r.regime || ""}">${r.regime ? r.regime.toUpperCase() : "WAITING"}</span>
      <div class="regime-meter"><b style="width:${er == null ? 0 : Math.min(100, er * 100)}%"></b><em style="left:${r.threshold * 100}%"></em></div>
      <div class="muted">Trend strength ${er == null ? "–" : er.toFixed(2)} (trend at ${r.threshold}+). Each desk keeps separate settings for trend and range markets and uses the set for the market it is in.</div></div>` + rules;
  } else if (!crypto && L.regime) {
    const r = L.regime;
    $("#side-h").textContent = "Market mood";
    $("#side-sub").textContent = `pump.fun graduations, last ${r.window_h} h`;
    $("#side").innerHTML = `<div class="regime"><span class="regime-tag ${r.mood === "hot" ? "trend" : "range"}">${r.mood.toUpperCase()}</span>
      <div class="regime-meter"><b style="width:${Math.min(100, 50 * r.ratio)}%"></b><em style="left:50%"></em></div>
      <div class="muted">${r.now} coins graduated in the last ${r.window_h} h vs ${Math.round(r.usual)} usually (median of the last ${r.base_h} h). Each desk keeps separate settings for hot and cold markets once tuning finds better ones, and uses the set for the market it is in.</div></div>` + rules;
  } else {
    $("#side-h").textContent = "How settings go live";
    $("#side-sub").textContent = "";
    $("#side").innerHTML = rules;
  }

  // live scorecard
  const kindTxt = { promote: "promoted", rollback: "rollback", baseline: "starting" };
  $("#ledger").innerHTML = L.ledger.length ? `<table><thead><tr><th>Went live</th><th>Desk</th><th>Market</th><th>How</th>
      <th>Trades</th><th>Win rate</th><th>Avg / trade</th><th>P/L (${UNIT})</th><th>Status</th></tr></thead><tbody>
    ${L.ledger.slice(0, 20).map(r => `<tr title="${esc(Object.entries(r.params).map(([k, v]) => `${k}=${v}`).join("  "))}">
      <td>${t(r.ts)}</td><td><span style="color:${colorFor(r.strategy)}">●</span> ${esc(r.strategy)}</td>
      <td class="muted">${esc(r.regime || "any")}</td>
      <td><span class="pill ${r.kind}">${kindTxt[r.kind] || esc(r.kind)}</span></td>
      <td class="num">${r.live.n}${r.live.open ? ` <span class="muted">+${r.live.open} open</span>` : ""}</td>
      <td class="num">${r.live.win_rate == null ? "–" : (100 * r.live.win_rate).toFixed(0) + "%"}</td>
      <td class="num ${cls(r.live.mean_ret)}">${pct(r.live.mean_ret)}</td>
      <td class="num ${cls(r.live.pnl)}">${r.live.n ? signed(r.live.pnl, DP()) : "–"}</td>
      <td><span class="pill st-${r.status.replace(" ", "-")}">${r.status}</span></td></tr>`).join("")}
    </tbody></table>` : `<div class="muted">No settings have gone live yet.</div>`;

  // tuning runs
  const bars = d => {
    if (!d || !d.slices_in) return "";
    const all = [...d.slices_in, ...d.slices_out, ...d.cur_in, ...d.cur_out].map(Math.abs);
    const m = Math.max(0.5, ...all), H = 14, bw = 5, gap = 3;
    const ys = v => Math.max(1, Math.abs(v) / m * H);
    let x = 0, g = "";
    const pair = (v, cv, out) => {
      g += `<rect x="${x}" y="${cv >= 0 ? H - ys(cv) : H}" width="${bw - 1}" height="${ys(cv)}" fill="#4a5163"/>`;
      g += `<rect x="${x + bw}" y="${v >= 0 ? H - ys(v) : H}" width="${bw - 1}" height="${ys(v)}" fill="${v >= 0 ? "var(--good)" : "var(--bad)"}" opacity="${out ? 1 : .7}"/>`;
      x += 2 * bw + gap;
    };
    d.slices_in.forEach((v, i) => pair(v, d.cur_in[i], false));
    g += `<line x1="${x - 1}" x2="${x - 1}" y1="0" y2="${2 * H}" stroke="var(--muted)" stroke-dasharray="2 2"/>`; x += 3;
    d.slices_out.forEach((v, i) => pair(v, d.cur_out[i], true));
    return `<svg width="${x}" height="${2 * H}" class="slices"><line x1="0" x2="${x}" y1="${H}" y2="${H}" stroke="var(--line)"/>${g}</svg>`;
  };
  const by = {};
  rows.filter(r => r.kind !== "baseline" && r.kind !== "rollback").forEach(r => (by[r.strategy] ??= []).push(r));
  $("#tuning").innerHTML = Object.entries(by).map(([s, list]) => `
    <h3 class="tune-h"><i style="background:${colorFor(s)}"></i>${esc(s)}</h3>
    <table><thead><tr><th>Time</th><th>Market</th><th>Slices</th><th>Consistency</th><th>Unseen score</th><th>Overfit gap</th><th>Result</th><th>Why</th></tr></thead><tbody>
    ${list.slice(0, 10).map(r => { const d = r.detail; return `<tr title="${esc(Object.entries(r.params).map(([k, v]) => `${k}=${v}`).join("  "))}"><td>${t(r.ts)}</td>
      <td class="muted">${esc(r.regime || "any")}</td>
      <td>${bars(d)}</td>
      <td class="num">${d ? `${fmt(d.robust, 2)} <span class="muted">vs ${fmt(d.cur_robust, 2)}</span>` : fmt(r.train_score, 2)}</td>
      <td class="num ${cls(r.test_score)}">${fmt(r.test_score, 2)}${d ? ` <span class="muted">vs ${fmt(d.cur_out.reduce((a, b) => a + b, 0), 2)}</span>` : ""}</td>
      <td class="num ${d && d.overfit_gap > 1 ? "neg" : ""}">${d ? fmt(d.overfit_gap, 2) : "–"}</td>
      <td><span class="pill ${r.promoted ? "promoted" : "kept"}">${r.promoted ? "promoted" : "kept current"}</span></td>
      <td class="muted why">${d ? esc(d.why) : "older run (single split)"}</td></tr>`; }).join("")}
    </tbody></table>`).join("") || `<div class="muted">No tuning runs yet.</div>`;
}

// ---------------- live diagram ----------------
const NW = 204, NH = 108, VB_H = 336;
const NODES = {
  sources:   { x: 20,   y: 42,  title: "Data sources",   sub: "DexScreener · Gecko · pump.fun" },
  collector: { x: 284,  y: 42,  title: "Collector",      sub: "stores price, volume, liquidity" },
  filter:    { x: 548,  y: 42,  title: "Safety filters", sub: "rug and honeypot checks" },
  strategy:  { x: 812,  y: 42,  title: "Strategies",     sub: "look for entry signals" },
  wallet:    { x: 1076, y: 42,  title: "Paper wallet",   sub: "simulated buys and sells" },
  rejected:  { x: 548,  y: 196, title: "Rejected",       sub: "unsafe tokens dropped", h: 84 },
  optimizer: { x: 812,  y: 206, title: "Self-tuning",    sub: "retunes strategy settings" },
  rescreen:  { x: 284,  y: 206, title: "Re-screen",      sub: "second look + RugCheck" },
};
const mid = (n, side) => {
  const N = NODES[n], h = N.h || NH;
  return { r: [N.x + NW, N.y + h / 2], l: [N.x, N.y + h / 2], b: [N.x + NW / 2, N.y + h], t: [N.x + NW / 2, N.y] }[side];
};
const EDGES = {
  "sources>collector":  { d: () => line(mid("sources", "r"), mid("collector", "l")), label: "new pairs" },
  "collector>filter":   { d: () => line(mid("collector", "r"), mid("filter", "l")), label: "tokens" },
  "filter>strategy":    { d: () => line(mid("filter", "r"), mid("strategy", "l")), label: "safe" },
  "strategy>wallet":    { d: () => line(mid("strategy", "r"), mid("wallet", "l")), label: "buy" },
  "filter>rejected":    { d: () => line(mid("filter", "b"), mid("rejected", "t")), label: "unsafe" },
  "rejected>rescreen":  { d: () => { const [x, y] = mid("rejected", "l"), [x2, y2] = mid("rescreen", "r"); return `M${x} ${y} L${x - 30} ${y} L${x - 30} ${y2} L${x2} ${y2}`; }, label: "" },
  "rescreen>collector": { d: () => line(mid("rescreen", "t"), mid("collector", "b")), label: "revived" },
  "wallet>optimizer":   { d: () => { const [x, y] = mid("wallet", "b"), [x2, y2] = mid("optimizer", "r"); return `M${x} ${y} L${x} ${y2} L${x2} ${y2}`; }, label: "trade results", loop: true },
  "optimizer>strategy": { d: () => line(mid("optimizer", "t"), mid("strategy", "b")), label: "better settings", loop: true },
  "wallet>floor":       { d: () => { const x = NODES.wallet.x + NW - 34, y = NODES.wallet.y + NH; return `M${x} ${y} L${x} ${VB_H}`; }, label: "positions", floor: true },
};
function line(a, b) { return `M${a[0]} ${a[1]} L${b[0]} ${b[1]}`; }

const EVENT_ROUTE = {
  "sources:fetch":     ["sources>collector", "#4cc9f0"],
  "collector:store":   ["collector>filter", "#9b8cff"],
  "filter:pass":       ["filter>strategy", "#3ddc97"],
  "filter:reject":     ["filter>rejected", "#ff6b6b"],
  "strategy:signal":   ["strategy>wallet", "#ffc857"],
  "wallet:close":      ["wallet>optimizer", null],
  "wallet:open":       ["wallet>floor", "#4cc9f0"],
  "optimizer:promote": ["optimizer>strategy", "#ffc857"],
  "rescreen:check":    ["rejected>rescreen", "#f472b6"],
  "rescreen:bury":     ["rejected>rescreen", "#5a6378"],
  "rescreen:revive":   ["rescreen>collector", "#3ddc97"],
};
const STAGE_COLOR = { sources: "#4cc9f0", collector: "#9b8cff", filter: "#3ddc97", strategy: "#ffc857", wallet: "#e6e9ef", optimizer: "#ff9f6b", rescreen: "#f472b6" };
const STAGE_THEME = {
  memecoin: { sources: "#4cc9f0", collector: "#7dd3fc", filter: "#67e8f9", strategy: "#f7b955", wallet: "#fff7e6", optimizer: "#fb923c", rescreen: "#fcd34d" },
  crypto:   { sources: "#f5e6b8", collector: "#e8cf7a", filter: "#d4af37", strategy: "#f3d77a", wallet: "#fffaf0", optimizer: "#b87333", rescreen: "#c9a227" },
};

function svg(tag, attrs = {}, parent) {
  const el = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  if (parent) parent.appendChild(el);
  return el;
}

const nodeEls = {}, edgeEls = {};
function buildDiagram() {
  const root = $("#diagram");
  root.innerHTML = "";
  svg("text", { x: 20, y: 24, class: "group-label" }, root).textContent = isCrypto() ? "Pipeline: every coin flows left to right" : "Pipeline: every new token flows left to right";
  svg("text", { x: 1036, y: 330, class: "group-label", "text-anchor": "end" }, root).textContent = "Learning loop";
  root.setAttribute("viewBox", `0 0 1300 ${VB_H}`);
  const edges = svg("g", {}, root);
  for (const [id, e] of Object.entries(EDGES)) {
    const p = svg("path", { d: e.d(), class: "edge " + (e.loop ? "loop" : "flow") + (e.floor ? " to-floor" : "") }, edges);
    if (e.loop) p.classList.add("flow");
    edgeEls[id] = p;
    const len = p.getTotalLength(), pt = p.getPointAtLength(len / 2);
    const vertical = Math.abs(p.getPointAtLength(0).x - p.getPointAtLength(len).x) < 2;
    const lab = svg("text", { x: pt.x + (vertical ? 8 : 0), y: pt.y - (vertical ? 0 : 8), class: "edge-label", "text-anchor": vertical ? "start" : "middle" }, edges);
    lab.textContent = e.label;
  }
  for (const [id, n] of Object.entries(NODES)) {
    const h = n.h || NH;
    const g = svg("g", { class: "node", transform: `translate(${n.x},${n.y})` }, root);
    const col = STAGE_COLOR[id] || "#ff6b6b";
    svg("rect", { class: "box", width: NW, height: h, rx: 10, style: `stroke:${col}40` }, g);
    svg("rect", { class: "glow", width: NW, height: 30, rx: 10, fill: `url(#ng-${id})` }, g);
    const lg = svg("linearGradient", { id: `ng-${id}`, x1: 0, y1: 0, x2: 0, y2: 1 }, g);
    svg("stop", { offset: 0, "stop-color": col, "stop-opacity": .14 }, lg); svg("stop", { offset: 1, "stop-color": col, "stop-opacity": 0 }, lg);
    svg("rect", { width: 3, height: h - 20, x: 0, y: 10, rx: 1.5, fill: col }, g);
    svg("text", { x: 14, y: 22, class: "title" }, g).textContent = n.title;
    svg("text", { x: 14, y: 37, class: "sub" }, g).textContent = n.sub;
    const dot = svg("circle", { cx: NW - 14, cy: 17, r: 4.5, class: "dot-offline" }, g);
    const big = svg("text", { x: 14, y: 66, class: "big", style: `fill:${id === "rejected" ? "#ff8a8a" : "#eef1f6"}` }, g); big.textContent = "0";
    const small = svg("text", { x: 14, y: 82, class: "small" }, g);
    const last = svg("text", { x: 14, y: 99, class: "last" }, g);
    const title = svg("title", {}, g);
    nodeEls[id] = { g, dot, big, small, last, title };
  }
}

function flash(stage) {
  if (stage === "floor") {
    const f = $("#floor-sec"); f.classList.remove("hit"); void f.offsetWidth; f.classList.add("hit");
    return;
  }
  const n = nodeEls[stage]; if (!n) return;
  n.g.classList.add("flash");
  clearTimeout(n._t); n._t = setTimeout(() => n.g.classList.remove("flash"), 450);
}

function particle(edgeId, color, onDone) {
  const path = edgeEls[edgeId]; if (!path || document.hidden) return onDone?.();
  const len = path.getTotalLength();
  const c = svg("circle", { r: 5, fill: color, class: "particle", style: `color:${color}` }, $("#diagram"));
  const dur = 500 + len * 2.2, start = performance.now();
  (function step(now) {
    const k = Math.min(1, (now - start) / dur), e = k < .5 ? 2 * k * k : 1 - Math.pow(-2 * k + 2, 2) / 2;
    const p = path.getPointAtLength(e * len);
    c.setAttribute("cx", p.x); c.setAttribute("cy", p.y);
    if (k < 1) requestAnimationFrame(step); else { c.remove(); onDone?.(); }
  })(start);
}

function truncate(s, n = 30) { return s.length > n ? s.slice(0, n - 1) + "…" : s; }

// ---------------- live feed: Key / Trades / Signals / All, coin search, pause that holds events ----------------
const FEED_NOISE = new Set(["rescreen:check", "rescreen:bury", "filter:reject", "filter:pass", "strategy:signal",
  "strategy:skip", "optimizer:keep", "optimizer:start"]);
const RETRY_NOISE = /failed \(try \d+\)(?!.*gave up)/;  // a sell retry that will be retried again: only the outcome matters
const isKeyEv = ev => !["sources", "collector", "tracker"].includes(ev.stage) && !FEED_NOISE.has(`${ev.stage}:${ev.kind}`)
  && !(ev.stage === "executor" && RETRY_NOISE.test(ev.message || ""));
const FEED_VIEWS = { key: isKeyEv, trades: ev => ev.stage === "wallet", signals: ev => ev.stage === "strategy" || ev.stage === "filter", all: () => true };
const FEED = { key: [], all: [], view: localStorage.getItem("q-feed") || "key", q: "", held: 0, max: 150 };
const feedSrc = () => FEED.view === "key" || FEED.view === "trades" ? FEED.key : FEED.all;
const feedMatch = ev => FEED_VIEWS[FEED.view](ev) && (!FEED.q || `${ev.message} ${ev.mint || ""}`.toLowerCase().includes(FEED.q));
function coinUrl(mint) {
  if (!mint) return null;
  return isCrypto() ? `https://www.binance.com/en/trade/${mint.replace(/USDT$/, "")}_USDT` : `https://dexscreener.com/solana/${mint}`;
}
function coinA(sym, mint) {
  const u = coinUrl(mint);
  return u ? `<a class="coin" href="${esc(u)}" target="_blank" rel="noopener">${esc(sym)}</a>` : `<b>${esc(sym)}</b>`;
}
function feedBody(ev) {
  let m;
  if (ev.stage === "wallet" && ev.kind === "open" && (m = ev.message.match(/^Paper BUY ([\d.]+) (\S+) of (.+?) \((.+?), ×([\d.]+)(.*)\)$/))) {
    const amt = inUsd() && m[2] === "SOL" ? usd(+m[1] * SOLUSD) : `${m[1]} ${m[2]}`;
    return `<span class="ftag buy">BUY</span>${coinA(m[3], ev.mint)} <span class="fx">${esc(amt)}</span> <span class="muted">${esc(m[4])}${+m[5] !== 1 ? " ×" + esc(m[5]) : ""}${esc(m[6])}</span>`;
  }
  if (ev.stage === "wallet" && ev.kind === "close" && (m = ev.message.match(/^Paper SELL (.+?) \((.+)\) ([+-][\d.]+) (\S+)(?: ([+-][\d.]+)%)?(?: · (.+))?$/))) {
    const p = +m[3], amt = inUsd() && m[4] === "SOL" ? (p >= 0 ? "+" : "-") + usd(Math.abs(p * SOLUSD)) : `${m[3]} ${m[4]}`;
    return `<span class="ftag sell">SELL</span>${coinA(m[1], ev.mint)} <span class="fx ${cls(p)}">${esc(amt)}${m[5] ? ` <small>(${esc(m[5])}%)</small>` : ""}</span> <span class="muted">${esc(m[2])}${m[6] ? " · " + esc(m[6]) : ""}</span>`;
  }
  return `<span class="st" style="color:${STAGE_COLOR[ev.stage] || "var(--muted)"}">${esc(ev.stage)}</span>${esc(ev.message)}`;
}
function feedLi(ev) {
  const li = document.createElement("li");
  li.className = ev.stage === "wallet" ? "f-trade" : isKeyEv(ev) ? "f-key" : "";
  li.innerHTML = `<time>${t(ev.ts)}</time><div>${feedBody(ev)}</div>`;
  return li;
}
function renderFeed() {
  const ul = $("#feed"), src = feedSrc(), out = [];
  for (let i = src.length - 1; i >= 0 && out.length < FEED.max; i--) if (feedMatch(src[i])) out.push(feedLi(src[i]));
  ul.replaceChildren(...out);
  if (!out.length) ul.innerHTML = `<li class="f-empty"><div class="muted">${FEED.q ? "Nothing matches that search yet." : FEED.view === "trades" ? "No trades yet. They show up here the moment one opens or closes." : "Waiting for events…"}</div></li>`;
  FEED.held = 0; syncFeedBar();
}
function syncFeedBar() {
  document.querySelectorAll("#feed-view button").forEach(b => b.classList.toggle("on", b.dataset.v === FEED.view));
  const paused = $("#feed-pause").checked;
  $("#feed-pause-l").textContent = paused ? (FEED.held ? `paused · ${FEED.held} new` : "paused") : "pause";
  $("#feed-pause-l").parentElement.classList.toggle("held", paused && FEED.held > 0);
}
function setFeedView(v) { FEED.view = v; localStorage.setItem("q-feed", v); renderFeed(); }
document.querySelectorAll("#feed-view button").forEach(b => b.onclick = () => setFeedView(b.dataset.v));
$("#feed-q").oninput = e => { FEED.q = e.target.value.trim().toLowerCase(); renderFeed(); };
$("#feed-pause").onchange = () => $("#feed-pause").checked ? syncFeedBar() : renderFeed();
async function pollFeedStats() {
  const s = await api("/api/feedstats?mins=10");
  const n = x => x.toLocaleString();
  const items = [
    ["screened", isCrypto() ? "coins screened" : "pairs screened", "all"], ["passed", "passed", "all"],
    ["signals", "buy signals", "signals"], ["blocked", "blocked", "signals"], ["bought", "bought", "trades"], ["sold", "sold", "trades"],
  ].filter(([k]) => s[k] || k === "bought" || k === "sold");
  $("#feed-stats").innerHTML = `<span class="muted">Last ${s.mins} min</span>` +
    items.map(([k, l, v]) => `<button data-v="${v}" title="Show ${v}"><b>${n(s[k])}</b> ${l}</button>`).join("");
  $("#feed-stats").querySelectorAll("button").forEach(b => b.onclick = () => setFeedView(b.dataset.v));
}

let lastEventId = 0;
async function pollEvents() {
  const first = lastEventId === 0;
  const evs = await api(`/api/events?after=${lastEventId}&limit=${first ? 300 : 200}`);
  if (first) {
    const keys = await api("/api/events?view=key&limit=150");
    const seen = new Set(evs.map(e => e.id));
    FEED.key = keys.filter(e => !seen.has(e.id)).concat(evs.filter(isKeyEv)).sort((a, b) => a.id - b.id);
    FEED.all = evs.slice();
    if (evs.length) lastEventId = evs[evs.length - 1].id; else if (keys.length) lastEventId = keys[keys.length - 1].id;
    renderFeed(); pollFeedStats().catch(() => {});
  }
  if (!evs.length) return;
  lastEventId = evs[evs.length - 1].id;
  const feed = $("#feed");
  const paused = $("#feed-pause").checked;
  evs.forEach((ev, i) => {
    if (!first) {
      FEED.all.push(ev); if (isKeyEv(ev)) FEED.key.push(ev);
      if (feedMatch(ev)) {
        if (paused) FEED.held++;
        else { feed.querySelector(".f-empty")?.remove(); feed.prepend(feedLi(ev)); }
      }
    }
    const n = nodeEls[ev.stage];
    if (n) { n.last.textContent = truncate(ev.message); n.title.textContent = ev.message; }
    if (first || !onOverview()) return;
    setTimeout(() => {
      flash(ev.stage);
      const route = EVENT_ROUTE[`${ev.stage}:${ev.kind}`];
      if (!route) return;
      let color = route[1];
      if (!color) color = ev.message.includes(" -") ? "#ff6b6b" : "#3ddc97";
      const target = route[0].split(">")[1];
      particle(route[0], color, () => flash(target));
    }, i * 120);
  });
  if (FEED.all.length > 800) FEED.all.splice(0, FEED.all.length - 600);
  if (FEED.key.length > 500) FEED.key.splice(0, FEED.key.length - 400);
  while (feed.children.length > FEED.max) feed.lastChild.remove();
  if (paused) syncFeedBar();
}
setInterval(() => { if (!document.hidden) pollFeedStats().catch(() => {}); }, 5000);

async function pollPipeline() {
  const [p, s] = await Promise.all([api("/api/pipeline"), api("/api/summary")]);
  const c = st => p.stages[st]?.counts || {};
  const set = (id, big, small) => { nodeEls[id].big.textContent = big; nodeEls[id].small.textContent = small; };
  set("sources", c("sources").fetch || 0, isCrypto() ? "candle batches fetched" : "new pairs found");
  set("collector", s.tokens_seen, `${c("collector").store || 0} stored in last 5 min`);
  set("filter", c("filter").pass || 0, `passed · ${c("filter").reject || 0} rejected`);
  set("rejected", c("filter").reject || 0, "");
  set("strategy", c("strategy").signal || 0, `buy signals · ${c("strategy").skip || 0} skipped`);
  set("wallet", s.open_positions + " open", `${c("wallet").open || 0} buys · ${c("wallet").close || 0} sells`);
  set("optimizer", c("optimizer").promote || 0, `promoted · ${c("optimizer").keep || 0} rejected`);
  set("rescreen", c("rescreen").revive || 0, `revived · ${c("rescreen").check || 0} checked · ${c("rescreen").bury || 0} out`);
  for (const [id, st] of Object.entries(p.stages)) {
    const n = nodeEls[id]; if (!n) continue;
    n.dot.setAttribute("class", "dot-" + st.state);
    n.title.textContent = `${NODES[id].title}: ${st.state}${st.detail ? " · " + st.detail : ""}`;
  }
  nodeEls.rejected.dot.setAttribute("class", "dot-" + (p.stages.filter?.state || "offline"));
}

// ---------------- trading floor ----------------
function spark(vals, entry) {
  if (!vals || vals.length < 2) return `<svg class="spark"></svg>`;
  const W = 220, H = 34, lo = Math.min(...vals, entry), hi = Math.max(...vals, entry), span = hi - lo || hi * 0.01 || 1;
  const X = i => (i / (vals.length - 1)) * W, Y = v => H - 3 - ((v - lo) / span) * (H - 6);
  const d = vals.map((v, i) => (i ? "L" : "M") + X(i).toFixed(1) + " " + Y(v).toFixed(1)).join("");
  const up = vals[vals.length - 1] >= entry, col = up ? "#3ddc97" : "#ff6b6b";
  return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
    <line x1="0" x2="${W}" y1="${Y(entry)}" y2="${Y(entry)}" stroke="#4a5570" stroke-dasharray="3 4"/>
    <path d="${d}" fill="none" stroke="${col}" stroke-width="1.6"/>
    <circle cx="${X(vals.length - 1)}" cy="${Y(vals[vals.length - 1])}" r="2.6" fill="${col}"/></svg>`;
}

function riskBar(ret, sl, tp) {
  if (sl == null || tp == null) return "";
  const pos = Math.max(0, Math.min(1, (ret + sl) / (tp + sl)));
  const entry = sl / (tp + sl);
  return `<div class="risk" title="stop loss -${(100 * sl).toFixed(0)}% · take profit +${(100 * tp).toFixed(0)}%">
    <span class="entry" style="left:${(100 * entry).toFixed(1)}%"></span><i style="left:calc(${(100 * pos).toFixed(1)}% - 1px)"></i></div>`;
}

// ----- crypto trading floor: market heatmap + position blotter -----
const heat = ch => {
  const a = Math.min(1, Math.abs(ch || 0) / 1.5);
  return (ch || 0) >= 0 ? `rgba(61,220,151,${(0.07 + a * 0.45).toFixed(3)})` : `rgba(255,107,107,${(0.07 + a * 0.45).toFixed(3)})`;
};
function tileSpark(vals) {
  if (!vals || vals.length < 2) return "";
  const lo = Math.min(...vals), hi = Math.max(...vals), sp = hi - lo || 1;
  const pts = vals.map((v, i) => `${(i / (vals.length - 1) * 100).toFixed(1)},${(28 - (v - lo) / sp * 26).toFixed(1)}`).join(" ");
  return `<svg viewBox="0 0 100 30" preserveAspectRatio="none"><polygon points="0,30 ${pts} 100,30" fill="rgba(255,255,255,.06)"/><polyline points="${pts}" fill="none" stroke="rgba(255,255,255,.45)" stroke-width="1.2" vector-effect="non-scaling-stroke"/></svg>`;
}
const lastPx = {};
function renderCryptoFloor(f) {
  $("#floor-hint").textContent = "tiles colored by 1h move · glowing tiles are held · bar runs stop → target";
  $("#heatmap").innerHTML = f.market.map(c => {
    const ch = c.change_h1 ?? 0, prev = lastPx[c.mint];
    const flash = prev && c.price !== prev ? (c.price > prev ? "fu" : "fd") : "";
    lastPx[c.mint] = c.price;
    const held = c.held_by.map(s => `<i style="background:${colorFor(s)};color:${colorFor(s)}"></i>`).join("");
    return `<div class="tile ${c.held_by.length ? "held" : ""} ${flash}" style="background:${heat(ch)}"
      title="${esc(c.symbol)} · 24h ${pct(c.change_24h)} · vol ${usdM(c.vol_24h)}${c.held_by.length ? " · held by " + esc(c.held_by.join(", ")) : ""}">
      ${tileSpark(c.trail)}
      <div class="t-top"><b>${esc(c.symbol)}<span class="t-rank">#${c.rank ?? "–"}</span></b><span class="t-ch ${cls(ch)}">${pct(ch)}</span></div>
      <div class="t-bot"><span class="t-px">${px(c.price)}</span></div>
      <div class="t-held">${held}</div></div>`;
  }).join("") || `<div class="empty-desk">Loading coins…</div>`;
  const byDesk = {};
  f.positions.forEach(p => (byDesk[p.strategy] ??= []).push(p));
  $("#blotter").innerHTML = `<thead><tr><th>Coin</th><th>Entry</th><th>Last</th><th>Return</th><th>P/L</th><th>Stop → target</th><th>Held</th></tr></thead><tbody>` +
    f.desks.map(d => {
      const a = lastStrats[d.strategy], ps = byDesk[d.strategy] || [];
      const wr = d.trades_24h ? Math.round(100 * d.wins_24h / d.trades_24h) + "%" : "–";
      const head = `<tr class="b-desk"><td colspan="7"><div class="d-row"><span><span class="d-dot" style="background:${colorFor(d.strategy)}"></span><b>${esc(d.strategy)}</b></span>
        <span class="d-eq">${d.equity == null ? "–" : fmt(d.equity, 2)} ${UNIT}</span></div>
        <div class="d-stats">24h ${d.trades_24h} trades · ${wr} win · <span class="${cls(d.pnl_24h)}">${signed(d.pnl_24h, 2)}</span>${a ? ` · all-time <span class="${cls(a.pnl)}">${signed(a.pnl, 2)}</span> · ${a.closed} closed` : ""}</div></td></tr>`;
      const body = ps.map(p => `<tr><td><b>${esc(p.symbol)}</b>${sideTag(p)}</td><td>${px(p.entry_price)}</td><td>${px(p.last_price)}</td>
        <td class="${cls(p.ret)}">${signed(100 * p.ret, 2)}%</td><td class="${cls(p.ret)}">${signed(p.size_sol * p.ret, 2)}</td>
        <td>${riskBar(p.ret, p.stop_loss, p.take_profit)}</td>
        <td class="muted">${Math.round(p.age_min)}/${p.max_hold_min}m</td></tr>`).join("")
        || `<tr class="b-flat"><td colspan="7">flat · waiting for a signal</td></tr>`;
      return head + body;
    }).join("") + "</tbody>";
}

// Memecoin floor: one scoreboard row per desk (stats readable at a glance, sortable), then cards only for the
// desks that hold something right now. Idle desks no longer take a big empty card each.
let floorSort = { key: "pnl", dir: -1 };
function deskKind(n) {
  return n.startsWith("lab-") ? "lab" : n === "copy" ? "copy" : "desk";
}
function renderMemeFloor(f, byDesk) {
  const rows = f.desks.map(d => {
    const a = lastStrats[d.strategy] || {};
    return { name: d.strategy, kind: deskKind(d.strategy), equity: d.equity, pnl: a.pnl ?? 0, closed: a.closed ?? 0,
             win: a.closed ? a.win_rate : null, t24: d.trades_24h, w24: d.trades_24h ? d.wins_24h / d.trades_24h : null,
             p24: d.pnl_24h, open: (byDesk[d.strategy] || []).length,
             honest: HON?.desks?.[d.strategy]?.honest ?? null, gng: HON?.desks?.[d.strategy]?.passed ?? null,
             gngT: HON?.desks?.[d.strategy] };
  });
  const k = floorSort.key, dir = floorSort.dir;
  rows.sort((x, y) => k === "name" ? dir * x.name.localeCompare(y.name, undefined, { numeric: true })
    : dir * (((x[k] ?? -1e9) - (y[k] ?? -1e9)) || (y.pnl - x.pnl)));
  const cols = [["name", "Desk"], ["equity", "Equity"], ["pnl", "All-time P/L"], ...(HON ? [["honest", "Honest P/L"]] : []), ["closed", "Trades"], ["win", "Win rate"],
                ["p24", "24h P/L"], ["t24", "24h trades"], ["w24", "24h win"], ["open", "Open"], ...(HON ? [["gng", "Go/no-go"]] : [])];
  const pctv = v => v == null ? `<span class="muted">–</span>` : Math.round(100 * v) + "%";
  const head = cols.map(([c, l]) => `<th data-k="${c}" class="${c === k ? (dir < 0 ? "s-down" : "s-up") : ""}">${l}</th>`).join("") + (CC_HOME() ? `<th class="fb-ctl">Paper</th>` : "");
  const body = rows.map(r => `<tr class="${r.open ? "fb-active" : ""}">
      <td><span class="d-dot" style="background:${colorFor(r.name)}"></span><b>${esc(r.name)}</b><span class="fb-kind fb-${r.kind}">${r.kind}</span></td>
      <td>${r.equity == null ? "–" : fmt(mv(r.equity), 2)}</td>
      <td class="fb-big ${cls(r.pnl)}">${r.closed ? money(r.pnl) : `<span class="muted">–</span>`}</td>
      ${HON ? `<td class="${cls(r.honest)}">${r.honest != null ? money(r.honest) : `<span class="muted">–</span>`}</td>` : ""}
      <td>${r.closed}</td><td>${pctv(r.win)}</td>
      <td class="${cls(r.p24)}">${r.t24 ? money(r.p24) : `<span class="muted">–</span>`}</td>
      <td>${r.t24}</td><td>${pctv(r.w24)}</td>
      <td>${r.open ? `<b class="fb-open">${r.open}</b>` : `<span class="muted">0</span>`}</td>${HON ? gngCell(r.gngT) : ""}${ccPauseCell(r.name)}</tr>`).join("");
  const tot = rows.reduce((a, r) => (a.pnl += r.pnl, a.honest += r.honest || 0, a.p24 += r.p24 || 0, a.closed += r.closed, a.open += r.open, a), { pnl: 0, honest: 0, p24: 0, closed: 0, open: 0 });
  const active = f.desks.filter(d => (byDesk[d.strategy] || []).length);
  const keep = [".fboard-wrap", ".fb-active-desks"].map(q => { const el = $("#desks").querySelector(q); return el ? [el.scrollTop, el.scrollLeft] : [0, 0]; });
  $("#desks").innerHTML = `
    <div class="fboard-wrap"><table class="fboard"><thead><tr>${head}</tr></thead><tbody>${body}</tbody>
      <tfoot><tr><td><b>All ${rows.length} desks</b></td><td></td><td class="fb-big ${cls(tot.pnl)}">${money(tot.pnl)}</td>${HON ? `<td class="${cls(tot.honest)}">${money(tot.honest)}</td>` : ""}<td>${tot.closed}</td><td></td>
        <td class="${cls(tot.p24)}">${money(tot.p24)}</td><td></td><td></td><td>${tot.open}</td>${HON ? "<td></td>" : ""}${CC_HOME() ? "<td></td>" : ""}</tr></tfoot></table></div>
    <div class="fb-sub"><b>Open positions</b><span class="muted">${active.length ? `${active.length} of ${rows.length} desks holding` : "every desk is flat, waiting for a signal"}</span>
      ${active.length ? `<button class="cc-mini fb-goto" data-goto="positions">open the Open positions tab →</button>` : ""}</div>
    <div class="fb-active-desks" hidden>${[].map(d => {
      const ps = byDesk[d.strategy];
      return `<div class="desk" style="border-top:3px solid ${colorFor(d.strategy)};--dc:${colorFor(d.strategy)}">
        <div class="desk-h"><b>${esc(d.strategy)}</b><span class="eq">${ps.length} open</span></div>
        <div class="desk-pos">${ps.map(p => `<div class="posn ${p.ret >= 0 ? "up" : "down"}">
          <div class="pos-top"><b>${esc(p.symbol)}</b>${sideTag(p)}<span class="pos-ret ${cls(p.ret)}">${signed(100 * p.ret, RP())}%</span></div>
          <div class="pos-meta"><span>${fmt(mv(p.size_sol), 2)} ${MU()} · held ${p.age_min < 60 ? Math.round(p.age_min) + "m" : (p.age_min / 60).toFixed(1) + "h"}${p.max_hold_min ? " / " + p.max_hold_min + "m" : ""}</span>
            <span class="${cls(p.ret)}">${money(p.size_sol * p.ret)} ${MU()}</span></div>
          ${spark(p.trail, p.entry_price)}
          ${riskBar(p.ret, p.stop_loss, p.take_profit)}
        </div>`).join("")}</div></div>`;
    }).join("")}</div>`;
  [".fboard-wrap", ".fb-active-desks"].forEach((q, i) => { const el = $("#desks").querySelector(q); if (el) [el.scrollTop, el.scrollLeft] = keep[i]; });
  const go = $("#desks").querySelector(".fb-goto"); if (go) go.onclick = () => document.querySelector('nav [data-tab="positions"]')?.click();
  $("#desks").querySelectorAll(".fboard th[data-k]").forEach(th => th.onclick = () => {
    const c = th.dataset.k;
    floorSort = { key: c, dir: floorSort.key === c ? -floorSort.dir : (c === "name" ? 1 : -1) };
    renderMemeFloor(f, byDesk);
  });
}

let tapeKey = "";
async function loadFloor() {
  const f = await api("/api/floor");
  const byDesk = {};
  f.positions.forEach(p => (byDesk[p.strategy] ??= []).push(p));
  $("#desks").hidden = isCrypto(); $("#cfloor").hidden = !isCrypto();
  if (isCrypto() && f.market) renderCryptoFloor(f);
  else renderMemeFloor(f, byDesk);
  $("#floor-open").textContent = `${f.positions.length} open position${f.positions.length === 1 ? "" : "s"}`;
  const key = f.fills.map(x => x.exit_ts).join(",");
  if (key !== tapeKey) {
    tapeKey = key;
    $("#tape-inner").innerHTML = f.fills.length ? f.fills.map(x =>
      `<span><span style="color:${colorFor(x.strategy)}">●</span> ${esc(x.symbol)}${x.side === "short" ? " (short)" : ""} <span class="${cls(x.pnl_sol)}">${money(x.pnl_sol)} ${MU()}</span> <span class="muted">${esc(x.exit_reason)} · ${t(x.exit_ts)}</span></span>`).join("")
      : `<span class="muted">No closed trades yet. Fills will scroll here.</span>`;
  }
}

// ---------------- research brain ----------------
const R_STATUS = { graduated: "graduated to full desk", live: "trading live", ready: "passed, waiting for a desk", forward: "forward testing",
  retired: "retired", faded: "failed forward test", expired: "forward test timed out", rejected: "rejected" };
async function loadResearch() {
  const R = await api("/api/research");
  const T = R.totals, C = R.config, pct = v => v == null ? "–" : signed(100 * v, isCrypto() ? 2 : 1) + "%";
  const liveN = T.live || 0, fwdN = (T.forward || 0) + (T.ready || 0);
  $("#r-kpis").innerHTML = `
    <div class="kpi"><label>Ideas tested</label><b>${T.tested}</b><small>${T.runs} research runs, ${C.ideas} ideas each</small></div>
    <div class="kpi"><label>Passed backtest</label><b>${T.passed}</b><small>${T.tested ? (100 * T.passed / T.tested).toFixed(1) + "% of ideas" : "–"}</small></div>
    <div class="kpi"><label>In forward test</label><b>${fwdN}</b><small>${T.ready ? T.ready + " passed, waiting for a desk" : "trading on new data, on paper"}</small></div>
    <div class="kpi"><label>Lab desks live</label><b>${liveN} <span class="unit">/ ${C.slots}</span></b><small>${T.retired ? T.retired + " retired so far" : "at " + C.lab_size + "x normal size"}</small></div>`;
  const lr = R.last_run, hb = R.heartbeat;
  $("#r-last").textContent = lr ? `last run ${t(lr.ts)} · ${lr.tested} ideas in ${lr.took.toFixed(1)}s on ${lr.window_h.toFixed(1)}h of data` : (hb ? hb.detail : "not run yet");

  $("#r-findings").innerHTML = R.findings.length ? `<ul class="findings">${R.findings.map(f => {
    const s = Math.abs(f.t) >= 3 ? "strong" : Math.abs(f.t) >= 2.5 ? "clear" : "early";
    return `<li><span class="pill f-${s}">${s}</span><span>${esc(f.text)}</span></li>`; }).join("")}</ul>
    <div class="muted" style="margin-top:8px">Each finding becomes a starting point for new ideas. "Early" means a small sample, so it is only a hint.</div>`
    : `<div class="muted">Nothing stands out yet. The brain needs more closed trades (it compares at least 6 winners and losers per condition).</div>`;

  const steps = [
    ["Ideas tested", T.tested, "new strategies, mutations of past ideas, and one-rule filters for existing desks"],
    ["Passed backtest", T.passed, "made money on time slices it never saw, consistently, with enough trades"],
    ["Passed forward test", (T.ready || 0) + liveN + (T.retired || 0), `kept making money on data that arrived after it was found (${C.fwd_trades}+ trades, max ${C.fwd_max_h}h)`],
    ["Trading live", liveN, `own paper desk at ${C.lab_size}x size, retired if it loses over its first ${C.retire} trades`],
  ];
  const mx = Math.max(1, T.tested);
  $("#r-funnel").innerHTML = steps.map(([k, v, d]) => `<div class="fun-row"><div class="fun-k">${k}</div>
    <div class="fun-bar"><b style="width:${Math.max(v ? 2 : 0, 100 * Math.sqrt(v / mx))}%"></b></div><div class="fun-v">${v}</div>
    <div class="fun-d muted">${esc(d)}</div></div>`).join("");

  const kind = h => h.base ? `filter on <span style="color:${colorFor(h.base)}">${esc(h.base)}</span>` : "new strategy";
  $("#r-ideas").innerHTML = R.ideas.length ? `<table><thead><tr><th>#</th><th>Idea</th><th>Type</th><th>Status</th>
      <th title="score on unseen slices vs the control: the desk it filters, or buying everything with the same exits">Backtest (unseen vs control)</th><th>Forward test</th><th>Live</th><th>Found</th></tr></thead><tbody>
    ${R.ideas.map(h => `<tr title="${esc(`take profit ${h.exits.take_profit} · stop ${h.exits.stop_loss} · max hold ${h.exits.max_hold_min} min · from ${h.source}`)}">
      <td class="num muted">${h.id}</td><td class="idea">${esc(h.idea)}</td><td class="muted">${kind(h)}</td>
      <td><span class="pill rs-${h.status}">${R_STATUS[h.status] || h.status}</span></td>
      <td class="num">${fmt(h.unseen, 2)} <span class="muted">vs ${fmt(h.base_unseen, 2)} · ${h.trades_out ?? "–"} tr</span></td>
      <td class="num ${cls(h.fwd_pnl)}">${h.fwd_trades ? `${h.fwd_trades} tr · ${signed(h.fwd_pnl, DP())}` : `<span class="muted">${h.status === "forward" ? "waiting for trades" : "–"}</span>`}</td>
      <td class="num ${h.live ? cls(h.live.pnl) : ""}">${h.live ? `${h.live.n} tr${h.live.open ? ` +${h.live.open}` : ""} · ${signed(h.live.pnl, DP())}` : "–"}</td>
      <td class="muted">${t(h.found_ts || h.ts)}</td></tr>`).join("")}
    </tbody></table>` : `<div class="muted">No idea has passed its backtest yet. Most don't: that is the point of the tests.</div>`;

  $("#r-misses").innerHTML = R.misses.length ? `<table><thead><tr><th>Idea</th><th>Type</th><th>Consistency</th><th>Why it failed</th></tr></thead><tbody>
    ${R.misses.map(h => `<tr><td class="idea">${esc(h.idea)}</td><td class="muted">${kind(h)}</td>
      <td class="num">${fmt(h.robust, 2)}</td><td class="muted">${esc(h.note || "")}</td></tr>`).join("")}</tbody></table>`
    : `<div class="muted">None yet.</div>`;
}

// ---------------- news + economic calendar (crypto) ----------------
let newsFilter = "all";
const since = ts => { const m = (Date.now() / 1000 - ts) / 60; return m < 60 ? Math.max(1, Math.round(m)) + "m ago" : m < 1440 ? Math.round(m / 60) + "h ago" : Math.round(m / 1440) + "d ago"; };
const until = s => { const m = Math.round(s / 60); return m < 60 ? m + " min" : Math.floor(m / 60) + "h " + (m % 60) + "m"; };
async function loadNews() {
  const N = await api("/api/news");
  const now = N.server_time;
  const nh = N.next_high;
  $("#n-strip").innerHTML = `<div class="n-next ${nh && nh.ts - now < 7200 ? "soon" : ""}"><label>Next high-impact event</label>
      <b>${nh ? `${esc(nh.country)} · ${esc(nh.title)}` : "none scheduled this week"}</b>
      <span>${nh ? `in ${until(nh.ts - now)} · ${new Date(nh.ts * 1000).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false })}` : ""}</span></div>
    <div class="n-held"><label>Coins we hold now</label><b>${N.held.length ? N.held.map(c => `<span class="coin held">${esc(c)}</span>`).join(" ") : "none"}</b>
      <span>headlines about them are highlighted</span></div>`;
  const cc = Object.entries(N.coin_counts).sort((a, b) => b[1] - a[1]);
  $("#n-filter").innerHTML = [["all", N.news.length], ["held", null], ...cc].map(([k, n]) =>
    `<button class="chip ${newsFilter === k ? "on" : ""}" data-k="${esc(k)}">${k === "all" ? "All" : k === "held" ? "Coins we hold" : esc(k)}${n != null ? ` <i>${n}</i>` : ""}</button>`).join("");
  $("#n-filter").querySelectorAll(".chip").forEach(b => b.onclick = () => { newsFilter = b.dataset.k; loadNews(); });
  const list = N.news.filter(n => newsFilter === "all" ? true : newsFilter === "held" ? n.coins.some(c => N.held.includes(c)) : n.coins.includes(newsFilter));
  $("#n-sub").textContent = `${N.news.length} headlines from 5 outlets · ${N.heartbeat ? N.heartbeat.detail : ""}`;
  $("#n-list").innerHTML = list.length ? list.slice(0, 60).map(n => {
    const hot = n.coins.some(c => N.held.includes(c));
    return `<a class="news ${hot ? "hot" : ""}" href="${esc(n.url)}" target="_blank" rel="noopener">
      <div class="n-meta"><span class="src">${esc(n.source)}</span><span>${since(n.ts)}</span>${n.coins.map(c => `<span class="coin ${N.held.includes(c) ? "held" : ""}">${esc(c)}</span>`).join("")}</div>
      <div class="n-title">${n.event && n.event !== "other" ? `<span class="nb-pill ${n.sentiment > 0 ? "up" : n.sentiment < 0 ? "down" : ""}" title="sentiment ${signed(n.sentiment, 2)}">${n.severe ? "⚠ " : ""}${esc(n.event)}</span>` : ""}${esc(n.title)}</div>${n.summary ? `<div class="n-sum">${esc(n.summary)}</div>` : ""}</a>`;
  }).join("") : `<div class="muted">No headlines match this filter.</div>`;

  const all = $("#cal-all").checked;
  $("#cal-all").onchange = loadNews;
  const days = {};
  N.calendar.filter(c => all || c.impact === "High" || c.impact === "Medium").forEach(c => {
    const d = new Date(c.ts * 1000).toLocaleDateString([], { weekday: "long", day: "numeric", month: "short" });
    (days[d] ??= []).push(c);
  });
  $("#cal").innerHTML = Object.entries(days).map(([d, evs]) => `<div class="cal-day">${d}</div>` + evs.map(c => {
    const past = c.ts < now, soon = !past && c.ts - now < 7200;
    return `<div class="cal-row ${past ? "past" : ""} ${soon ? "soon" : ""}"><span class="cal-t">${new Date(c.ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false })}</span>
      <span class="imp imp-${esc((c.impact || "").toLowerCase())}" title="${esc(c.impact)} impact"></span><span class="cal-c">${esc(c.country)}</span>
      <span class="cal-n">${esc(c.title)}</span><span class="cal-f muted">${c.forecast ? "f " + esc(c.forecast) : ""}${c.previous ? " · p " + esc(c.previous) : ""}</span></div>`;
  }).join("")).join("") || `<div class="muted">No events loaded yet.</div>`;
}

async function loadNewsBrain() {
  const B = await api("/api/newsbrain");
  if (!B.enabled) return;
  const S = B.state, now = B.server_time, br = S.brain || {}, mac = br.macro || {};
  const pct = x => x == null ? "–" : signed(100 * x, 2) + "%";
  const coins = Object.entries(S.coins).sort((a, b) => a[1].score - b[1].score);
  const blocked = coins.filter(([, s]) => s.block), sized = coins.filter(([, s]) => !s.block && s.mult !== 1);
  $("#nb-now").innerHTML = `
    <div class="${S.pause ? "on bad" : ""}"><label>Economic events</label><b>${S.pause ? "Paused new buys" : "Trading normally"}</b>
      <span>${S.pause ? esc(S.pause.why) + ", resumes " + new Date(S.pause.until * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false })
        : S.learned_quiet ? "learned that USD events don't move BTC more than usual, so it doesn't pause"
        : "pauses 30 min either side of high-impact USD events" + (mac.events ? ` · BTC moves ${mac.ratio.toFixed(1)}x normal around them (${mac.events} events)` : " · still measuring how much they move BTC")}</span></div>
    <div class="${blocked.length ? "on bad" : ""}"><label>Not buying</label><b>${blocked.length ? blocked.map(([c]) => `<span class="coin">${esc(c)}</span>`).join(" ") : "nothing blocked"}</b>
      <span>${blocked.length ? blocked.map(([c, s]) => `${esc(c)}: ${esc(s.why)}`).join(" · ") : "blocks a coin after a hack/delisting or news expected to cost >0.2%"}</span></div>
    <div class="${sized.length ? "on" : ""}"><label>Position size from news</label><b>${sized.length ? sized.map(([c, s]) => `<span class="coin">${esc(c)}</span> <span class="${s.mult > 1 ? "pos" : "neg"}">×${s.mult}</span>`).join(" &nbsp; ") : "all normal size"}</b>
      <span>${sized.length ? esc(sized[0][1].top.title) : "0.5× to 1.5× depending on expected move"}</span></div>
    <div><label>Headlines measured</label><b>${br.headlines_measured ?? 0}</b>
      <span>${br.sentiment_corr == null ? "needs 20+ to test if the bullish/bearish read predicts moves" : `bullish/bearish read vs actual move: correlation ${signed(br.sentiment_corr, 2)}`}</span></div>`;
  const L = B.learned.filter(r => r.n > 0 || Math.abs(r.prior) > 0);
  $("#nb-learned").innerHTML = `<table><thead><tr><th>Kind of headline</th><th>Seen</th><th>15m</th><th>1h</th><th>4h</th><th>Expected</th></tr></thead><tbody>
    ${L.map(r => `<tr><td>${esc(r.event)}</td><td class="num">${r.n}</td><td class="num ${cls(r.mean15)}">${pct(r.mean15)}</td>
      <td class="num ${cls(r.mean1h)}">${pct(r.mean1h)}</td><td class="num ${cls(r.mean4h)}">${pct(r.mean4h)}</td>
      <td class="num ${cls(r.expect)}"><b>${pct(r.expect)}</b>${r.n < 8 ? ` <span class="muted" title="mostly the starting guess until 8+ examples">·guess</span>` : ""}</td></tr>`).join("")}</tbody></table>`;
  const T = B.tally, good = (T["loss avoided"] || 0) + (T["helped"] || 0), bad = (T["gain missed"] || 0) + (T["hurt"] || 0) + (T["sold too early"] || 0);
  $("#nb-tally").innerHTML = good + bad ? `<span class="pos">${good} helped</span> · <span class="neg">${bad} hurt</span> <span class="muted">(checked 1 hour after each action)</span>` : `<span class="muted">Each action is checked 1 hour later: did the price go the way the news brain bet?</span>`;
  const OUT = { "loss avoided": "pos", helped: "pos", "gain missed": "neg", hurt: "neg", "sold too early": "neg" };
  $("#nb-actions").innerHTML = B.actions.length ? B.actions.map(a => `<div class="nb-act"><span class="nb-k k-${esc(a.kind.replace(" ", "-"))}">${esc(a.kind)}</span>
      <span class="coin">${esc(a.coin)}</span><span class="nb-d">${esc(a.detail)}</span>
      <span class="nb-o ${OUT[a.outcome] || "muted"}">${a.outcome ? esc(a.outcome) + (a.r1h != null ? " " + pct(a.r1h) : "") : "checking…"}</span><span class="muted">${since(a.ts)}</span></div>`).join("")
    : `<div class="muted">No news actions yet. They appear when a desk wants to buy a coin that has fresh news, or during an economic event.</div>`;
}

// ---------------- time machine ----------------
const TMC = { sel: null, run: null };
const odBar = o => o && o.ok ? `<div class="od-bar" title="target first ${Math.round(100 * o.p_target)}% · trailing stop ${Math.round(100 * o.p_trail)}% · neither ${Math.round(100 * o.p_neither)}% · stop first ${Math.round(100 * o.p_stop)}%">
    <i class="od-t" style="width:${100 * o.p_target}%"></i><i class="od-tr" style="width:${100 * o.p_trail}%"></i><i class="od-n" style="width:${100 * o.p_neither}%"></i><i class="od-s" style="width:${100 * o.p_stop}%"></i></div>` : `<span class="muted">${esc(o && o.why || "no odds")}</span>`;
const VERD = { "odds in favour": "pos", "odds against": "neg", "coin flip": "muted" };
async function loadTM() {
  const T = await api("/api/timemachine");
  const H = T.hour, taken = Object.entries(H).filter(([k]) => k !== "skipped").reduce((a, [, n]) => a + n, 0), C = T.calibration;
  $("#tm-now").innerHTML = `
    <div><label>History it replays</label><b>${T.crypto ? `${T.data.coins} coins · ${Math.round((T.data.candles || 0) / 1000)}k candles` : `${T.data.coins} coins recorded`}</b>
      <span>${T.crypto ? "60 days of 5-min Binance candles, drawn from the same time of day" : "5-minute chunks of real coins' paths at the same age since launch"}</span></div>
    <div class="${H.skipped ? "on bad" : ""}"><label>Last hour</label><b>${taken} bought · ${H.skipped || 0} skipped</b><span>skips a plan whose replays lose more than ${Math.abs(T.block_r)}R before fees</span></div>
    <div class="${C.trusted ? "on" : ""}"><label>Trust</label><b>${C.trusted ? "odds match reality" : C.n >= 30 ? "odds off by " + Math.round(100 * C.gap) + " pts" : `learning · ${C.n}/30 outcomes`}</b>
      <span>${C.trusted ? "allowed to size trades up to 1.5x" : "can shrink or skip trades, but won't size up until its odds prove right"}</span></div>
    <div><label>Status</label><b>${T.heartbeat ? esc(T.heartbeat.detail) : "starting"}</b><span>a simulation from the coin's own history, not a prediction</span></div>`;
  const u = T.unit, d = T.crypto ? 2 : 3, pc = x => x == null ? "–" : signed(100 * x, T.crypto ? 2 : 1) + "%";
  $("#tm-live").innerHTML = T.live.length ? `<table><thead><tr><th>Coin</th><th>Desk</th><th>Now</th><th>Odds from here</th><th>Avg</th><th></th></tr></thead><tbody>
    ${T.live.map(p => `<tr class="${TMC.sel === "t" + p.id ? "sel" : ""}"><td><b>${esc(p.symbol)}</b></td><td style="color:${colorFor(p.strategy)}">${esc(p.strategy)}</td>
      <td class="num ${cls(p.ret)}">${pc(p.ret)}</td><td style="min-width:150px">${odBar(p.odds)}</td>
      <td class="num ${cls(p.odds.avg_r)}">${p.odds.ok ? signed(p.odds.avg_r, 2) + "R" : "–"}</td>
      <td><button class="tm-b tm-go" data-t="${p.id}">Replay</button></td></tr>`).join("")}</tbody></table>`
    : `<div class="muted">No open positions right now.</div>`;
  const OC = { target: "pos", trail: "pos", stop: "neg", neither: "muted" };
  $("#tm-checks").innerHTML = T.checks.length ? `<table><thead><tr><th>Time</th><th>Desk</th><th>Coin</th><th>Odds before the buy</th><th>Target / break-even</th><th>Avg</th><th>${T.crypto ? "Real past days" : "Real past coins"}</th><th>Verdict</th><th>Bot did</th><th>How it ended</th><th></th></tr></thead><tbody>
    ${T.checks.map(c => { const h = c.hist; return `<tr class="${TMC.sel === "c" + c.id ? "sel" : ""}"><td class="muted">${since(c.ts)}</td><td style="color:${colorFor(c.strategy)}">${esc(c.strategy)}</td><td><b>${esc(c.symbol)}</b></td>
      <td style="min-width:150px">${odBar(c)}</td><td class="num">${c.ok ? Math.round(100 * c.p_target) + "% / " + Math.round(100 * c.breakeven) + "%" : "–"}</td>
      <td class="num ${cls(c.avg_r)}">${c.ok ? signed(c.avg_r, 2) + "R" : "–"}</td>
      <td class="muted">${h && h.n ? `${h.target}↑ ${h.trail}~ ${h.neither}· ${h.stop}↓ <span title="target first · trailing · neither · stop first, out of ${h.n}">of ${h.n}</span>` : "–"}</td>
      <td class="${VERD[c.verdict] || "muted"}">${esc(c.verdict || "–")}</td><td class="${c.action === "skipped" ? "neg" : ""}">${esc(c.action)}</td>
      <td>${c.outcome ? `<span class="${OC[c.outcome] || "muted"}">${esc(c.outcome)}</span>${c.actual_ret != null ? ` <span class="muted">${pc(c.actual_ret)}${c.action === "skipped" ? " if taken" : ""}</span>` : ""}` : `<span class="muted">${c.trade_id || c.action === "skipped" ? "pending" : ""}</span>`}</td>
      <td>${c.ok ? `<button class="tm-b tm-go" data-c="${c.id}">Replay</button>` : ""}</td></tr>`; }).join("")}</tbody></table>`
    : `<div class="muted">No plans checked yet. Every time a desk wants to buy, the time machine replays the trade first and the plan shows up here.</div>`;
  $("#tm-calib").innerHTML = C.n ? `<table><thead><tr><th>Ending</th><th>Predicted</th><th>Actually happened</th><th>Gap</th></tr></thead><tbody>
    ${C.rows.map(r => `<tr><td>${esc(r.outcome)}</td><td class="num">${Math.round(100 * r.predicted)}%</td><td class="num">${Math.round(100 * r.actual)}%</td><td class="num ${Math.abs(r.predicted - r.actual) > 0.1 ? "neg" : "pos"}">${signed(100 * (r.actual - r.predicted), 0)} pts</td></tr>`).join("")}</tbody></table>
    <div class="muted" style="margin-top:8px">${C.n} finished plans. It counts as trusted once 30+ have finished and every gap is within 10 points.</div>`
    : `<div class="muted">Nothing has finished yet. Each plan's real ending (for skipped plans: what would have happened) is compared with the odds it was given.</div>`;
  document.querySelectorAll(".tm-go").forEach(b => b.onclick = () => tmFan(b.dataset.t ? { trade_id: b.dataset.t } : { check_id: b.dataset.c }));
  if (!TMC.sel) { const first = T.live[0] ? { trade_id: T.live[0].id } : T.checks.find(c => c.ok) ? { check_id: T.checks.find(c => c.ok).id } : null; if (first) tmFan(first); }
}
async function tmFan(q) {
  TMC.sel = q.trade_id ? "t" + q.trade_id : "c" + q.check_id;
  $("#tm-fan-sub").textContent = "replaying 10,000 times…";
  const R = await api("/api/timemachine/run?" + new URLSearchParams(q));
  if (!R.ok) { $("#tm-fan-sub").textContent = R.why; $("#tm-fan").innerHTML = ""; $("#tm-fan-odds").innerHTML = ""; return; }
  $("#tm-fan-h").textContent = R.label;
  $("#tm-fan-sub").textContent = `${R.replays.toLocaleString()} replays · ${R.bar_min}-min steps · seed ${R.seed} · ${R.sessions} ${TM_CRYPTO() ? "past days" : "past coins"}`;
  const svg = $("#tm-fan"), W = svg.clientWidth || 700, H = 260, padL = 46, padR = 10, padT = 10, padB = 22;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  const e = R.entry_rel || 1, tp = e * (1 + R.p.take_profit), sl = e * (1 - R.p.stop_loss);
  const all = R.fan.flat().concat([tp, sl, 1]), lo = Math.min(...all) * 0.998, hi = Math.max(...all) * 1.002;
  const n = R.fan.length, x = k => padL + (k + 1) / n * (W - padL - padR), y = v => padT + (hi - v) / (hi - lo) * (H - padT - padB);
  const band = (a, b) => `M${padL},${y(1)} ` + R.fan.map((f, k) => `L${x(k)},${y(f[a])}`).join(" ") + " " + R.fan.map((f, k) => `L${x(n - 1 - k)},${y(R.fan[n - 1 - k][b])}`).reverse().join(" ").replace(/^L/, "L") + ` L${padL},${y(1)} Z`;
  const bandPath = (a, b) => { const up = R.fan.map((f, k) => `${x(k)},${y(f[b])}`), dn = R.fan.map((f, k) => `${x(k)},${y(f[a])}`).reverse(); return `M${padL},${y(1)} L${up.join(" L")} L${dn.join(" L")} Z`; };
  const paths = R.paths.slice(0, 40).map(p => `<path d="M${padL},${y(1)} ${p.map((v, k) => `L${x(k)},${y(v)}`).join(" ")}" class="tm-path"/>`).join("");
  const ticks = [lo, (lo + 1) / 2, 1, (hi + 1) / 2, hi];
  svg.innerHTML = `${ticks.map(v => `<text x="${padL - 6}" y="${y(v) + 3}" class="tm-ax" text-anchor="end">${signed(100 * (v - 1), 1)}%</text>`).join("")}
    <path d="${bandPath(0, 4)}" class="tm-b90"/><path d="${bandPath(1, 3)}" class="tm-b50"/>${paths}
    <path d="M${padL},${y(1)} ${R.fan.map((f, k) => `L${x(k)},${y(f[2])}`).join(" ")}" class="tm-med"/>
    <line x1="${padL}" x2="${W - padR}" y1="${y(tp)}" y2="${y(tp)}" class="tm-tp"/><text x="${W - padR - 4}" y="${y(tp) - 4}" text-anchor="end" class="tm-lab pos">target ${signed(100 * (tp - 1), 1)}%</text>
    <line x1="${padL}" x2="${W - padR}" y1="${y(sl)}" y2="${y(sl)}" class="tm-sl"/><text x="${padL + 6}" y="${y(sl) - 4}" class="tm-lab neg">stop ${signed(100 * (sl - 1), 1)}%</text>
    <line x1="${padL}" x2="${W - padR}" y1="${y(1)}" y2="${y(1)}" class="tm-zero"/>
    <text x="${padL}" y="${H - 6}" class="tm-ax">now</text><text x="${W - padR}" y="${H - 6}" class="tm-ax" text-anchor="end">+${Math.round(n * R.bar_min)} min (time limit)</text>`;
  const h = R.history;
  $("#tm-fan-odds").innerHTML = `${odBar(R)}<div class="od-legend"><span><i class="od-t"></i>target first <b>${Math.round(100 * R.p_target)}%</b></span><span><i class="od-tr"></i>trailing stop <b>${Math.round(100 * R.p_trail)}%</b></span>
    <span><i class="od-n"></i>neither <b>${Math.round(100 * R.p_neither)}%</b></span><span><i class="od-s"></i>stop first <b>${Math.round(100 * R.p_stop)}%</b></span></div>
    <div class="od-sum">Break-even for this ${R.rr.toFixed(1)}:1 plan is ${Math.round(100 * R.breakeven)}% target-first. Average result <b class="${cls(R.avg_r)}">${signed(R.avg_r, 2)}R</b> after fees (${signed(R.avg_r_gross, 2)}R before), ${Math.round(100 * R.p_green)}% of replays end green.
      ${h && h.n ? `On ${h.n} real past ${TM_CRYPTO() ? "days" : "coins"} the same rules hit the target ${h.target}×, trailed out ${h.trail}×, hit the stop ${h.stop}× and ran out of time ${h.neither}×.` : ""} <b class="${VERD[R.verdict]}">${esc(R.verdict)}</b>.</div>`;
  document.querySelectorAll("#tm-live tr, #tm-checks tr").forEach(tr => tr.classList.remove("sel"));
}
const TM_CRYPTO = () => document.body.classList.contains("mode-crypto") || location.port === "8051";

// ---------------- smart money (memecoins) ----------------
const SIG_TXT = { "smart buy": "top trader bought", "smart cluster": "2+ top traders bought", "smart sell": "top trader sold",
  boost: "paid DexScreener boost", "new profile": "paid DexScreener profile", trending: "GeckoTerminal trending",
  "liquidity pull": "liquidity pulled", "dev sell": "dev sold" };
async function loadSmart() {
  const S = await api("/api/smart");
  if (!S.enabled) return;
  const now = S.server_time, st = S.state, pct = (x, d = 1) => x == null ? "–" : signed(100 * x, d) + "%";
  const fol = S.traders.filter(t => t.followed);
  const sig = S.signals_1h, buys = sig["smart buy"] || 0, sells = sig["smart sell"] || 0;
  const att = (sig.boost || 0) + (sig["new profile"] || 0) + (sig.trending || 0);
  const coins = Object.entries(st.coins);
  const blocked = coins.filter(([, c]) => c.block), copy = Object.entries(st.copy);
  const sym = (m, c) => esc(c.symbol || m.slice(0, 4) + "…");
  $("#sm-now").innerHTML = `
    <div><label>Following</label><b>${fol.length} top traders</b><span>from Kolscan's daily profit leaderboard · ${S.heartbeat ? esc(S.heartbeat.detail) : "starting"}</span></div>
    <div class="${buys ? "on" : ""}"><label>Last hour</label><b>${buys} buys · ${sells} sells</b><span>by followed traders · plus ${att} attention signals (boosts, profiles, trending)</span></div>
    <div class="${blocked.length ? "on bad" : ""}"><label>Not buying</label><b>${blocked.length ? blocked.slice(0, 6).map(([m, c]) => `<span class="coin">${sym(m, c)}</span>`).join(" ") : "nothing blocked"}</b>
      <span>${blocked.length ? esc(blocked[0][1].why) : "blocks a coin after a liquidity pull, a dev sell, or signals expected to cost 2%+"}</span></div>
    <div class="${copy.length || S.copy_open.length ? "on" : ""}"><label>Copy desk</label><b>${S.copy_open.length} open · ${copy.length} to copy now</b>
      <span>${copy.length ? copy.slice(0, 2).map(([m, why]) => `${sym(m, st.coins[m])}: ${esc(why)}`).join(" · ") : "buys within 10 min of a top trader if the coin passes our safety filters, sells when they sell"}</span></div>`;
  $("#sm-sub").textContent = `${S.traders.length} on the board in the last 3 days`;
  const verdict = t => t.n >= 5 ? (t.expect > 0 ? `<span class="pos">worth copying</span>` : `<span class="neg">buys lose</span>`) : `<span class="muted">measuring ${t.n || 0}/5</span>`;
  $("#sm-traders").innerHTML = `<table><thead><tr><th>Trader</th><th>Rank</th><th>Board profit</th><th>W / L</th><th>Days on board</th><th>Buys 24h</th><th>1h after their buys</th><th>Verdict</th></tr></thead><tbody>
    ${S.traders.slice(0, 40).map(t => `<tr class="${t.followed ? "" : "muted"}"><td><a href="https://kolscan.io/account/${esc(t.wallet)}" target="_blank" rel="noopener"><b>${esc(t.name || t.wallet.slice(0, 6))}</b></a></td>
      <td class="num">#${t.last_rank}</td><td class="num ${cls(t.pnl_sol)}">${signed(t.pnl_sol, 1)} SOL</td>
      <td class="num"><span class="pos">${t.wins ?? "–"}</span> / <span class="neg">${t.losses ?? "–"}</span></td><td class="num">${t.appearances}</td>
      <td class="num">${t.buys_24h}</td><td class="num ${cls(t.mean1h)}">${t.n ? pct(t.mean1h) + ` <span class="muted">(${Math.round(100 * t.win1h)}% up)</span>` : "–"}</td><td>${verdict(t)}</td></tr>`).join("")}</tbody></table>`;
  $("#sm-feed").innerHTML = S.feed.length ? S.feed.map(f => `<div class="sm-row"><span class="muted">${since(f.ts)}</span><b>${esc(f.name || f.wallet.slice(0, 6))}</b>
      <span class="${f.side === "buy" ? "pos" : "neg"}">${f.side === "buy" ? "bought" : "sold"}</span>
      <a href="https://dexscreener.com/solana/${esc(f.mint)}" target="_blank" rel="noopener" class="coin">${esc(f.symbol && !f.symbol.includes("…") ? f.symbol : f.mint.slice(0, 4) + "…")}</a>
      <span class="num">${f.sol.toFixed(2)} SOL</span><span class="muted">${f.status === "passed" || f.status === "traded" ? "passed our filters" : f.status === "rejected" ? "failed our filters" : f.status ? "checking…" : ""}</span></div>`).join("")
    : `<div class="muted">No trades seen yet. The first pass only notes where each wallet is; new buys and sells show up from the second pass (about 2 minutes).</div>`;
  const L = S.learned;
  $("#sm-learned").innerHTML = `<table><thead><tr><th>Signal</th><th>Seen</th><th>15m</th><th>1h</th><th>4h</th><th>Up after 1h</th><th>Expected</th></tr></thead><tbody>
    ${L.map(r => `<tr><td>${esc(SIG_TXT[r.kind] || r.kind)}</td><td class="num">${r.n}</td><td class="num ${cls(r.mean15)}">${pct(r.mean15)}</td>
      <td class="num ${cls(r.mean1h)}">${pct(r.mean1h)}</td><td class="num ${cls(r.mean4h)}">${pct(r.mean4h)}</td>
      <td class="num">${r.win1h == null ? "–" : Math.round(100 * r.win1h) + "%"}</td>
      <td class="num ${cls(r.expect)}"><b>${pct(r.expect)}</b>${r.n < 8 ? ` <span class="muted">·guess</span>` : ""}</td></tr>`).join("")}</tbody></table>`;
  const T = S.tally, good = (T["loss avoided"] || 0) + (T.helped || 0), bad = (T["gain missed"] || 0) + (T.hurt || 0) + (T["sold too early"] || 0);
  $("#sm-tally").innerHTML = good + bad ? `<span class="pos">${good} helped</span> · <span class="neg">${bad} hurt</span> <span class="muted">(checked 1 hour after each action)</span>` : `<span class="muted">Each action is checked 1 hour later: did the price go the way the brain bet?</span>`;
  const OUT = { "loss avoided": "pos", helped: "pos", "gain missed": "neg", hurt: "neg", "sold too early": "neg" };
  $("#sm-actions").innerHTML = S.actions.length ? S.actions.map(a => `<div class="nb-act"><span class="nb-k k-${esc(a.kind.replace(" ", "-"))}">${esc(a.kind === "news exit" ? "sold" : a.kind)}</span>
      <span class="coin">${esc(a.coin)}</span><span class="nb-d">${esc(a.detail)}</span>
      <span class="nb-o ${OUT[a.outcome] || "muted"}">${a.outcome ? esc(a.outcome) + (a.r1h != null ? " " + pct(a.r1h) : "") : "checking…"}</span><span class="muted">${since(a.ts)}</span></div>`).join("")
    : `<div class="muted">No actions yet. They appear when a desk wants to buy a coin with fresh signals, or the copy desk follows a trader.</div>`;
}

// ---------------- coin tracker (memecoins) ----------------
let trackFilter = "all";
const V_TXT = { runner: "runner", mooned: "mooned", steady: "steady", fading: "fading", rugged: "rugged", dead: "dead", new: "just passed" };
async function loadTracker() {
  const T = await api("/api/tracker");
  const pc = v => v == null ? "–" : signed(100 * v, 0) + "%";
  const v = T.verdicts, n = T.coins.length;
  $("#t-kpis").innerHTML = `
    <div class="kpi"><label>Coins tracked</label><b>${n}</b><small>every coin that passed the safety filters</small></div>
    <div class="kpi"><label>Rugged after passing</label><b class="neg">${n ? Math.round(100 * (v.rugged || 0) / n) : 0}%</b><small>${v.rugged || 0} coins: liquidity pulled or price -80%</small></div>
    <div class="kpi"><label>Runners and moons</label><b class="pos">${(v.runner || 0) + (v.mooned || 0)}</b><small>${v.mooned || 0} peaked at +100% or more</small></div>
    <div class="kpi"><label>Median 1h after passing</label><b class="${cls(T.median_1h)}">${pc(T.median_1h)}</b><small>${T.judged} coins old enough to judge</small></div>`;
  $("#t-compare").innerHTML = T.judged < 5 ? `<div class="muted">Needs at least 5 coins that passed over an hour ago (${T.judged} so far).</div>` :
    `<table><thead><tr><th>Check</th><th>Group</th><th>Coins</th><th>Median 1h</th><th>Rugged</th><th>Runner or moon</th></tr></thead><tbody>
    ${T.compare.map(g => g.groups.map((x, i) => `<tr class="${i ? "" : "grp"}"><td>${i ? "" : esc(g.label)}</td><td>${esc(x.name)}</td><td class="num">${x.n}</td>
      <td class="num ${cls(x.median_1h)}">${pc(x.median_1h)}</td><td class="num">${x.rugged == null ? "–" : Math.round(100 * x.rugged) + "%"}</td>
      <td class="num">${x.good == null ? "–" : Math.round(100 * x.good) + "%"}</td></tr>`).join("")).join("")}</tbody></table>
    <div class="muted" style="margin-top:8px">Small groups are noisy. Treat a difference as real only once both groups have 20+ coins.</div>`;
  const order = ["all", "runner", "mooned", "steady", "fading", "rugged", "dead", "new"];
  $("#t-filter").innerHTML = order.filter(k => k === "all" || v[k]).map(k =>
    `<button class="chip ${trackFilter === k ? "on" : ""}" data-k="${k}">${k === "all" ? "All" : V_TXT[k]} <i>${k === "all" ? n : v[k]}</i></button>`).join("");
  $("#t-filter").querySelectorAll(".chip").forEach(b => b.onclick = () => { trackFilter = b.dataset.k; loadTracker(); });
  const rows = T.coins.filter(c => trackFilter === "all" || (c.verdict || "new") === trackFilter);
  const usd = x => x == null ? "–" : x >= 1e6 ? "$" + (x / 1e6).toFixed(1) + "M" : x >= 1e3 ? "$" + Math.round(x / 1e3) + "k" : "$" + Math.round(x);
  const age = m => m < 120 ? Math.round(m) + "m" : m < 2880 ? Math.round(m / 60) + "h" : Math.round(m / 1440) + "d";
  $("#t-list").innerHTML = `<table class="track"><thead><tr><th>Coin</th><th>Passed</th><th>Profile</th><th>RugCheck</th><th>Liq at pass → now</th>
      <th>15m</th><th>1h</th><th>4h</th><th>Best</th><th>Worst</th><th>Now</th><th>Traded</th><th>Verdict</th></tr></thead><tbody>
    ${rows.map(c => {
      const liqx = c.pass_liq && c.liq_now != null ? c.liq_now / c.pass_liq - 1 : null;
      const prof = [c.website ? `<a href="${esc(c.website)}" target="_blank" rel="noopener" class="tag">web</a>` : "",
        c.twitter ? `<a href="${esc(c.twitter)}" target="_blank" rel="noopener" class="tag">X</a>` : "",
        c.telegram ? `<a href="${esc(c.telegram)}" target="_blank" rel="noopener" class="tag">TG</a>` : "",
        c.boosts ? `<span class="tag boost">boost ${c.boosts}</span>` : "", c.revived ? `<span class="tag">revived</span>` : ""].join("") || `<span class="muted">none</span>`;
      const rug = c.rug_score == null ? "–" : `<span class="${c.rug_dangers.length ? "neg" : c.rug_score > 30 ? "warn" : ""}" title="${esc([...c.rug_dangers.map(x => "danger: " + x), ...c.rug_warnings.map(x => "warn: " + x)].join("\n"))}">${Math.round(c.rug_score)}${c.rug_dangers.length ? ` · ${c.rug_dangers.length} danger` : ""}</span>`;
      const tr = c.traded_by.length ? c.traded_by.map(x => `<span title="${esc(x.desk)}" style="color:${colorFor(x.desk)}">●</span>`).join("") + ` <span class="${cls(c.trade_pnl)}">${signed(c.trade_pnl, 3)}</span>` : "";
      return `<tr><td><a href="${esc(c.dex_url || "https://dexscreener.com/solana/" + c.mint)}" target="_blank" rel="noopener"><b>${esc(c.symbol)}</b></a>
          <div class="muted">${c.age_at_pass_min != null ? "pair " + age(c.age_at_pass_min) + " old" : esc(c.source || "")}</div></td>
        <td class="muted">${since(c.passed_at)}</td><td>${prof}</td><td class="num">${rug}</td>
        <td class="num">${usd(c.pass_liq)} → ${usd(c.liq_now)} <span class="${cls(liqx)}">${liqx == null ? "" : pc(liqx)}</span></td>
        <td class="num ${cls(c.ret_15m)}">${pc(c.ret_15m)}</td><td class="num ${cls(c.ret_1h)}">${pc(c.ret_1h)}</td><td class="num ${cls(c.ret_4h)}">${pc(c.ret_4h)}</td>
        <td class="num pos">${pc(c.peak_ret)}</td><td class="num neg">${pc(c.low_ret)}</td><td class="num ${cls(c.ret_now)}">${pc(c.ret_now)}</td>
        <td class="num">${tr || '<span class="muted">–</span>'}</td>
        <td><span class="pill v-${c.verdict || "new"}" title="${esc(c.verdict_note || "")}">${V_TXT[c.verdict || "new"]}</span></td></tr>`;
    }).join("")}</tbody></table>`;
}

// ---------------- brain: the whole learning pipeline on one page ----------------
const SEC_LOAD = {
  tuning: async () => { loadMetaBrain(); await loadTuning(); },
  research: () => loadResearch(),
  news: async () => { await loadNews(); await loadNewsBrain(); },
  tm: () => loadTM(),
  smart: () => loadSmart(),
  tracker: () => loadTracker(),
};
async function loadOpenSections() {
  for (const d of document.querySelectorAll(".bsec[open]:not([hidden])")) {
    const f = SEC_LOAD[d.dataset.sec];
    if (f) await f();
  }
}
document.querySelectorAll(".bsec").forEach(d => d.addEventListener("toggle", () => {
  if (d.open && SEC_LOAD[d.dataset.sec]) SEC_LOAD[d.dataset.sec]().catch(() => {});
}));

async function loadJournal() {
  const J = await api("/api/journal");
  const K = { rugs: "rugs", stops: "stops", tp: "exits", time: "exits", age: "entries", rugsignal: "rugs", block: "blocks", hours: "timing", mood: "mood" };  // rotated-out positions show under blocks
  $("#b-journal").innerHTML = `<div class="j-head"><b class="${cls(J.pnl)}">${esc(J.headline)}</b></div>` +
    (J.lessons.length ? `<ul class="b-log j-list">` + J.lessons.map(x =>
      `<li><span class="tag2 k-${esc(x.kind)}">${K[x.kind] || esc(x.kind)}</span><span>${esc(x.text)}</span></li>`).join("") + `</ul>`
      : `<div class="muted">Not enough trades yet for lessons.</div>`);
}

async function loadBrain() {
  loadJournal().catch(() => {});
  const [B, SL] = await Promise.all([api("/api/brain"), isCrypto() ? null : api("/api/selflearn").catch(() => null)]);
  if (SL) loadLearning(SL).catch(() => {});
  const u = B.unit, cr = B.crypto, F = B.flow;
  const rp = x => x == null ? "–" : signed(100 * x, cr ? 2 : 1) + "%";
  const wr = x => x == null ? "–" : Math.round(100 * x) + "%";
  const st = (ok, txt) => `<span class="st ${ok === true ? "ok" : ok === false ? "bad" : "wait"}">${txt}</span>`;
  const R = F.research, T = F.tuning, M = F.meta, TM = F.tm, S = F.shadow, D = F.trades_24h;
  $("#b-flow").innerHTML = `
    <div class="b-step"><label>1 · Research</label><b>${R.tested_24h.toLocaleString()}</b>
      <small>ideas tested today (${R.tested.toLocaleString()} all time) · ${R.passed} passed backtest</small></div>
    <div class="b-step"><label>2 · Proving</label><b>${R.forward + R.ready}</b>
      <small>${R.forward} forward testing on new data · ${R.ready} passed, waiting for a desk</small></div>
    <div class="b-step"><label>3 · Live desks</label><b>${B.desks.length}</b>
      <small>${R.live}/${R.slots} lab desks · ${R.graduated ? `${R.graduated} graduated · ` : ""}${R.retired} retired for losing · tuning ${T.runs_24h} runs today, ${T.promoted_24h} promoted${T.rollbacks_24h ? `, ${T.rollbacks_24h} rolled back` : ""}</small></div>
    <div class="b-step"><label>4 · Outcomes</label><b>${(D.n + S.closed).toLocaleString()}</b>
      <small>${D.n} real trades today · ${S.closed} shadow trades finished, ${S.open} running</small></div>
    <div class="b-step"><label>5 · Brains learn</label><b>${M.active ? "acting" : "watching"}${st(M.active ? true : null, M.active ? "trusted" : "learning")}</b>
      <small>meta-brain: ${M.n} results (${M.shadow} shadow), skill ${M.skill == null ? "–" : signed(M.skill, 2)} (needs +0.10) · time machine ${TM.n ? `off by ${(100 * (TM.gap || 0)).toFixed(0)} pts on ${TM.n} checks` : "no checks yet"}</small></div>`;
  if (SL) {
    const a = SL.active, bs = SL.by_src || {}, mr = SL.meta_rug || {}, n = k => (bs[k]?.n || 0).toLocaleString();
    $("#b-flow").innerHTML = `
    <div class="b-step"><label>1 · Data</label><b>${(SL.samples.n || 0).toLocaleString()}</b>
      <small>${n("paper")} paper + ${n("shadow")} shadow trades · ${n("tracker")} tracker coins followed to an outcome</small></div>
    <div class="b-step"><label>2 · Rug model</label><b>${a ? "v" + a.version : "–"}${st(a ? true : null, a && a.auc != null ? "AUC " + a.auc.toFixed(2) : "training")}</b>
      <small>P(rug) for every coin · retrains every ${SL.retrain_min} min, replaced only by a better one</small></div>
    <div class="b-step"><label>3 · Research</label><b>${R.tested_24h.toLocaleString()}</b>
      <small>ideas today, budget steered to what comes closest · ${R.forward} forward testing · ${R.ready} waiting</small></div>
    <div class="b-step"><label>4 · Meta-brain</label><b>${M.active ? "acting" : "watching"}${st(M.active ? true : null, M.active ? "trusted" : "learning")}</b>
      <small>skill ${M.skill == null ? "–" : signed(M.skill, 2)} · rug input ${mr.on ? "on (can only shrink or skip buys)" : `waiting: ${mr.used || 0}/${mr.needs || 30} buys scored`} · time machine ${TM.n ? `off by ${(100 * (TM.gap || 0)).toFixed(0)} pts` : "–"}</small></div>
    <div class="b-step"><label>5 · Desks</label><b>${B.desks.length}</b>
      <small>${R.live}/${R.slots} lab desks · ${D.n} trades today · ${S.closed} shadow outcomes feed back into 1</small></div>`;
  }
  $("#b-desks").innerHTML = `<table class="b-tbl"><thead><tr><th>Desk</th><th class="num">Trades</th><th class="num">Win</th><th class="num">Avg / trade</th>
    <th class="num">P/L (${MU()})</th><th class="num">24h</th><th class="num">Open</th><th class="num">Bet size</th><th class="num" title="buys it wanted but a cap or brain blocked, followed as shadow trades">Blocked buys</th><th class="num" title="0-100: profit factor, still profitable without its best trade, share of time windows in profit">Consistency</th><th>Verdict</th></tr></thead><tbody>` +
    B.desks.map(d => {
      const a = d.all, sh = d.shadow;
      const c = d.cons, VC = { consistent: "pos", mixed: "warn", inconsistent: "neg", benched: "neg", sidelined: "neg" };
      const TC = { proven: "pos", steady: "", new: "muted", sidelined: "neg" };
      const v = `<span class="${VC[d.verdict] || "muted"}">${d.verdict}</span>` + (d.bench ? `<br><small class="muted">${esc(d.bench.why)}</small>` : d.verdict === "sidelined" ? `<br><small class="muted">${esc(d.tier.why)}: shadow trades only</small>` : "");
      const ctip = c.n ? `profit factor ${c.pf == null ? "–" : c.pf >= 99 ? "∞" : c.pf.toFixed(2)} · without best trade ${money(c.no_best)} · ${c.windows[0]}/${c.windows[1]} windows in profit` : "no trades yet";
      const since = d.since ? ` · since ${ago(d.since)}` : "";
      return `<tr><td class="b-name"><span class="d-dot" style="background:${colorFor(d.name)}"></span><b>${esc(d.name)}</b><span class="b-kind">${d.kind}</span>
          <small>${d.what ? esc(d.what) : d.kind === "core" ? `settings v${d.version || 0}${since}` : ""}${d.kind !== "core" && d.since ? since : ""}</small></td>
        <td class="num">${a.n}</td><td class="num">${wr(a.win)}</td><td class="num ${cls(a.avg)}">${rp(a.avg)}</td>
        <td class="num ${cls(a.pnl)}">${money(a.pnl)}</td><td class="num ${cls(d.day.pnl)}">${d.day.n ? money(d.day.pnl) : "–"}</td>
        <td class="num">${d.open}</td><td class="num" title="${d.tier ? esc(d.tier.why) : ""}">×${fmt(d.size, 2)}${d.tier ? `<br><small class="${TC[d.tier.tier]}">${d.tier.tier}</small>` : ""}</td>
        <td class="num ${cls(sh.avg)}" title="${sh.n} finished">${sh.n ? `${sh.n} · ${rp(sh.avg)}` : "–"}</td>
        <td class="num" title="${ctip}">${c.score == null ? "–" : `<span class="${c.score >= 60 ? "pos" : c.score >= 35 ? "warn" : "neg"}">${c.score}</span>`}</td>
        <td class="b-verdict">${v}</td></tr>`;
    }).join("") + `</tbody></table>` + (B.brakes ? `<div class="muted" style="margin-top:8px">Bet size comes from each desk's own record: new ×0.25 until 10 results, proven ×1.5, steady ×0.75, sidelined = shadow trades only.
      ${B.brakes.why ? `<b class="warn">Account brake on: ${esc(B.brakes.why)}.</b>` : `Account brakes off: ${fmt(B.brakes.drawdown, 3)} ${MU()} below the high (half size kicks in past 4 bets' worth), today ${money(B.brakes.day)}.`}</div>` : "");
  const realAvg = B.real.avg;
  $("#b-blocks").innerHTML = B.blocks.length ? `<table class="b-tbl"><thead><tr><th>Blocked by</th><th class="num">Finished</th><th class="num">Win</th><th class="num">Avg / trade</th><th class="num">Would have made</th><th>Verdict</th></tr></thead><tbody>` +
    B.blocks.map(b => {
      const verdict = b.n < 10 ? `<span class="muted">${b.open} still running · too early</span>`
        : b.avg < 0 ? `<span class="pos">right to block</span>` : `<span class="neg">blocking cost profit</span>`;
      return `<tr><td>${esc(b.why)}</td><td class="num">${b.n}${b.open ? ` <span class="muted">+${b.open}</span>` : ""}</td><td class="num">${wr(b.win)}</td>
        <td class="num ${cls(b.avg)}">${rp(b.avg)}</td><td class="num ${cls(b.pnl)}">${b.n ? money(b.pnl) + " " + MU() : "–"}</td><td>${verdict}</td></tr>`;
    }).join("") + `</tbody></table><div class="muted" style="margin-top:8px">Real trades average ${rp(realAvg)} a trade. A block is right when what it stopped does worse than that.</div>`
    : `<div class="muted">No blocked buys yet. Every buy a cap, guardrail or brain stops is followed here.</div>`;
  $("#b-brains").innerHTML = `<table class="b-tbl"><thead><tr><th>Brain</th><th class="num">Data</th><th class="num">Signal vs results</th><th>Verdict</th></tr></thead><tbody>` +
    B.brains.map(b => {
      const ver = { helps: "pos", accurate: "pos", hurts: "neg", off: "neg" }[b.verdict] || "muted";
      const sig = b.gap != null ? `off by ${(100 * b.gap).toFixed(0)} pts` : b.corr == null ? "–" : signed(b.corr, 2);
      const veto = b.veto && b.veto.n ? `<small class="muted">buys it vetoed averaged ${rp(b.veto.avg)} (${b.veto.n})</small>` : "";
      return `<tr><td>${esc(b.name)}${veto ? "<br>" + veto : ""}</td><td class="num">${b.used ?? "–"}</td><td class="num">${sig}</td><td><span class="${ver}">${esc(b.verdict)}</span></td></tr>`;
    }).join("") + `</tbody></table><div class="muted" style="margin-top:8px">${esc(M.why || "")}</div>`;
  renderEV(B.ev, rp);
  const KL = { learn: "learned", exits: "exits", promote: "settings", rollback: "rollback", lab: "research", graduate: "graduated", guard: "guard", rotate: "rotated", risk: "guardrail", bench: "benched", unbench: "back" };
  $("#b-log").innerHTML = B.log.length ? `<ul class="b-log">` + B.log.map(e =>
    `<li><span class="when">${ago(e.ts)}</span><span class="tag2 k-${e.kind}">${KL[e.kind] || e.kind}</span><span>${esc(e.message)}</span></li>`).join("") + `</ul>`
    : `<div class="muted">Nothing changed yet.</div>`;
  $("#bk-research").textContent = `${R.live}/${R.slots} lab desks · ${R.forward} forward testing`;
  $("#bk-tuning").textContent = `${T.promoted_24h} promoted today · meta-brain ${M.active ? "acting" : "watching"}`;
  $("#bk-tm").textContent = TM.n ? `${TM.n} checks · ${TM.trusted ? "trusted" : "not trusted yet"}` : "";
}

function renderEV(E, rp) {
  if (!E) { $("#b-ev").innerHTML = ""; return; }
  const S = E.state || {}, g = S.gate || {}, z = S.sizing || {}, C = E.cal || {};
  const onoff = (x, on) => x && x.on === false ? `<span class="neg">${on} off</span>` : `<span class="pos">${on} on</span>`;
  const head = !E.on ? `<div class="muted">Expected value is turned off (EV=0).</div>` :
    `<div style="margin-bottom:8px">${onoff(g, "skipping EV ≤ 0")} · <small class="muted">${esc(g.why || "first check pending")}</small><br>
     ${onoff(z, "sizing by EV")} · <small class="muted">${esc(z.why || "")}. A buy with EV ${rp(E.ref)} gets normal size (×0.5 to ×1.5).</small></div>`;
  const cal = C.n ? `<table class="b-tbl"><thead><tr><th>Predicted EV</th><th class="num">Trades</th><th class="num">Predicted avg</th><th class="num">Realised avg</th></tr></thead><tbody>` +
    C.buckets.filter(b => b.n).map(b => `<tr><td>${esc(b.range)}</td><td class="num">${b.n}${b.n - b.real ? ` <span class="muted">(${b.n - b.real} shadow)</span>` : ""}</td>
      <td class="num ${cls(b.pred)}">${rp(b.pred)}</td><td class="num ${cls(b.actual)}">${rp(b.actual)}</td></tr>`).join("") +
    `</tbody></table><div class="muted" style="margin:6px 0 12px">Calibration: correlation of predicted EV with what trades really made ${C.corr == null ? "–" : signed(C.corr, 2)} on ${C.n} finished trades (real + shadow).</div>`
    : `<div class="muted" style="margin-bottom:12px">No finished trades with an EV yet: calibration shows here as they close.</div>`;
  const xp = (p, k, pct) => p && p[k] != null ? (pct ? (100 * p[k]).toFixed(1) + "%" : p[k] + "m") : "–";
  const ex = E.exits.length ? `<table class="b-tbl"><thead><tr><th>Desk</th><th>Exits in use</th><th class="num">Take profit</th><th class="num">Stop</th><th class="num">Trail</th><th class="num">Max hold</th><th class="num">Trades</th><th>Why</th></tr></thead><tbody>` +
    E.exits.map(r => { const p = r.status === "learned" ? r.params : r.base;
      const was = r.status === "learned" ? ` title="its own: TP ${xp(r.base, "take_profit", 1)} · stop ${xp(r.base, "stop_loss", 1)} · trail ${xp(r.base, "trailing_stop", 1)} · ${xp(r.base, "max_hold_min")}"` : "";
      return `<tr${was}><td><span class="d-dot" style="background:${colorFor(r.strategy)}"></span>${esc(r.strategy)}</td>
      <td>${r.status === "learned" ? `<span class="pos">learned</span>` : `<span class="muted">its own (fallback)</span>`}</td>
      <td class="num">${xp(p, "take_profit", 1)}</td><td class="num">${xp(p, "stop_loss", 1)}</td><td class="num">${xp(p, "trailing_stop", 1)}</td><td class="num">${xp(p, "max_hold_min")}</td>
      <td class="num">${r.n}</td><td><small class="muted">${esc(r.why || "")}</small></td></tr>`; }).join("") + `</tbody></table>`
    : `<div class="muted">${E.learn_exits ? "Exit learning starts with the next trader cycles." : "Exit learning is off (LEARN_EXITS=0)."}</div>`;
  const src = E.sources.length ? `<div class="muted" style="margin-top:12px">Source trust (hit rate → weight; unproven sources start at ×0.5, one source alone counts 40%, paid/promotional items 10%): ` +
    E.sources.map(s => `${esc(s.source)} ${Math.round(100 * s.rate)}% ×${fmt(s.weight, 2)} (${s.n})`).join(" · ") + `</div>` : "";
  $("#b-ev").innerHTML = head + cal + ex + src;
}

// ---------------- leaderboard ----------------
let lbPeriod = "all", lbSort = { k: "pnl", dir: -1 }, lbRows = [];
document.querySelectorAll(".lb-period button").forEach(b => b.onclick = () => {
  document.querySelectorAll(".lb-period button").forEach(x => x.classList.toggle("active", x === b));
  lbPeriod = b.dataset.p; loadLeaders();
});
const LB_COLS = [
  ["rank", "#"], ["name", "Strategy"], ["kind", "Status"], ["tier", "Tier"], ["side", "Side"], ["n", "Trades"], ["win", "Win %"],
  ["pnl", "P/L"], ["avg_ret", "Avg / trade"], ["pf", "Profit factor"], ["max_dd", "Max drawdown"], ["consistency", "Consistency"],
  ["ev_calib", "EV calibration"], ["age", "Age"], ["ready", "Live readiness"], ["why", "Main thing holding it back"]];
function lbVal(r, k) {
  if (k === "ready") return r.ready.score;
  if (k === "age") return r.since ? Date.now() / 1000 - r.since : -1;
  if (k === "why") return r.ready.holding_back || "";
  return r[k];
}
function lbAge(s) { if (!s) return "–"; const h = (Date.now() / 1000 - s) / 3600; return h < 48 ? h.toFixed(h < 10 ? 1 : 0) + "h" : (h / 24).toFixed(1) + "d"; }
function lbReady(R) {
  const cls = R.label === "Candidate" ? "c" : R.label === "Watch" ? "w" : "n";
  const parts = Object.entries(R.parts || {}).map(([k, p]) => `<div><b>${fmt(p.pts, 1)}/${p.max}</b> ${esc(k)}: <span class="muted">${esc(p.why)}</span></div>`).join("");
  const caps = (R.caps || []).map(c => `<div>⛔ capped: ${esc(c)}</div>`).join("");
  const money = R.real_pnl == null ? "" : `<div class="muted">paper ${fmt(R.paper_pnl, 3)} → with real-world fills ${fmt(R.real_pnl, 3)}</div>`;
  return `<span class="rd ${cls}">${R.score}<span class="tip"><div><b>${R.score}/100 · ${esc(R.label)}</b> (indicator only, nothing switches on)</div>${caps}${parts}${money}</span></span> <small class="muted">${esc(R.label)}</small>`;
}
function renderLeaders() {
  const rows = [...lbRows].sort((a, b) => {
    const x = lbVal(a, lbSort.k), y = lbVal(b, lbSort.k);
    if (x == null && y == null) return 0; if (x == null) return 1; if (y == null) return -1;
    return (typeof x === "string" ? x.localeCompare(y) : x - y) * lbSort.dir;
  });
  const pct = x => x == null ? "–" : (100 * x).toFixed(isCrypto() ? 2 : 1) + "%";
  const sgn = x => x == null ? "–" : `<span class="${cls(x)}">${signed(x, 3)}</span>`;
  const head = LB_COLS.map(([k, l]) => `<th data-k="${k}" class="${lbSort.k === k ? "sorted" : ""}">${l}${lbSort.k === k ? (lbSort.dir < 0 ? " ▾" : " ▴") : ""}</th>`).join("");
  const body = rows.map((r, i) => `<tr><td class="num">${i + 1}</td><td>${r.promising ? '<span class="star" title="promising: first call on the reserved part of the exposure cap, and research tries variants of it">★</span> ' : ""}<b class="dk-link" title="open this strategy's page" onclick="openDesk('${esc(r.name)}')">${esc(r.name)}</b>${r.benched ? ' <small class="muted">benched</small>' : ""}</td>
    <td>${esc(r.kind)}</td><td>${esc(r.tier || "–")}</td><td>${r.side === "short" ? sideTag(r) : "long"}</td><td class="num">${r.n}</td><td class="num">${pct(r.win)}</td>
    <td class="num">${sgn(r.pnl)}</td><td class="num">${pct(r.avg_ret)}</td><td class="num">${r.pf == null ? "–" : fmt(r.pf, 2)}</td>
    <td class="num">${fmt(r.max_dd, 3)}</td><td class="num">${r.consistency ?? "–"}</td><td class="num">${r.ev_calib == null ? "–" : fmt(r.ev_calib, 2)}</td>
    <td class="num">${lbAge(r.since)}</td><td>${lbReady(r.ready)}</td><td><small class="muted lb-why" title="${esc(r.ready.holding_back)}">${esc(r.ready.holding_back)}</small></td></tr>`).join("");
  $("#lb-table").innerHTML = `<table><thead><tr>${head}</tr></thead><tbody>${body || '<tr><td colspan="16" class="muted">no desks yet</td></tr>'}</tbody></table>`;
  document.querySelectorAll("#lb-table th").forEach(th => th.onclick = () => {
    const k = th.dataset.k; if (k === "rank") return;
    lbSort = { k, dir: lbSort.k === k ? -lbSort.dir : (["name", "kind", "tier", "side", "why"].includes(k) ? 1 : -1) }; renderLeaders();
  });
}
async function loadRetired() {
  const r = await fetch("/api/lab/retired"); if (!r.ok) return;
  const v = await r.json(), when = t => t ? new Date(t * 1000).toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"}) : "–";
  $("#rt-sum").textContent = `· ${v.retired.length} archived · after ${v.limit_h} h, lab desks with ${v.max_trades} trades or fewer retire automatically unless in profit or winning 60%+`;
  $("#rt-list").innerHTML = v.retired.length ? `<table class="tbl"><tr><th>Desk</th><th>Base</th><th>Trades</th><th>Retired</th><th>Why</th><th></th></tr>` +
    v.retired.map(h => `<tr><td>lab-${h.id}</td><td>${esc(h.base || "")}</td><td>${h.n}</td><td>${when(h.ended_ts)}</td><td class="muted">${esc(h.note || "")}</td>` +
      `<td><button class="btn sm" onclick="restoreLab(${h.id})">Restore</button></td></tr>`).join("") + `</table>` : `<p class="muted">none</p>`;
}
async function restoreLab(id) {
  if (!confirm(`Restore lab-${id}? It goes back to trading on paper (it gets a fresh ${"window"} before it can be retired again).`)) return;
  const r = await fetch("/api/lab/restore", {method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify({id})});
  if (!r.ok) alert((await r.json()).error || "failed"); loadRetired();
}
async function loadLeaders() {
  loadRetired().catch(() => {});
  const v = await api("/api/leaderboard?period=" + lbPeriod);
  lbRows = v.rows || []; renderLeaders();
}

// ---------------- live vs paper (execution layer, dryrun) ----------------
let EX = null;
const bps = x => x == null ? "–" : `<span class="${cls(x)}">${x >= 0 ? "+" : ""}${Math.round(x)} bps</span>`;
const pctS = (x, d = 1) => x == null ? "–" : `<span class="${cls(x)}">${x >= 0 ? "+" : ""}${(100 * x).toFixed(d)}%</span>`;
async function loadExec() {
  let v; try { v = await api("/api/exec"); } catch (e) { return; }
  EX = v;
  const st = v.state || {}, b = st.book || {}, L = v.limits || {};
  const halted = !!st.halted || !!v.kill;
  const badge = $("#ex-badge");
  badge.className = "pill " + (halted ? "halted" : "dryrun");
  badge.textContent = halted ? "dryrun · HALTED" : "dryrun";
  $("#ex-kill").classList.toggle("on", !!v.kill);
  $("#ex-kill").textContent = v.kill ? "Kill switch ON (click to release)" : "Kill switch";
  $("#ex-flat").textContent = v.flatten_pending ? "Flatten requested…" : "Flatten";
  const lv = v.live, ld = v.live_desks || [];
  const lt = $("#live-tag");
  if (lt) { lt.hidden = !ld.length; lt.textContent = ld.length ? `LIVE · ${ld.join(", ")}` + (lv && lv.sol != null ? ` · ${fmt(lv.sol, 4)} SOL` : "") : ""; }
  $("#ex-live").innerHTML = (ld.length || lv) ? `<div><span class="pill ${ld.length ? "halted" : "dryrun"}">${ld.length ? "LIVE ON" : "LIVE OFF"}</span> <b>${esc(ld.join(", ") || "no desk live (switch on: python -m bot.executor --set lab-4 live)")}</b> · wallet <code>${esc(lv ? lv.address : "?")}</code>` +
    ` · <b>${lv && lv.sol != null ? fmt(lv.sol, 4) : "?"} SOL</b> real balance · value ${lv && lv.value != null ? fmt(lv.value, 4) : "?"} SOL · ${lv ? lv.open : 0}/${L.max_open} open` +
    ` · today ${lv ? signed(lv.day_pnl, 4) : "–"} · all-time ${lv ? signed(lv.realized, 4) : "–"} SOL` +
    (lv && lv.ts ? ` <span class="muted">(${ago(lv.ts)})</span>` : "") + `</div>` +
    ((lv && lv.reasons && lv.reasons.length) ? lv.reasons.map(r => `<div class="neg">⛔ live: ${esc(r)}</div>`).join("") : "") : "";
  const hb = v.heartbeat ? `executor ${esc(v.heartbeat.status)} ${ago(v.heartbeat.ts)}` : "executor not running";
  const reasons = (st.reasons || []).map(r => `<div class="neg">⛔ ${esc(r)}</div>`).join("");
  $("#ex-state").innerHTML = `<div class="muted">${hb} · dryrun wallet ${fmt(b.balance, 3)} SOL (start ${fmt(L.bankroll, 2)}), ` +
    `${b.open ?? 0}/${L.max_open} open, realized ${signed(b.realized, 4)}, today ${signed(b.day_pnl, 4)} · ` +
    `limits: ${L.trade} SOL/trade, reserve ${L.reserve}, daily loss ${L.daily_loss || "off"}, hard stop ${L.hard_stop}` +
    `${v.keyed ? "" : " · Jupiter keyless endpoint"}${v.last_flatten ? ` · last flatten ${ago(v.last_flatten.ts)} (logged only)` : ""}</div>${reasons}`;
  const rows = v.rows || [];
  $("#ex-table").innerHTML = rows.length ? `<table><thead><tr><th>Strategy</th><th>Mode</th><th>Entries</th><th>Round trips</th><th>Refused</th>
    <th>Entry gap vs paper</th><th>Exit gap vs paper</th><th>Fee drag</th><th>Quote failures</th><th>Dryrun EV</th><th>Paper EV</th><th>Dryrun P/L</th></tr></thead><tbody>` +
    rows.map(r => `<tr><td><b class="dk-link" onclick="openDesk('${esc(r.name)}')">${esc(r.name)}</b></td><td><span class="pill ${esc(r.mode)}">${esc(r.mode)}</span></td>
      <td class="num">${r.entries}</td><td class="num">${r.round_trips}</td><td class="num">${r.refused}</td>
      <td class="num">${bps(r.entry_gap_bps)}</td><td class="num">${bps(r.exit_gap_bps)}</td>
      <td class="num">${r.fee_drag == null ? "–" : (100 * r.fee_drag).toFixed(2) + "%"}</td>
      <td class="num">${r.fail_rate == null ? "–" : (100 * r.fail_rate).toFixed(0) + "% (" + r.fails + ")"}</td>
      <td class="num">${pctS(r.dry_ev)}</td><td class="num">${pctS(r.paper_ev)}</td><td class="num">${signed(r.dry_pnl, 4)}</td></tr>`).join("") +
    `</tbody></table><div class="muted" style="margin-top:6px">gap: + = the real quote was better than the paper fill (entry: coins per SOL at live size; exit: round trip). Fee drag: Jupiter + network fees as a share of the position. EV: average return per closed round trip, dryrun at live size vs paper at paper size.</div>`
    : '<div class="muted">no desk in dryrun yet</div>';
  const rec = v.recent || [];
  $("#ex-recent").innerHTML = rec.length ? `<details style="margin-top:8px"><summary class="muted">last ${rec.length} orders</summary><table><thead><tr><th>Time</th><th>Desk</th><th>Coin</th><th>Side</th><th>State</th><th>Impact</th><th>Route</th><th>Gap</th><th>Fee</th><th>P/L</th><th>Note</th></tr></thead><tbody>` +
    rec.map(o => `<tr><td>${t(o.ts_intent)}</td><td>${esc(o.strategy)}</td><td>${esc(o.symbol)}</td><td>${esc(o.side)}</td><td>${esc(o.state)}</td>
      <td class="num">${o.price_impact == null ? "–" : (100 * o.price_impact).toFixed(2) + "%"}</td><td><small>${esc(o.router || "")}</small></td>
      <td class="num">${bps(o.gap_bps)}</td><td class="num">${fmt(o.fee_sol, 4)}</td><td class="num">${o.pnl_sol == null ? "–" : signed(o.pnl_sol, 4)}</td>
      <td><small class="muted">${esc(o.error || o.note || "")}</small></td></tr>`).join("") + `</tbody></table></details>` : "";
}
// ---------------- Live tab ----------------
const short = a => a ? a.slice(0, 4) + "…" + a.slice(-4) : "?";
const scan = (kind, id) => `https://solscan.io/${kind}/${id}`;
const KNOWN = { "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC", "So11111111111111111111111111111111111111112": "wSOL" };
const solU = (x, d = 4) => x == null ? "–" : `${fmt(x, d)} SOL` + (EX && EX.sol_usd ? ` <small class="muted">$${(x * EX.sol_usd).toFixed(2)}</small>` : "");
const solS = (x, d = 4) => x == null ? "–" : `<span class="${cls(x)}">${signed(x, d)} SOL</span>` + (EX && EX.sol_usd ? ` <small class="muted">${x < 0 ? "-" : "+"}$${Math.abs(x * EX.sol_usd).toFixed(2)}</small>` : "");
function bar(used, max, label) {
  const f = max ? Math.max(0, Math.min(1, used / max)) : 0;
  return `<div class="lv-bar"><div class="lv-bar-l"><span>${label}</span><b>${esc(String(used == null ? "–" : used))} / ${max}</b></div><div class="lv-track"><i style="width:${(100 * f).toFixed(0)}%" class="${f >= 1 ? "full" : f >= 0.7 ? "warn" : ""}"></i></div></div>`;
}
async function loadLive() {
  await loadExec();
  const v = EX; if (!v) return;
  const lv = v.live || null, ld = v.live_desks || [], L = v.limits || {}, LL = v.live_limits || {}, st = v.state || {};
  const halted = !!st.halted || !!v.kill;
  const m = $("#lv-mode");
  m.className = "pill " + (ld.length ? "halted" : "dryrun");
  m.textContent = ld.length ? `LIVE ON · ${ld.join(", ")}` : "LIVE OFF";
  const hb = v.heartbeat;
  $("#lv-exec").innerHTML = hb ? `executor <b class="${halted ? "neg" : "pos"}">${halted ? "HALTED" : "ok"}</b> · updated ${ago(hb.ts)}` : `<b class="neg">executor not running</b>`;
  $("#lv-kill").classList.toggle("on", !!v.kill);
  $("#lv-kill").textContent = v.kill ? "Kill switch ON (release)" : "Kill switch";
  $("#lv-flat").textContent = v.flatten_pending ? "Flatten requested…" : "Flatten";
  const toks = lv && lv.tokens ? Object.entries(lv.tokens) : [];
  $("#lv-wallet").innerHTML = lv ? `<div class="lv-addr">wallet <code title="${esc(lv.address)}">${short(lv.address)}</code>
      <button class="ex-btn lv-copy" data-a="${esc(lv.address)}">copy</button>
      <a href="${scan("account", lv.address)}" target="_blank" rel="noopener">Solscan ↗</a></div>
    <div class="lv-bal"><b>${lv.sol == null ? "?" : fmt(lv.sol, 4)}</b> SOL${v.sol_usd && lv.sol != null ? ` <span class="muted">≈ $${(lv.sol * v.sol_usd).toFixed(2)}</span>` : ""} <small class="muted">real balance · ${ago(lv.ts)}</small></div>
    <div class="lv-toks">${toks.length ? toks.map(([mt, h]) => `<span class="lv-tok"><a href="${scan("token", mt)}" target="_blank" rel="noopener">${esc(KNOWN[mt] || short(mt))}</a> ${fmt(h.amount / 10 ** h.decimals, 4)}</span>`).join("") : '<span class="muted">no tokens held</span>'}</div>`
    : '<div class="muted">no live wallet yet (create one with python -m bot.wallet_setup)</div>';
  const rs = [...(st.reasons || []), ...((lv && lv.reasons) || []).map(r => "live: " + r)];
  $("#lv-reasons").innerHTML = [...new Set(rs)].map(r => `<div class="neg">⛔ ${esc(r)}</div>`).join("");
  $("#lv-kpis").innerHTML = [
    ["Wallet value", lv ? solU(lv.value) : "–", "SOL + open positions at cost"],
    ["Today (live)", lv ? solS(lv.day_pnl) : "–", "realized, since midnight"],
    ["All-time (live)", lv ? solS(lv.realized) : "–", "realized round trips"],
    ["Open live", lv ? `${lv.open} / ${L.max_open}` : "–", `${L.trade} SOL per trade`],
  ].map(([a, b, c]) => `<div class="kpi"><label>${a}</label><b>${b}</b><small>${c}</small></div>`).join("");
  const md = v.modes || {};
  $("#lv-desks").innerHTML = `<div class="lv-desks">` + Object.keys(md).sort().map(n =>
    `<span class="lv-desk"><b class="dk-link" onclick="openDesk('${esc(n)}')">${esc(n)}</b> <span class="pill ${esc(md[n])}">${esc(md[n])}</span>${(LL.allowed || []).includes(n) ? ' <small class="muted">live allowed</small>' : ""}</span>`).join("") +
    `<span class="lv-desk muted">every other desk <span class="pill">paper</span></span></div>`;
  const lossUsed = lv ? Math.max(0, -(lv.day_pnl || 0)) : null;
  const toStop = lv && lv.value != null ? lv.value - LL.hard_stop : null;
  const reserveLeft = lv && lv.sol != null ? lv.sol - L.reserve : null;
  $("#lv-limits").innerHTML = bar(lv ? lv.open : null, L.max_open, "open positions") +
    (L.daily_loss ? bar(lossUsed == null ? null : +lossUsed.toFixed(4), L.daily_loss, "daily loss used (SOL)") : `<div class="lv-bar"><div class="lv-bar-l"><span>daily loss limit</span><b>off</b></div></div>`) +
    `<div class="lv-bar"><div class="lv-bar-l"><span>distance to hard stop (${LL.hard_stop} SOL)</span><b class="${toStop != null && toStop < 0.05 ? "neg" : ""}">${toStop == null ? "–" : fmt(toStop, 4) + " SOL"}</b></div></div>` +
    `<div class="lv-bar"><div class="lv-bar-l"><span>spendable above the ${L.reserve} SOL fee reserve</span><b>${reserveLeft == null ? "–" : fmt(reserveLeft, 4) + " SOL"}</b></div></div>` +
    (lv && lv.hard_stop ? `<div class="neg">hard stop latched: ${esc(lv.hard_stop.why)} (re-arm: python -m bot.executor --rearm)</div>` : "");
  const P = v.perf || {}, sp = P.speed || {}, rpc = (lv && lv.rpc) || null, E = P.entry_24h || {};
  const sec = x => x == null ? "–" : x < 1 ? `${Math.round(1000 * x)} ms` : `${x.toFixed(1)} s`;
  $("#lv-perf").innerHTML =
    `<div class="lv-bar"><div class="lv-bar-l"><span>signal → quote/send, median of last ${P.lat_n || 0} buys</span><b class="${P.lat_median_s > 3 ? "neg" : "pos"}">${sec(P.lat_median_s)}</b></div></div>` +
    `<div class="lv-bar"><div class="lv-bar-l"><span>executor pass (median / max)</span><b>${sec(sp.median_pass_s)} / ${sec(sp.max_pass_s)}</b></div></div>` +
    `<div class="lv-bar"><div class="lv-bar-l"><span>wallet RPC ${rpc ? `<code>${esc(rpc.host)}</code>` : ""}</span><b>${rpc && rpc.median_ms != null ? Math.round(rpc.median_ms) + " ms" : "–"} · ${rpc && rpc.error_rate != null ? (100 * rpc.error_rate).toFixed(0) + "% errors" : "no calls yet"}</b></div></div>` +
    `<div class="lv-bar"><div class="lv-bar-l"><span>lab-4 signals passing the entry check + $15k live liquidity floor</span><b>${E.checked ? `${E.passed} of ${E.checked}` : "–"}</b></div>` +
    ((E.why || []).length ? `<small class="muted">${E.why.map(w => `${esc(w.error.replace("entry check: ", ""))} ×${w.n}`).join(" · ")}</small>` : "") + `</div>` +
    `<div class="lv-bar"><div class="lv-bar-l"><span>sells by trigger</span><b>${(P.triggers_24h || []).length ? "" : "none yet"}</b></div>` +
    ((P.triggers_24h || []).length ? `<small class="muted">${P.triggers_24h.map(x => `${esc(x.trigger.split(":")[0].replace(/ [+-]?\d.*$/, ""))} ×${x.n}`).join(" · ")}</small>` : "") + `</div>`;
  const ps = v.positions || [];
  $("#lv-pos").innerHTML = ps.length ? `<div class="tscroll"><table><thead><tr><th>Coin</th><th>Desk</th><th>Bought</th><th>Size</th><th>Value now</th><th>P/L</th><th>State</th><th>Tx</th></tr></thead><tbody>` +
    ps.map(p => `<tr><td><b>${esc(p.symbol)}</b></td><td>${esc(p.strategy)}</td><td>${p.ts ? t(p.ts) : "–"}</td><td class="num">${fmt(p.swap, 4)}</td>
      <td class="num">${p.value == null ? "–" : fmt(p.value, 4)}</td><td class="num">${p.pnl == null ? "–" : solS(p.pnl)}</td>
      <td>${esc(p.state)}${p.paper_status === "closed" ? ' <small class="muted">selling</small>' : ""}</td>
      <td>${p.signature ? `<a href="${scan("tx", p.signature)}" target="_blank" rel="noopener">${short(p.signature)}</a>` : "–"}</td></tr>`).join("") + `</tbody></table></div>`
    : '<div class="muted">no open live positions</div>';
  const os = v.live_orders || [];
  $("#lv-orders").innerHTML = os.length ? `<div class="tscroll"><table><thead><tr><th>Time</th><th>Desk</th><th>Coin</th><th>Side</th><th>State</th><th>SOL change</th><th>Net fee</th><th>vs paper</th><th>Round trip</th><th>Latency</th><th>Tx</th><th>Why / note</th></tr></thead><tbody>` +
    os.map(o => `<tr><td>${t(o.ts_done || o.ts_intent)}</td><td>${esc(o.strategy)}${o.mode === "live-test" ? ' <small class="muted">test</small>' : ""}</td><td>${esc(o.symbol || "")}</td><td>${esc(o.side)}</td>
      <td><span class="pill ${o.state === "reconciled" ? "dryrun" : ["failed", "expired"].includes(o.state) ? "halted" : ""}">${esc(o.state)}</span></td>
      <td class="num">${o.sol_delta == null ? "–" : `<span class="${cls(o.sol_delta)}">${signed(o.sol_delta / 1e9, 6)}</span>`}</td>
      <td class="num">${o.net_fee == null ? "–" : fmt(o.net_fee / 1e9, 6)}</td><td class="num">${bps(o.gap_bps)}</td>
      <td class="num">${o.pnl_sol == null ? "–" : solS(o.pnl_sol, 5)}</td>
      <td class="num">${o.lat_s == null ? "–" : o.lat_s.toFixed(1) + " s"}</td>
      <td>${o.signature ? `<a href="${scan("tx", o.signature)}" target="_blank" rel="noopener">${short(o.signature)}</a>` : "–"}</td>
      <td><small class="muted">${esc([o.trigger, o.error || o.note].filter(Boolean).join(" · "))}</small></td></tr>`).join("") + `</tbody></table></div>`
    : '<div class="muted">no live orders yet</div>';
}
document.addEventListener("click", e => {
  const b = e.target.closest(".lv-copy"); if (!b) return;
  navigator.clipboard.writeText(b.dataset.a).then(() => { b.textContent = "copied"; setTimeout(() => b.textContent = "copy", 1200); });
});
$("#lv-kill").onclick = () => $("#ex-kill").onclick().then(loadLive);
$("#lv-flat").onclick = () => $("#ex-flat").onclick().then(loadLive);
$("#ex-kill").onclick = async () => {
  const on = !(EX && EX.kill);
  if (on && !confirm("Turn the kill switch ON? The executor refuses every new entry until you release it.")) return;
  await fetch("/api/exec/kill", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ on }) });
  loadExec();
};
$("#ex-flat").onclick = async () => {
  const isLive = EX && (EX.live_desks || []).length;
  if (!confirm(isLive ? "FLATTEN: sell every LIVE position now for real SOL, and turn the kill switch on?" :
    "Request flatten (sell every dryrun position)? In dryrun this is logged only.")) return;
  await fetch("/api/exec/flatten", { method: "POST" });
  loadExec();
};

// ---------------- strategy (one desk in full) ----------------
let dkName = "lab-4";
function openDesk(name) {
  dkName = name;
  const b = document.querySelector('nav button[data-tab="desk"]'); if (b) { b.hidden = false; b.click(); }
}
$("#dk-pick").onchange = e => { dkName = e.target.value; loadDesk(); };
const dkPct = (x, d = 1) => x == null ? "–" : (x >= 0 ? "+" : "") + (100 * x).toFixed(d) + "%";
const dkTime = ts => ts ? new Date(ts * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "–";
const dkKv = rows => `<table class="dk-kv">${rows.filter(r => r).map(([k, v]) => `<tr><td>${k}</td><td>${v}</td></tr>`).join("")}</table>`;
function dkEquity(pts) {
  if (!pts.length) return '<div class="muted">no closed trades yet</div>';
  const W = 1000, H = 220, P = 30, xs = pts.map(p => p[0]), ys = pts.flatMap(p => [p[1], p[2], 0]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs) || x0 + 1, y0 = Math.min(...ys), y1 = Math.max(...ys);
  const X = x => P + (W - 2 * P) * (x1 > x0 ? (x - x0) / (x1 - x0) : 0.5), Y = y => H - P - (H - 2 * P) * (y1 > y0 ? (y - y0) / (y1 - y0) : 0.5);
  const line = i => pts.map((p, j) => `${j ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[i]).toFixed(1)}`).join("");
  const last = pts[pts.length - 1];
  return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:220px">
    <line x1="${P}" x2="${W - P}" y1="${Y(0)}" y2="${Y(0)}" stroke="currentColor" opacity=".2"/>
    <path d="${line(1)}" fill="none" stroke="#3dd68c" stroke-width="2"/>
    <path d="${line(2)}" fill="none" stroke="#f5a623" stroke-width="1.5" stroke-dasharray="5 4"/>
    <text x="${W - P}" y="${Y(last[1]) - 6}" text-anchor="end" fill="#3dd68c" font-size="13">paper ${signed(last[1], 3)} ${UNIT}</text>
    <text x="${W - P}" y="${Y(last[2]) + 16}" text-anchor="end" fill="#f5a623" font-size="13">real-world ${signed(last[2], 3)} ${UNIT}</text>
    <text x="${P}" y="${H - 8}" font-size="11" opacity=".6">${dkTime(x0)}</text><text x="${W - P}" y="${H - 8}" font-size="11" opacity=".6" text-anchor="end">${dkTime(x1)}</text></svg>`;
}
async function loadDesk() {
  const d = await api("/api/desk?name=" + encodeURIComponent(dkName));
  const pick = $("#dk-pick");
  if (pick.options.length !== d.desks.length) pick.innerHTML = d.desks.map(n => `<option>${esc(n)}</option>`).join("");
  pick.value = d.name;
  document.querySelector('nav button[data-tab="desk"]').textContent = d.name;
  const S = d.stats, R = d.readiness, St = d.standing, O = d.origin || {}, E = d.exits;
  $("#dk-title").textContent = d.name + (St.promising ? " ★" : "");
  $("#dk-head").innerHTML = `<div class="dk-rule">${esc(d.rule_text)}${O.status ? ` <span class="pill">${esc(O.status)}</span>` : ""}</div>
    <div class="dk-kpis">
      <div><small>P/L</small><b class="${cls(S.pnl)}">${signed(S.pnl, 3)}</b><small>${UNIT}</small></div>
      <div><small>real-world P/L</small><b class="${cls(R.real_pnl)}">${signed(R.real_pnl, 3)}</b><small>${UNIT}</small></div>
      <div><small>trades</small><b>${S.n}</b></div><div><small>win rate</small><b>${S.win == null ? "–" : Math.round(100 * S.win) + "%"}</b></div>
      <div><small>avg / trade</small><b>${dkPct(S.avg_ret)}</b></div><div><small>profit factor</small><b>${S.pf == null ? "–" : fmt(S.pf, 2)}</b></div>
      <div><small>max drawdown</small><b>${fmt(S.max_dd, 3)}</b></div><div><small>consistency</small><b>${d.consistency.score ?? "–"}</b><small>${esc(d.consistency.verdict || "")}</small></div>
      <div><small>readiness</small><b>${R.score}</b><small>${esc(R.label)}</small></div>
      <div><small>EV calibration</small><b>${d.ev_calib == null ? "–" : fmt(d.ev_calib, 2)}</b></div></div>`;
  $("#dk-origin").innerHTML = O.source === "built-in" ? dkKv([["origin", "built-in desk; the optimizer tunes its settings"]]) : dkKv([
    ["found by research", `${dkTime(O.found_ts)} (${esc(O.source || "?")} idea${O.base ? " on " + esc(O.base) : ""})`],
    ["backtest", O.robust == null ? "–" : `robust score ${fmt(O.robust, 3)} on ${O.trades_in} trades, profitable on ${O.pos_slices}/${O.n_in} slices`],
    ["unseen data", O.unseen == null ? "–" : `${fmt(O.unseen, 3)} on ${O.trades_out} trades (base desk ${fmt(O.base_unseen, 3)})`],
    ["forward test", O.fwd_trades == null ? "–" : `${O.fwd_trades} trades, ${signed(O.fwd_pnl, 3)}, score ${fmt(O.fwd_score, 3)}`],
    ["went live", dkTime(O.live_ts)], O.ended_ts ? ["ended", dkTime(O.ended_ts)] : null, ["note", esc(O.note || "–")]]);
  const ek = { take_profit: "take profit", stop_loss: "stop loss", trailing_stop: "trailing stop", trail_activate: "trail starts at", max_hold_min: "max hold" };
  const ev = (k, v) => v == null ? "–" : k === "max_hold_min" ? v + " min" : (100 * v).toFixed(1) + "%";
  const L = E.learned;
  $("#dk-exits").innerHTML = `<table><thead><tr><th></th><th>its own</th><th>in use now</th></tr></thead><tbody>` +
    Object.keys(ek).filter(k => E.own[k] != null || E.in_use[k] != null).map(k => `<tr><td>${ek[k]}</td><td class="num">${ev(k, E.own[k])}</td><td class="num">${ev(k, E.in_use[k])}</td></tr>`).join("") +
    `</tbody></table><div class="muted" style="margin-top:8px">${L ? `Learned exits: ${esc(L.status)}, ${esc(L.why || "")}` : "No learned exits yet."}</div>` +
    (d.rules.length ? `<div class="muted" style="margin-top:6px">Entry rules: ${d.rules.map(r => `<code>${esc(r[0])} ${esc(r[1])} ${esc(String(r[2]))}</code>`).join(" and ")}</div>` : "") +
    `<details style="margin-top:6px"><summary class="muted">all settings</summary><pre>${esc(JSON.stringify(d.params, null, 1))}</pre></details>`;
  $("#dk-ready").innerHTML = `<div><b>${R.score}/100 · ${esc(R.label)}</b></div>` + (R.caps || []).map(c => `<div>⛔ capped: ${esc(c)}</div>`).join("") +
    `<table>${Object.entries(R.parts || {}).map(([k, p]) => `<tr><td>${esc(k)}</td><td class="num">${fmt(p.pts, 1)}/${p.max}</td><td><small class="muted">${esc(p.why)}</small></td></tr>`).join("")}</table>`;
  $("#dk-stand").innerHTML = dkKv([["tier", `${esc(St.tier || "–")}${St.size_mult != null ? ` (size ×${St.size_mult})` : ""} <small class="muted">${esc(St.tier_why || "")}</small>`],
    ["capital weight", St.weight == null ? "–" : "×" + fmt(St.weight, 2)], ["base bet", `${St.position_size} ${UNIT}`],
    ["graduated", St.graduated ? "yes, trades as a full desk" : "no"], ["benched", St.benched ? "yes (shadow trades only)" : "no"],
    ["priority", St.promising ? `★ promising: ${esc(St.promising.why)}; first call on the last ${Math.round(100 * St.reserve)}% of the exposure cap, and research tries variants of it` : "not on the promising list"]]);
  $("#dk-equity").innerHTML = dkEquity(d.equity);
  const mx = Math.max(1, ...d.distribution.map(b => b.n));
  const lab = b => b.hi > 100 ? `≥ ${Math.round(100 * b.lo)}%` : `${Math.round(100 * b.lo)}% to ${Math.round(100 * b.hi)}%`;
  $("#dk-dist").innerHTML = `<table>${d.distribution.map(b => `<tr><td>${lab(b)}</td><td style="width:60%"><span class="dk-bar ${b.hi <= 0 ? "neg" : ""}" style="width:${100 * b.n / mx}%"></span></td><td class="num">${b.n}</td></tr>`).join("")}</table>`;
  $("#dk-reasons").innerHTML = `<table><thead><tr><th>ended by</th><th>trades</th><th>won</th><th>P/L</th></tr></thead><tbody>${d.exit_reasons.map(r =>
    `<tr><td>${esc(r.reason)}</td><td class="num">${r.n}</td><td class="num">${r.wins}</td><td class="num ${cls(r.pnl)}">${signed(r.pnl, 3)}</td></tr>`).join("")}</tbody></table>`;
  $("#dk-open").innerHTML = d.open.length ? `<table><thead><tr><th>coin</th><th>opened</th><th>held</th><th>size</th><th>now</th><th>unrealized</th></tr></thead><tbody>${d.open.map(o =>
    `<tr><td>${esc(o.symbol)}</td><td>${dkTime(o.entry_ts)}</td><td class="num">${o.age_min} min</td><td class="num">${fmt(o.size, 3)}</td><td class="num ${cls(o.ret)}">${dkPct(o.ret)}</td><td class="num ${cls(o.upnl)}">${signed(o.upnl, 3)}</td></tr>`).join("")}</tbody></table>`
    : '<div class="muted">nothing open</div>';
  $("#dk-blocked").innerHTML = d.blocked.length ? `<table><thead><tr><th>blocked by</th><th>buys</th><th>finished</th><th>won</th><th>rugs</th><th>avg return</th><th>would have made</th></tr></thead><tbody>${d.blocked.map(b =>
    `<tr><td>${esc(b.blocked_by)}</td><td class="num">${b.n}</td><td class="num">${b.closed ?? 0}</td><td class="num">${b.wins ?? 0}</td><td class="num">${b.rugs ?? 0}</td><td class="num ${cls(b.avg)}">${dkPct(b.avg)}</td><td class="num ${cls(b.pnl)}">${signed(b.pnl, 3)}</td></tr>`).join("")}</tbody></table>`
    : '<div class="muted">no blocked buys</div>';
  $("#dk-trades").innerHTML = `<table><thead><tr><th>coin</th><th>venue</th><th>bought</th><th>held</th><th>size</th><th>pool liquidity</th><th>pool age</th><th>EV</th><th>return</th><th>P/L</th><th>real-world</th><th>ended by</th><th>rug checks</th></tr></thead><tbody>${d.trades.map(t =>
    `<tr><td><b>${esc(t.symbol)}</b>${t.side === "short" ? sideTag(t) : ""}${t.rug ? ' <span class="pill short" title="pulled or lost 60%+">RUG</span>' : ""}</td><td>${esc(t.dex || "–")}</td><td>${dkTime(t.entry_ts)}</td>
    <td class="num">${t.hold_min} min</td><td class="num">${fmt(t.size, 3)}</td><td class="num">${t.liq == null ? "–" : usd(t.liq)}</td><td class="num">${t.pool_age_min == null ? "–" : t.pool_age_min + " min"}</td>
    <td class="num">${t.ev == null ? "–" : dkPct(t.ev)}</td><td class="num ${cls(t.ret)}">${dkPct(t.ret)}</td><td class="num ${cls(t.pnl)}">${signed(t.pnl, 3)}</td><td class="num ${cls(t.real_pnl)}">${signed(t.real_pnl, 3)}</td>
    <td><small>${esc(t.exit_reason || "")}</small></td><td><small class="muted">${esc((t.rug_hits || []).join(", ") || "–")}</small></td></tr>`).join("")}</tbody></table>`;
}

// ---------------- live P/L ticker ----------------
let pnlShown = null, pnlAnim = null;
function pnlTween(to) {
  const el = $("#pnl-big"), from = pnlShown == null ? to : pnlShown, t0 = performance.now(), dur = 700;
  if (pnlShown != null && Math.abs(to - from) > 1e-7) {
    el.classList.add(to > from ? "flash-up" : "flash-down");
    setTimeout(() => el.classList.remove("flash-up", "flash-down"), 900);
  }
  cancelAnimationFrame(pnlAnim);
  const step = now => {
    const k = Math.min(1, (now - t0) / dur), e = 1 - Math.pow(1 - k, 3), v = from + (to - from) * e;
    el.textContent = (v >= 0 ? "+" : "-") + Math.abs(v).toFixed(4) + " SOL";
    el.classList.toggle("pos", v > 0); el.classList.toggle("neg", v < 0);
    if (k < 1) pnlAnim = requestAnimationFrame(step); else pnlShown = to;
  };
  pnlAnim = requestAnimationFrame(step);
}
async function loadPnl() {
  const r = await fetch("/api/exec/pnl"); if (!r.ok) return;
  const v = await r.json();
  const usd = x => v.sol_usd && x != null ? (x >= 0 ? "+$" : "-$") + Math.abs(x * v.sol_usd).toFixed(2) : "";
  pnlTween(v.total);
  $("#pnl-usd").textContent = usd(v.total) + (v.sol_usd ? `  ·  SOL $${v.sol_usd.toFixed(2)}` : "");
  const cls = x => x > 0 ? "pos" : x < 0 ? "neg" : "";
  const sol = x => x == null ? "–" : `<span class="${cls(x)}">${signed(x, 4)}</span>`;
  const pl = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
  $("#pnl-grid").innerHTML =
    `<div>Today<b>${sol(v.today)}</b>${usd(v.today)}${v.daily_limit ? ` · limit -${v.daily_limit}` : " · daily limit: off"}</div>` +
    `<div>All-time<b>${sol(v.total)}</b>${usd(v.total)}</div>` +
    `<div>Realized<b>${sol(v.realized)}</b>${pl(v.trades, "round trip")}</div>` +
    `<div>Open (unrealized)<b>${sol(v.unrealized)}</b>${pl(v.open.length, "position")}</div>` +
    `<div>Win rate<b>${v.win_rate == null ? "–" : Math.round(100 * v.win_rate) + "%"}</b>${v.wins} of ${v.trades}</div>`;
  $("#pnl-desks").innerHTML = Object.entries(v.desks).map(([d, x]) =>
    `<span><b>${esc(d)}</b> ${sol(x.realized + x.unrealized)} SOL · ${pl(x.trades, "trade")}${x.trades ? ` · ${x.wins}W/${x.trades - x.wins}L` : ""}${x.unrealized ? ` · open ${signed(x.unrealized, 4)}` : ""}</span>`).join("")
    || `<span class="muted">no live trades yet</span>`;
  const c = v.curve, W = 240, H = 64;
  if (c.length >= 2) {
    const ys = c.map(p => p[1]).concat([0]), y0 = Math.min(...ys), y1 = Math.max(...ys);
    const sy = y => H - 4 - (H - 8) * (y - y0) / ((y1 - y0) || 1);
    const pts = c.map((p, i) => `${(W * i / (c.length - 1)).toFixed(1)},${sy(p[1]).toFixed(1)}`).join(" ");
    const col = v.total >= 0 ? "var(--good)" : "var(--bad)";
    $("#pnl-spark").innerHTML = `<line x1="0" x2="${W}" y1="${sy(0)}" y2="${sy(0)}" stroke="var(--line)" stroke-dasharray="3 3"/>` +
      `<polyline points="${pts}" fill="none" stroke="${col}" stroke-width="2" vector-effect="non-scaling-stroke"/>` +
      `<circle cx="${W}" cy="${sy(c[c.length - 1][1])}" r="3" fill="${col}"/>`;
  } else $("#pnl-spark").innerHTML = "";
}
setInterval(() => { if (activeTab === "live" && !isCrypto() && !document.hidden) loadPnl().catch(() => {}); }, 1500);

// ---------------- live operations: the execution pipeline in real time ----------------
const OPS_LABEL = { signal: ["Signal", "paper buy"], checks: ["Entry checks", "rug · sell-back · round trip · limits"],
  quote: ["Quote", "Jupiter"], sign: ["Sign", "Keychain wallet"], send: ["Send", "Jupiter Ultra"], landed: ["Landed", "on chain"],
  reconciled: ["Reconciled", "real fills booked"], watch: ["Exit watcher", "real sell quote / 3 s"], sell: ["Sell", "exit sent"],
  closed: ["Closed", "P/L booked"] };
let opsSeen = new Set();
async function loadOps() {
  const r = await fetch("/api/exec/ops"); if (!r.ok) return;
  const v = await r.json();
  const cell = (mode, st) => {
    const c = ((v.counts[mode] || {})[st]) || { ok: 0, skip: 0, fail: 0 };
    const rs = ((v.reasons[mode] || {})[st]) || {};
    const tip = Object.entries(rs).sort((a, b) => b[1] - a[1]).map(([k, n]) => `${k} ×${n}`).join("\n");
    const k = mode === "live" ? "l" : "d";
    if (!c.ok && !c.skip && !c.fail) return `<div><span class="${k}">${mode === "live" ? "L" : "D"}</span> <span class="muted">–</span></div>`;
    return `<div><span class="${k}">${mode === "live" ? "L" : "D"}</span> ${c.ok}` +
      (c.skip ? ` · <span class="muted" title="${esc(tip)}">${c.skip} skip</span>` : "") +
      (c.fail ? ` · <span class="neg" title="${esc(tip)}">${c.fail} fail</span>` : "") +
      (!c.skip && !c.fail && tip ? ` <span class="muted" title="${esc(tip)}">why</span>` : "") + `</div>`;
  };
  const by = {}; for (const f of v.flight) (by[f.stage] = by[f.stage] || []).push(f);
  $("#ops-pipe").innerHTML = v.stages.map(st => {
    const fl = by[st] || [], hot = fl.some(f => f.side !== "hold"), live = fl.some(f => f.mode === "live");
    const [name, sub] = OPS_LABEL[st];
    const pn = st === "closed" ? Object.entries(v.pnl || {}).map(([m, x]) => `<div class="${m === "live" ? "l" : "d"}">${signed(x, 4)} SOL</div>`).join("") : "";
    return `<div class="ops-st ${fl.length ? "on" : ""} ${live ? "live" : ""}"><h4>${name}</h4><small class="sub">${sub}</small>
      <div class="ops-n">${cell("live", st)}${cell("dryrun", st)}${pn}</div>
      <div class="ops-chips">${fl.slice(0, 6).map(f => `<span class="ops-chip ${f.mode} ${f.side !== "hold" ? "moving" : ""}" title="${esc(f.desk)} · ${esc(f.side)} · ${Math.round(f.age)} s">${esc(f.symbol || "?")}</span>`).join("")}${fl.length > 6 ? `<span class="muted">+${fl.length - 6}</span>` : ""}</div></div>`;
  }).join("");
  const sol = sig => sig && sig.length > 40 ? ` <a href="https://solscan.io/tx/${esc(sig)}" target="_blank" rel="noopener">tx ↗</a>` : "";
  const tm = ts => ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "";
  const text = f => {
    if (f.kind !== "order") return esc(f.message);
    const who = `<b>${esc(f.desk)}</b> ${f.side.toUpperCase()} <b>${esc(f.symbol || "")}</b>`;
    const lat = f.lat_s != null ? ` · ${f.lat_s < 1 ? Math.round(1000 * f.lat_s) + " ms" : f.lat_s.toFixed(1) + " s"} from signal` : "";
    if (f.state === "refused") return `${who} <span class="muted">skipped: ${esc(f.error || "")}</span>`;
    if (f.state === "failed" || f.state === "dryrun_fail") return `${who} <span class="neg">failed: ${esc(f.error || "")}</span>`;
    let t = `${who} <span class="muted">${esc(f.state)}</span>`;
    if (f.side === "sell" && f.trigger) t += ` · exit: ${esc(f.trigger)}`;
    if (f.gap_bps != null) t += ` · ${signed(f.gap_bps, 0)} bps vs paper`;
    if (f.pnl != null) t += ` · <span class="${f.pnl >= 0 ? "pos" : "neg"}">${signed(f.pnl, 4)} SOL</span>`;
    return t + lat + sol(f.sig);
  };
  const first = !opsSeen.size;
  $("#ops-feed").innerHTML = v.feed.map(f => {
    const key = `${f.kind}${f.ts}${f.desk || ""}${f.state || ""}`, isNew = !first && !opsSeen.has(key); opsSeen.add(key);
    const m = f.kind === "order" ? f.mode : "sys";
    return `<div class="ops-ev ${isNew ? "new" : ""}"><span class="t">${tm(f.ts)}</span><span class="m ${m}">${m === "sys" ? esc(f.kind) : m}</span><span>${text(f)}</span></div>`;
  }).join("") || `<p class="muted">Nothing yet today.</p>`;
}

// ---------------- migrating (memecoins): desks ready for real money ----------------
let MG = null;
const mgDays = d => d == null ? "–" : d < 1 ? `${Math.round(24 * d)} h` : `${d.toFixed(1)} d`;
const mgModePill = m => `<span class="pill ${esc(m)}">${esc(m)}</span>`;
async function loadMigrate() {
  const r = await fetch("/api/migrate"); if (!r.ok) return;
  const v = MG = await r.json(), L = v.limits;
  $("#mg-sub").textContent = `Leaderboard readiness ≥ ${v.min_score} may go live · a live desk under ${v.withdraw_score} is withdrawn to dryrun automatically`;
  const warn = [];
  if (v.kill) warn.push("Kill switch is ON: nothing can be activated until it is off.");
  if (L.hard_stop_latched) warn.push("The live hard stop is latched: re-arm it (python -m bot.executor --rearm) before activating.");
  $("#mg-banner").innerHTML = warn.map(w => `<div class="mg-warn">${esc(w)}</div>`).join("");
  const gap = g => g ? `<span class="${g.mean < -0.02 ? "neg" : ""}">${signed(100 * g.mean, 1)}%</span> <small class="muted">(${g.n})</small>` : "–";
  const head = `<tr><th>Strategy</th><th>Score</th><th>Trades</th><th>Days</th><th>Paper P/L</th><th title="per trade: dryrun (real Jupiter quotes) minus paper, on the same trades">Dryrun vs paper</th><th>Mode</th><th>Live P/L</th><th></th></tr>`;
  const row = (x, buttons) => `<tr><td><b class="dk-link" onclick="openDesk('${esc(x.name)}')">${esc(x.name)}</b></td>
    <td><b class="${x.score >= v.min_score ? "pos" : x.score < v.withdraw_score ? "neg" : ""}">${x.score}</b> <small class="muted">${esc(x.label || "")}</small></td>
    <td>${x.trades ?? "–"}</td><td>${mgDays(x.days)}</td><td class="${x.pnl >= 0 ? "pos" : "neg"}">${signed(x.pnl, 3)}</td><td>${gap(x.gap)}</td>
    <td>${mgModePill(x.mode)}${x.live_open ? ` <small class="muted">${x.live_open} open live</small>` : ""}${x.selling_now ? ' <small class="neg">selling…</small>' : ""}</td>
    <td>${x.live_pnl == null ? "–" : `<span class="${x.live_pnl >= 0 ? "pos" : "neg"}">${signed(x.live_pnl, 4)} SOL</span> <small class="muted">(${x.live_sells})</small>`}</td>
    <td>${buttons ? buttons(x) : ""}</td></tr>`;
  const btns = x => {
    if (x.mode === "live") return `<button class="mg-btn" onclick="mgWithdraw('${esc(x.name)}')">Withdraw</button>`;
    let h = `<button class="mg-btn go" ${x.blocked && x.blocked.length || x.score < v.min_score ? "disabled" : ""} onclick="mgActivate('${esc(x.name)}')">Activate</button>`;
    if (x.live_open) h += `<button class="mg-btn" onclick="mgWithdraw('${esc(x.name)}')">Sell its live now</button>`;
    if (x.blocked && x.blocked.length && x.score >= v.min_score) h += `<div class="mg-blocked">${x.blocked.map(esc).join(" · ")}</div>`;
    return h;
  };
  $("#mg-list").innerHTML = v.eligible.length ? `<table>${head}${v.eligible.map(x => row(x, btns)).join("")}</table>`
    : `<p class="muted">No strategy scores ${v.min_score} or more yet. The closest ones are below.</p>`;
  $("#mg-almost-sub").textContent = `the next ${v.almost.length} under ${v.min_score}`;
  $("#mg-almost").innerHTML = v.almost.length ? `<table>${head}${v.almost.map(x => row(x, null)).join("")}</table>` : `<p class="muted">–</p>`;
  const bar = (used, max, label, unit = "") => {
    const pct = used == null ? 0 : Math.min(100, 100 * used / max);
    return `<div class="lv-bar"><div class="lv-bar-l"><span>${label}</span><b>${used == null ? "–" : used}${unit} / ${max}${unit}</b></div><div class="lv-track"><i class="${pct >= 100 ? "warn" : ""}" style="width:${pct}%"></i></div></div>`;
  };
  const lossUsed = L.day_pnl < 0 ? +(-L.day_pnl).toFixed(4) : 0;
  $("#mg-limits").innerHTML =
    `<div class="lv-bar"><div class="lv-bar-l"><span>per buy</span><b>${L.per_buy} SOL</b></div></div>` +
    bar(L.open, L.max_open, "open live positions (all desks)") +
    (L.daily_loss ? bar(lossUsed, L.daily_loss, "daily loss used (all desks)", " SOL") : `<div class="lv-bar"><div class="lv-bar-l"><span>daily loss limit</span><b>off</b></div></div>`) +
    `<div class="lv-bar"><div class="lv-bar-l"><span>hard stop: wallet value under</span><b>${L.hard_stop} SOL${L.wallet_value != null ? ` · now ${fmt(L.wallet_value, 4)}` : ""}</b></div></div>` +
    `<div class="lv-bar"><div class="lv-bar-l"><span>fee reserve kept in the wallet</span><b>${L.fee_reserve} SOL</b></div></div>`;
  const when = ts => new Date(ts * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  $("#mg-log").innerHTML = (v.log || []).length ? `<table><tr><th>Time</th><th>Action</th><th>Strategy</th><th>Score</th><th>Why</th></tr>` +
    v.log.map(e => `<tr><td>${when(e.ts)}</td><td><b class="${e.action === "activate" ? "neg" : ""}">${esc(e.action)}</b></td><td>${esc(e.desk)}</td><td>${e.score ?? "–"}</td><td style="white-space:normal">${esc(e.why)}</td></tr>`).join("") + `</table>`
    : `<p class="muted">Nothing activated or withdrawn yet.</p>`;
}
function mgModal(title, body, { input = false, buttons = [] } = {}) {
  $("#mg-m-title").textContent = title;
  $("#mg-m-body").innerHTML = body;
  const inp = $("#mg-m-input"); inp.hidden = !input; inp.value = ""; inp.placeholder = input || "";
  $("#mg-m-err").textContent = "";
  const bx = $("#mg-m-btns"); bx.innerHTML = "";
  const close = () => { $("#mg-modal").hidden = true; };
  const cancel = document.createElement("button"); cancel.className = "mg-btn"; cancel.textContent = "Cancel"; cancel.onclick = close; bx.appendChild(cancel);
  for (const b of buttons) {
    const el = document.createElement("button"); el.className = "mg-btn" + (b.go ? " go" : ""); el.textContent = b.label;
    el.onclick = async () => {
      el.disabled = true; $("#mg-m-err").textContent = "";
      try {
        const r = await fetch(b.url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(b.body(inp.value)) });
        const j = await r.json().catch(() => ({}));
        if (!r.ok) { $("#mg-m-err").textContent = j.error || `refused (${r.status})`; el.disabled = false; return; }
        close(); loadMigrate();
      } catch (e) { $("#mg-m-err").textContent = "no answer from the dashboard"; el.disabled = false; }
    };
    bx.appendChild(el);
  }
  $("#mg-modal").hidden = false;
  if (input) inp.focus();
}
function mgActivate(name) {
  const x = (MG && MG.eligible || []).find(e => e.name === name) || {}, L = (MG && MG.limits) || {};
  mgModal(`Deploy ${name} to LIVE`, `<p><b class="neg">This trades real SOL from your wallet.</b> From now on every new ${esc(name)} paper buy is also bought for real.</p>
    <ul><li>Readiness score ${x.score ?? "–"} (needs ${MG ? MG.min_score : 60})</li>
    <li>${L.per_buy} SOL per buy · max ${L.max_open} open · ${L.daily_loss ? L.daily_loss + " SOL daily loss" : "daily loss limit off"} · hard stop under ${L.hard_stop} SOL (shared by every live desk)</li>
    <li>Withdrawn automatically if its score falls under ${MG ? MG.withdraw_score : 55}</li></ul>
    <p>Type <code>${esc(name)}</code> to confirm.</p>`,
    { input: name, buttons: [{ label: "Activate live", go: true, url: "/api/migrate/activate", body: typed => ({ name, typed }) }] });
}
function mgWithdraw(name) {
  const x = (MG && MG.eligible || []).find(e => e.name === name) || {};
  const live = x.mode === "live", n = x.live_open || 0;
  const btns = [];
  if (live) btns.push({ label: n ? "Withdraw (positions exit normally)" : "Withdraw", url: "/api/migrate/withdraw", body: () => ({ name }) });
  if (n) btns.push({ label: live ? "Withdraw and sell now" : "Sell its live positions now", go: true, url: "/api/migrate/withdraw", body: () => ({ name, sell_now: true }) });
  mgModal(live ? `Withdraw ${name} from live` : `${name}: sell its live positions`,
    `<p>${live ? `${esc(name)} goes back to dryrun: no new real buys.` : `${esc(name)} is already back in dryrun.`}</p>` +
    (n ? `<p>It holds <b>${n}</b> live position(s). Either let them exit by the normal rules (paper exit, stop, liquidity watcher), or sell them now at market. "Sell now" only sells ${esc(name)}'s positions; other live desks are untouched.</p>` : "<p>It holds no live positions.</p>"),
    { buttons: btns });
}
document.addEventListener("keydown", e => { if (e.key === "Escape" && !$("#mg-modal").hidden) $("#mg-modal").hidden = true; });


// ---------------- graduation pipeline (memecoins, paper only): Newbie Graduate + Promising Candidates ----------------
const GR = { confirm: {}, err: {}, nb: null, pc: null, busy: false };
const grHms = sec => { sec = Math.max(0, Math.round(sec)); const h = (sec / 3600) | 0, m = ((sec % 3600) / 60) | 0, x = sec % 60; return `${h}h ${String(m).padStart(2, "0")}m ${String(x).padStart(2, "0")}s`; };
const grPct = (x, d = 1) => x == null ? "–" : (x >= 0 ? "+" : "") + (100 * x).toFixed(d) + "%";
const grWhen = ts => ts ? new Date(ts * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "–";
function grChecks(checks) {
  return `<div class="gr-checks">${(checks || []).map(c => `<div class="gr-ck ${c.ok ? "ok" : "bad"}" title="needs: ${esc(c.need)}"><i>${c.ok ? "✓" : "✗"}</i><span>${esc(c.label)}</span><b>${esc(c.value)}</b></div>`).join("")}</div>`;
}
function grStats(d, label) {
  if (!d) return "";
  return `<div class="gr-stats"><div><label>${esc(label)} P/L</label><b class="${cls(d.pnl)}">${money(d.pnl)} <small>${MU()}</small></b><small>${d.open ? `incl. ${d.open} open` : "realized"}</small></div>
    <div><label>Trades</label><b>${d.trades}</b><small>${d.open} open</small></div>
    <div><label>Win rate</label><b>${d.win_rate == null ? "–" : Math.round(100 * d.win_rate) + "%"}</b><small>avg ${grPct(d.mean_ret)}</small></div>
    <div><label>Rugs</label><b class="${d.rugs ? "neg" : ""}">${d.rugs}</b><small>pool pulled / -90%+</small></div></div>`;
}
function grCurve(curve) {
  if (!curve || curve.length < 2) return `<div class="gr-curve empty muted">equity curve appears after 2 closed trades</div>`;
  const W = 300, H = 60, xs = curve.map(c => c[0]), ys = [0, ...curve.map(c => c[1])];
  const x0 = xs[0], x1 = xs[xs.length - 1] || x0 + 1, lo = Math.min(...ys), hi = Math.max(...ys), sp = hi - lo || 1;
  const X = x => 4 + (W - 8) * (x - x0) / ((x1 - x0) || 1), Y = y => H - 4 - (H - 8) * (y - lo) / sp;
  const pts = curve.map(c => `${X(c[0]).toFixed(1)},${Y(c[1]).toFixed(1)}`).join(" ");
  const last = curve[curve.length - 1][1];
  return `<svg class="gr-curve" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"><line x1="0" x2="${W}" y1="${Y(0)}" y2="${Y(0)}" class="zero"/><polyline points="${pts}" class="${last >= 0 ? "up" : "down"}"/></svg>`;
}
function grTrades(rows) {
  if (!rows || !rows.length) return `<p class="muted">No paper trades yet.</p>`;
  return `<table class="gr-trades"><tr><th>Coin</th><th>Opened</th><th>Return</th><th>Exit</th></tr>${rows.slice(0, 6).map(r => {
    const ret = r.status === "open" ? (r.last_price && r.entry_price ? r.last_price / r.entry_price - 1 : null) : r.ret;
    return `<tr><td>${esc(r.symbol || (r.mint || "").slice(0, 6))}${r.rug ? ' <span class="pill rejected">rug</span>' : ""}</td><td>${t(r.entry_ts)}</td>
      <td class="${cls(ret)}">${grPct(ret)}${r.status === "open" ? ' <span class="pill open">open</span>' : ""}</td><td class="muted">${esc(r.exit_reason || "")}</td></tr>`;
  }).join("")}</table>`;
}
function grConfirmBar(id, kind) {
  const what = kind === "drop" ? `Drop strategy #${id} for good? It stops now and goes on the blacklist: research will never bring it (or a near copy) back. This can't be undone.`
    : `Retire candidate #${id}? Its paper desk stops now (open paper positions close at their last price).`;
  return `<div class="gr-confirm"><span>${what}</span><span><button class="mg-btn go" onclick="grAct('${kind}', ${id}, true)">${kind === "drop" ? "Yes, drop it" : "Yes, retire it"}</button><button class="mg-btn" onclick="grCancel(${id})">Cancel</button></span></div>`;
}
function grCard(x, mode) {
  const nb = x.newbie || {}, desk = x.desk || {};
  const live = mode === "nb" ? nb : desk;
  let head;
  if (mode === "nb") {
    head = x.stage === "newbie"
      ? `<span class="pill st-live">trading</span> <span class="gr-count" data-exp="${x.expires_ts}">${grHms(x.remaining_s)}</span> <span class="muted">left of ${GR.nb ? GR.nb.lifespan_h : 12} h</span>`
      : `<span class="pill rollback">awaiting your decision</span> <span class="muted">lifespan ended ${grWhen(x.awaiting_ts)}</span>`;
  } else {
    head = `<span class="pill st-live">paper desk pc-${x.id}</span> <span class="muted">promoted ${grWhen(x.promoted_ts)}</span>`
      + (x.lab_ready ? `<div class="muted">${x.lab_ready.ok ? "ready for a lab slot: " : "to reach lab: "}${esc(x.lab_ready.why)}</div>` : "");
  }
  const m = x.metrics || {};
  const btns = mode === "nb"
    ? `<button class="mg-btn gr-promote" onclick="grAct('promote', ${x.id})">Promote</button><button class="mg-btn go" onclick="grAsk(${x.id}, 'drop')">Drop</button>`
    : `<button class="mg-btn go" onclick="grAsk(${x.id}, 'retire')">Retire</button>`;
  return `<div class="gr-card ${x.stage}">
    <div class="gr-top"><div><b class="gr-name">Strategy #${x.id}</b> <span class="muted">${mode === "nb" ? "nb" : "pc"}-${x.id} · graduated ${grWhen(x.graduated_ts)}</span></div><div>${head}</div></div>
    <div class="gr-rules">${esc(x.summary)}</div>
    ${grStats(live, mode === "nb" ? "Paper" : "Desk")}
    ${mode === "pc" ? grCurve(desk.curve) + `<div class="gr-sub muted">Newbie stage: ${money(nb.pnl)} ${MU()} over ${nb.trades} trades, ${nb.rugs} rugs</div>` : ""}
    <details class="gr-det"${mode === "nb" && x.stage === "awaiting" ? " open" : ""}><summary>Research checks <span class="muted">(${(x.checks || []).filter(c => c.ok).length}/${(x.checks || []).length} passed · backtest ${m.n ?? "–"} trades, adjusted ${grPct(m.mean_adj)} a trade)</span></summary>${grChecks(x.checks)}</details>
    <details class="gr-det"><summary>Recent paper trades</summary>${grTrades(live.recent)}</details>
    <div class="gr-actions">${GR.confirm[x.id] ? grConfirmBar(x.id, GR.confirm[x.id]) : btns}<span class="gr-err neg">${esc(GR.err[x.id] || "")}</span></div>
  </div>`;
}
function grAsk(id, kind) { GR.confirm[id] = kind; GR.err[id] = ""; renderGrad(); }
function grCancel(id) { delete GR.confirm[id]; renderGrad(); }
async function grAct(kind, id, confirmed = false) {
  if (GR.busy) return;
  GR.busy = true; GR.err[id] = "";
  try {
    const r = await fetch(`/api/grad/${kind}`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ id, confirm: confirmed }) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) GR.err[id] = j.error || `refused (${r.status})`; else delete GR.confirm[id];
  } catch (e) { GR.err[id] = "no answer from the dashboard"; }
  GR.busy = false;
  await loadGrad(true);
}
function renderGrad() {
  if (GR.nb && activeTab === "newbies") {
    const v = GR.nb;
    $("#nb-list").innerHTML = v.newbies.length ? v.newbies.map(x => grCard(x, "nb")).join("")
      : `<div class="gr-empty"><b>No newbie graduates right now.</b><p class="muted">A strategy lands here only after it passes every research check below on rug-aware, real-price-adjusted backtests. The research runs every 30 min; see why recent ideas failed in the Research card.</p></div>`;
    $("#nb-dropped-sum").textContent = `${v.dropped.length} blacklisted`;
    $("#nb-dropped").innerHTML = v.dropped.length ? `<table><tr><th>#</th><th>Dropped</th><th>Strategy</th></tr>${v.dropped.map(d => `<tr><td>${d.id}</td><td>${grWhen(d.ended_ts)}</td><td class="idea">${esc(d.summary)}</td></tr>`).join("")}</table>` : `<p class="muted">Nothing dropped yet.</p>`;
  }
  if (GR.pc && activeTab === "candidates") {
    const v = GR.pc;
    $("#pc-list").innerHTML = v.candidates.length ? v.candidates.map(x => grCard(x, "pc")).join("")
      : `<div class="gr-empty"><b>No promising candidates yet.</b><p class="muted">Promote a strategy from the Newbie Graduate tab to give it an ongoing paper desk here.</p></div>`;
    $("#pc-retired-sum").textContent = `${v.retired.length} retired`;
    $("#pc-retired").innerHTML = v.retired.length ? `<table><tr><th>#</th><th>Retired</th><th>Desk P/L</th><th>Trades</th><th>Strategy</th></tr>${v.retired.map(d => `<tr><td>${d.id}</td><td>${grWhen(d.ended_ts)}</td><td class="${cls(d.desk && d.desk.pnl)}">${money(d.desk && d.desk.pnl)}</td><td>${d.desk ? d.desk.trades : "–"}</td><td class="idea">${esc(d.summary)}</td></tr>`).join("")}</table>` : `<p class="muted">Nothing retired yet.</p>`;
  }
}
const RS_SHOW = 10;
function renderGradResearch(v) {
  const hc = v.haircut, T = v.thresholds, ta = v.tally_24h || {};
  $("#rs2-sub").textContent = v.last_run ? `last research run ${ago(v.last_run.ts)} · last 24 h: ${ta.graduated || 0} graduated, ${ta.passed || 0} passed but waited, ${ta.failed || 0} failed · ${v.blacklist} blacklisted` : "waiting for the first research run";
  $("#rs2-head").innerHTML = `<div><label>Real-price haircut</label><b>${hc ? `-${(100 * hc.gap).toFixed(1)}% a trade, ${(100 * hc.hidden_rug).toFixed(1)}% hidden rugs` : "defaults"}</b><small>${hc ? `from ${hc.n} dryrun trades quoted on Jupiter (shrunk toward defaults)` : ""}</small></div>
    <div><label>Rugs</label><b>pool pulled = -100%</b><small>also: untradeable venues left out${(v.recent[0] && v.recent[0].metrics.bad_venues) ? ` (${v.recent[0].metrics.bad_venues.join(", ")})` : ""}</small></div>
    <div><label>Must pass</label><b>${T.min_trades}+ trades · ≥ ${grPct(T.min_expectancy)} · DD ≤ ${Math.round(100 * T.max_dd)}% · rugs ≤ ${Math.round(100 * T.max_rug_rate)}%</b><small>+ edge over no-rules, top ${Math.round(100 * T.trim_top)}% removed, out of sample, rug-peak hours, not a duplicate</small></div>`;
  $("#rs2-list").innerHTML = v.recent.length ? `<table class="gr-rs"><tr><th>Tested</th><th>Idea</th><th>Trades</th><th>Paper</th><th>Adjusted</th><th>Rugs</th><th>Checks</th></tr>${[...v.recent].sort((a, b) => (b.graduated - a.graduated) || (b.passed - a.passed) || ((b.metrics || {}).mean_adj ?? -9) - ((a.metrics || {}).mean_adj ?? -9)).slice(0, RS_SHOW).map(r => {
    const m = r.metrics || {}, ck = r.checks || [];
    return `<tr><td>${ago(r.ts)}</td><td class="idea">${esc(r.summary)}</td><td>${m.n ?? "–"}${m.skipped_venue ? ` <small class="muted" title="trades on venues Jupiter can't trade, left out">-${m.skipped_venue}</small>` : ""}</td>
      <td class="${cls(m.mean_raw)}">${grPct(m.mean_raw)}</td><td class="${cls(m.mean_adj)}"><b>${grPct(m.mean_adj)}</b></td><td>${m.rugs ?? "–"}</td>
      <td>${r.graduated ? `<span class="pill passed">graduated #${r.sid}</span>` : r.passed ? `<span class="pill rs-ready">passed</span> <small class="muted">${esc(r.failed || "")}</small>` : `<span class="gr-dots" title="${esc("failed: " + (r.failed || ""))}">${ck.map(c => `<i class="${c.ok ? "ok" : "bad"}" title="${esc(c.label)}: ${esc(c.value)}"></i>`).join("")}</span> <small class="muted">${ck.filter(c => !c.ok).length} of ${ck.length} failed</small>`}</td></tr>`;
  }).join("")}</table>${v.recent.length > RS_SHOW ? `<p class="muted gr-rs-more">Best ${RS_SHOW} of ${v.recent.length} recent ideas shown, ranked by adjusted return · hover the dots for each check</p>` : ""}` : `<p class="muted">No ideas tested by the pipeline yet: the research brain hands them over on its next run.</p>`;
}
async function loadGrad(force = false) {
  if (isCrypto()) return;
  const counts = async () => {
    const [nb, pc] = await Promise.all([api("/api/grad/newbies"), api("/api/grad/candidates")]);
    GR.nb = nb; GR.pc = pc;
    $("#nav-nb").textContent = nb.newbies.length || "";
    $("#nav-pc").textContent = pc.candidates.length || "";
  };
  await counts();
  if (activeTab === "newbies") renderGradResearch(await api("/api/grad/research"));
  renderGrad();
}
setInterval(() => document.querySelectorAll(".gr-count[data-exp]").forEach(el => { el.textContent = grHms(+el.dataset.exp - Date.now() / 1000); }), 1000);

// ---------------- main loop ----------------
async function refresh() {
  try {
    if (onOverview()) { await loadOverview(); await Promise.all([pollPipeline(), loadFloor()]); }
    if (activeTab === "home" && !isCrypto()) await loadHome();
    if (activeTab === "pnl" && !isCrypto()) await loadEqChart();
    if (activeTab === "trades") await loadTrades();
    if (activeTab === "tokens") await loadTokens();
    if (activeTab === "leaders" && !document.querySelector("#lb-table .rd:hover")) await loadLeaders();
    if (activeTab === "live" && !isCrypto() && !document.querySelector("#tab-live details[open]")) await loadLive();
    if (activeTab === "live" && !isCrypto()) await loadOps();
    if (activeTab === "desk" && !document.querySelector("#tab-desk details[open]")) await loadDesk();
    if (activeTab === "migrate" && !isCrypto() && $("#mg-modal").hidden) await loadMigrate();
    if (activeTab === "brain") { await loadBrain(); await loadOpenSections(); }
    if ((activeTab === "newbies" || activeTab === "candidates") && !isCrypto() && !Object.keys(GR.confirm).length) await loadGrad();
    if (activeTab === "positions" && !isCrypto() && $("#op-modal").hidden) await loadPositions();
    if (activeTab === "ladder" && !isCrypto() && LD.confirm == null) await loadLadder();
  } catch (e) { /* connection state already shown */ }
}

loadMeta().finally(() => {
buildDiagram();
const startHash0 = location.hash.slice(1).split("&")[0];
const OLD_TABS = ["tuning", "research", "news", "tm", "smart", "tracker"];
if (OLD_TABS.includes(startHash0)) { const d = document.querySelector(`.bsec[data-sec="${startHash0}"]`); if (d) d.open = true; }
let startHash = startHash0 === "diagram" ? "overview" : (OLD_TABS.includes(startHash0) || startHash0 === "learning") ? "brain" : startHash0;
if (!isCrypto()) { mergeHome(); if (startHash === "overview" || !startHash) startHash = "home"; }
const startTab = ((startHash === "live" || startHash === "migrate" || startHash === "control") && isCrypto()) ? null
  : document.querySelector(`nav button[data-tab="${startHash || (isCrypto() ? "overview" : "home")}"]`);
if (startTab) startTab.click(); else refresh();
setTimeout(arrive, 350);
});
setInterval(() => { if (!document.hidden) refresh(); }, 4000);  // no polling while the page is in the background
setInterval(() => { if (!document.hidden) pollEvents().catch(() => {}); }, 1000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
setInterval(() => $("#clock").textContent = new Date().toLocaleString(), 1000);
window.addEventListener("resize", () => { if (onOverview()) loadOverview().catch(() => {}); if (activeTab === "pnl") loadEqChart().catch(() => {}); });
setInterval(() => { if (activeTab === "live" && !isCrypto() && !document.hidden) loadOps().catch(() => {}); }, 1500);
setInterval(() => { if (!isCrypto() && activeTab !== "newbies" && activeTab !== "candidates") loadGrad().catch(() => {}); }, 30000);


// ---------------- sound cues + toasts ----------------
// Alerts: newbie graduated, newbie awaiting your decision, worker crash/restart, big win (+50%), rug.
// Trades: every paper buy, and exits (win and loss sound different). Each group mutes on its own (saved), trades can
// be limited to one desk. Events come from /api/cues with a cursor: a fresh page starts at "now", so nothing replays.
const SND = {
  ctx: null, cursor: -1, sv: -1,
  get: (k, d) => { const v = localStorage.getItem("snd." + k); return v == null ? d : v; },
  set: (k, v) => localStorage.setItem("snd." + k, v),
};
const CUE_GROUP = { model: "alerts", buy: "trades", win: "trades", loss: "trades", bigwin: "alerts", rug: "alerts",
                    graduated: "alerts", awaiting: "alerts", crash: "alerts" };
const CUE_LABEL = { model: "Model retrained", buy: "Buy", win: "Win", loss: "Loss", bigwin: "Big win", rug: "Rug", graduated: "Newbie graduated",
                    awaiting: "Awaiting your decision", crash: "Worker restarted" };
function tone(t0, freq, dur, type = "sine", vol = 0.18, freqEnd = null) {
  const c = SND.ctx, o = c.createOscillator(), g = c.createGain();
  o.type = type; o.frequency.setValueAtTime(freq, t0);
  if (freqEnd) o.frequency.exponentialRampToValueAtTime(freqEnd, t0 + dur);
  g.gain.setValueAtTime(0.0001, t0); g.gain.exponentialRampToValueAtTime(vol, t0 + 0.01);
  g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
  o.connect(g).connect(c.destination); o.start(t0); o.stop(t0 + dur + 0.02);
}
const SOUNDS = {
  buy: t => tone(t, 660, 0.09, "sine", 0.12, 880),
  win: t => { tone(t, 1047, 0.1); tone(t + 0.09, 1319, 0.16); },
  loss: t => { tone(t, 523, 0.12, "triangle", 0.16); tone(t + 0.11, 392, 0.2, "triangle", 0.16); },
  bigwin: t => [523, 659, 784, 1047, 1319].forEach((f, i) => tone(t + i * 0.08, f, 0.18, "square", 0.07)),
  rug: t => { tone(t, 220, 0.6, "sawtooth", 0.16, 45); tone(t + 0.05, 110, 0.6, "square", 0.06, 30); },
  graduated: t => [[523, 0], [659, .12], [784, .24], [1047, .36], [784, .5], [1047, .6]].forEach(([f, d]) => tone(t + d, f, 0.22, "triangle", 0.18)),
  awaiting: t => { tone(t, 1568, 0.5, "sine", 0.16); tone(t + 0.35, 1175, 0.7, "sine", 0.16); },
  model: t => [880, 1175, 1568].forEach((f, i) => { tone(t + i * 0.07, f, 0.12, "sine", 0.13); tone(t + 0.3 + i * 0.07, f * 1.5, 0.12, "sine", 0.08); }),
  crash: t => { tone(t, 150, 0.14, "square", 0.12); tone(t + 0.2, 150, 0.14, "square", 0.12); tone(t + 0.4, 110, 0.25, "square", 0.12); },
};
function playCue(kind) {
  if (!SND.ctx || !SOUNDS[kind]) return;
  if (SND.ctx.state === "suspended") SND.ctx.resume();
  SOUNDS[kind](SND.ctx.currentTime + 0.02);
}
function cueToast(kind, text) {
  const box = $("#toasts"), el = document.createElement("div");
  el.className = "cue-toast t-" + kind;
  el.innerHTML = `<b>${esc(CUE_LABEL[kind] || kind)}</b><span>${esc(text)}</span>`;
  box.prepend(el);
  while (box.children.length > 5) box.lastChild.remove();
  setTimeout(() => el.classList.add("out"), 6000);
  setTimeout(() => el.remove(), 6600);
}
function cueWanted(c) {
  const grp = CUE_GROUP[c.kind];
  if (grp === "alerts") return SND.get("alerts", "1") === "1";
  if (SND.get("trades", "1") !== "1") return false;
  const f = SND.get("desk", "");
  return !f || (f === "pipeline" ? /^(nb|pc)-/.test(c.desk || "") : c.desk === f);
}
async function pollCues() {
  if (isCrypto()) return;
  const r = await api(`/api/cues?after=${SND.cursor}&sv=${SND.sv}`);
  SND.cursor = r.cursor; SND.sv = r.sv;
  let played = 0;
  for (const c of r.cues) {
    if (!cueWanted(c)) continue;
    cueToast(c.kind, c.text);
    if (SND.ctx && played < 3) { setTimeout(() => playCue(c.kind), played * 450); played++; }  // a burst plays 3 at most
  }
}
function sndDesks() {
  const sel = $("#snd-desk"), cur = SND.get("desk", "");
  const names = Object.keys(lastStrats || {}).sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
  const opts = [["", "all desks"], ["pipeline", "newbie/candidate desks"], ...names.map(n => [n, n])];
  if (sel.options.length !== opts.length) {
    sel.innerHTML = opts.map(([v, l]) => `<option value="${esc(v)}">${esc(l)}</option>`).join("");
    sel.value = cur;
  }
}
function initSound() {
  if (isCrypto()) return;
  $("#snd").hidden = false;
  const on = () => {
    SND.ctx = SND.ctx || new (window.AudioContext || window.webkitAudioContext)();
    SND.ctx.resume(); SND.set("enabled", "1");
    $("#snd-enable").hidden = true; $("#snd-panel").hidden = false; sndDesks();
  };
  $("#snd-enable").onclick = () => { on(); playCue("buy"); };
  if (SND.get("enabled", "0") === "1") {  // remembered: show the panel; audio starts on the first click anywhere
    $("#snd-enable").hidden = true; $("#snd-panel").hidden = false; setTimeout(sndDesks, 3000);
    document.addEventListener("pointerdown", () => on(), { once: true });
  }
  $("#snd-alerts").checked = SND.get("alerts", "1") === "1";
  $("#snd-trades").checked = SND.get("trades", "1") === "1";
  $("#snd-alerts").onchange = e => SND.set("alerts", e.target.checked ? "1" : "0");
  $("#snd-trades").onchange = e => SND.set("trades", e.target.checked ? "1" : "0");
  $("#snd-desk").onchange = e => SND.set("desk", e.target.value);
  $("#snd-desk").onfocus = sndDesks;
  $("#snd-test").onclick = () => { on(); Object.keys(SOUNDS).forEach((k, i) => setTimeout(() => { playCue(k); cueToast(k, "test sound"); }, i * 900)); };
  pollCues().catch(() => {});
  setInterval(() => { if (!document.hidden) pollCues().catch(() => {}); }, 4000);
  setInterval(sndDesks, 30000);
}
setTimeout(initSound, 1500);


// ---------------- Learning tab (self-learning loop) ----------------
const lnPct = (x, d = 0) => x == null ? "–" : (100 * x).toFixed(d) + "%";
function lnBars(obj, title) {
  const rows = Object.entries(obj).sort((a, b) => b[1] - a[1]);
  return `<div class="ln-sub">${esc(title)}</div>` + rows.map(([k, v]) => `<div class="ln-bar"><span class="ln-k">${esc(k)}</span>
    <span class="ln-track"><span style="width:${Math.max(1, 100 * v)}%"></span></span><span class="ln-v">${lnPct(v)}</span></div>`).join("");
}
async function loadLearning(pre) {
  if (isCrypto()) return;
  const d = pre || await api("/api/selflearn");
  const a = d.active, last = d.models[0];
  $("#ln-kpis").innerHTML = [
    ["Active model", a ? `v${a.version}` : "none yet", a ? `trained ${new Date(a.ts * 1000).toLocaleTimeString()}` : "needs 200 closed trades"],
    ["Rug AUC (held out)", a && a.auc != null ? a.auc.toFixed(2) : "–", "0.5 = coin flip, 1.0 = perfect"],
    ["Log-loss", a ? a.logloss.toFixed(4) : "–", last && last.prev_logloss != null ? `last try ${last.logloss.toFixed(4)} vs ${last.prev_logloss.toFixed(4)}` : "lower is better"],
    ["Learned from", (d.samples.n ?? 0).toLocaleString(), `${d.samples.rugs ?? 0} rugs · ${(d.by_src?.tracker?.n || 0).toLocaleString()} are tracker coins`],
    ["Meta-brain rug input", d.meta_rug?.on ? "on" : "waiting", d.meta_rug ? `${d.meta_rug.used}/${d.meta_rug.needs} scored buys · only shrinks or skips` : "–"],
  ].map(([l, v, s]) => `<div class="ln-kpi"><label>${l}</label><b>${v}</b><span class="muted">${esc(String(s))}</span></div>`).join("");
  $("#ln-alloc").innerHTML = lnBars(d.allocation.gen, "Idea generators") + lnBars(d.allocation.fam, "Memecoin families (when a family idea is drawn)");
  const maxW = Math.max(...d.top_features.map(f => Math.abs(f.weight)), 0.01);
  $("#ln-model").innerHTML = (d.top_features.length ? `<div class="ln-sub">Feature weights (+ = more rugs)</div>` + d.top_features.map(f =>
    `<div class="ln-bar"><span class="ln-k">${esc(f.feature)}</span><span class="ln-track ln-sign"><span class="${f.weight > 0 ? "bad" : "good"}" style="width:${50 * Math.abs(f.weight) / maxW}%;${f.weight > 0 ? "left:50%" : `right:50%`}"></span></span><span class="ln-v">${f.weight > 0 ? "+" : ""}${f.weight.toFixed(2)}</span></div>`).join("") : `<p class="muted">No active model yet.</p>`) +
    (d.calibration.length ? `<div class="ln-sub">Calibration (newest 800 trades)</div><table class="ln-t"><tr><th>P(rug)</th><th>trades</th><th>predicted</th><th>actual</th></tr>` +
      d.calibration.map(c => `<tr><td>${c.band}</td><td>${c.n}</td><td>${lnPct(c.predicted, 1)}</td><td>${lnPct(c.actual, 1)}</td></tr>`).join("") + `</table>` : "");
  $("#ln-versions").innerHTML = `<table class="ln-t"><tr><th>v</th><th>time</th><th>train/val</th><th>log-loss</th><th>vs active</th><th>AUC</th><th></th></tr>` +
    d.models.map(m => `<tr><td>v${m.id}</td><td>${new Date(m.ts * 1000).toLocaleTimeString()}</td><td>${m.n_train}/${m.n_val}</td><td>${m.logloss.toFixed(4)}</td>
      <td>${m.prev_logloss != null ? m.prev_logloss.toFixed(4) : "–"}</td><td>${m.auc != null ? m.auc.toFixed(2) : "–"}</td>
      <td>${m.promoted ? '<span class="good">promoted</span>' : '<span class="muted">kept on shelf</span>'}</td></tr>`).join("") + `</table>`;
  $("#ln-charges").innerHTML = d.charges.length ? `<table class="ln-t"><tr><th>time</th><th>price gap</th><th>hidden rugs</th><th>dryrun pairs</th></tr>` +
    d.charges.slice(0, 12).map(c => `<tr><td>${new Date(c.ts * 1000).toLocaleTimeString()}</td><td>${lnPct(c.gap, 1)}</td><td>${lnPct(c.hidden_rug, 1)}</td><td>${c.n}</td></tr>`).join("") + `</table>`
    : `<p class="muted">Recorded after the next research run.</p>`;
}


// ---------------- futuristic theme: flash a number when it changes ----------------
(() => {
  if (window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const seen = new WeakMap();
  const tick = el => { el.classList.remove("fx-tick"); void el.offsetWidth; el.classList.add("fx-tick"); };
  const watch = () => document.querySelectorAll(".kpi b, .ln-kpi b").forEach(el => {
    if (seen.has(el)) return;
    seen.set(el, el.textContent);
    new MutationObserver(() => { if (el.textContent !== seen.get(el)) { seen.set(el, el.textContent); tick(el); } })
      .observe(el, { childList: true, characterData: true, subtree: true });
  });
  watch(); setInterval(watch, 5000);
})();


// ---------------- CONTROL CENTRE (memecoins, paper only) ----------------
const CC = { busy: false, d: null };
const ccSol = x => x == null ? "–" : (x >= 0 ? "+" : "") + Number(x).toFixed(3);
const ccAgo = ts => { const s = Math.max(0, Date.now() / 1000 - ts); return s < 60 ? `${s | 0}s` : s < 3600 ? `${(s / 60) | 0}m` : `${(s / 3600).toFixed(1)}h`; };
function ccSpark(vals, w = 300, h = 80, pad = 4) {
  if (!vals.length) return "";
  const lo = Math.min(...vals), hi = Math.max(...vals), r = hi - lo || 1;
  const pts = vals.map((v, i) => [pad + i * (w - 2 * pad) / Math.max(1, vals.length - 1), h - pad - (v - lo) * (h - 2 * pad) / r]);
  const line = pts.map((p, i) => (i ? "L" : "M") + p[0].toFixed(1) + " " + p[1].toFixed(1)).join(" ");
  return `<defs><linearGradient id="ccg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#39e6ff" stop-opacity=".35"/><stop offset="1" stop-color="#39e6ff" stop-opacity="0"/></linearGradient></defs>
    <path d="${line} L${pts.at(-1)[0]} ${h} L${pts[0][0]} ${h} Z" fill="url(#ccg)"/><path d="${line}" fill="none" stroke="#39e6ff" stroke-width="1.8" class="cc-glow"/>
    <circle cx="${pts.at(-1)[0]}" cy="${pts.at(-1)[1]}" r="3" fill="#fff" class="cc-dot"/>`;
}
function ccConfirm(title, text) {
  return new Promise(res => {
    $("#cc-modal-t").textContent = title; $("#cc-modal-p").textContent = text; $("#cc-modal").hidden = false;
    const done = v => { $("#cc-modal").hidden = true; $("#cc-yes").onclick = $("#cc-no").onclick = null; res(v); };
    $("#cc-yes").onclick = () => done(true); $("#cc-no").onclick = () => done(false);
  });
}
async function ccPost(url, body) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.status);
  return j;
}
async function ccAction(action, target, title, text) {
  if (CC.busy || !(await ccConfirm(title, text))) return;
  CC.busy = true;
  try {
    const r = await ccPost("/api/control/action", { action, target, confirm: true });
    cueToast(action === "retrain_model" ? "model" : "buy", action === "retrain_model" && r.model
      ? `Model v${r.model.version} ${r.model.promoted ? "promoted" : "kept on the shelf"}` : `${title}: done`);
  } catch (e) { cueToast("crash", `${title}: ${e.message}`); }
  CC.busy = false; loadControl().catch(() => {});
}
async function ccGrad(kind, id) {
  const drop = kind === "drop";
  if (CC.busy || !(await ccConfirm(drop ? `Drop strategy #${id} for good?` : `Promote strategy #${id}?`,
      drop ? "It is blacklisted and research will never bring it back." : "It moves to Promising Candidates and keeps its own ongoing paper desk."))) return;
  CC.busy = true;
  try { await ccPost(`/api/grad/${kind}`, drop ? { id, confirm: true } : { id }); cueToast("graduated", `#${id} ${drop ? "dropped" : "promoted"}`); }
  catch (e) { cueToast("crash", e.message); }
  CC.busy = false; loadControl().catch(() => {});
}
async function loadControl() {
  if (isCrypto() || CC.busy || !$("#cc-modal").hidden) return;
  const d = CC.d = await api("/api/control");
  HON = await api("/api/honest").catch(() => HON);
  const up = d.workers.filter(w => w.up).length, mem = d.memory.free_pct;
  const nextIn = Math.max(0, d.research.next - Date.now() / 1000);
  const eet = new Date(Date.now() + 2 * 3600e3).toISOString().slice(11, 19), utc = new Date().toISOString().slice(11, 19);
  $("#cc-strip").innerHTML = [
    [`<span class="cc-badge">PAPER ONLY</span>`, "no real orders"],
    d.risk_per_trade ? [`<b>${(100 * d.risk_per_trade).toFixed(1).replace(/\.0$/, "")}%</b>`, "risk per trade"]
      : [`<b>${d.stake_sol ? d.stake_sol + " SOL" : "weighted"}</b>`, "max stake per trade"],
    [`<b class="${up === d.workers.length ? "pos" : "neg"}">${up}/${d.workers.length}</b>`, "workers up"],
    [`<b class="${mem == null ? "" : mem < 20 ? "neg" : mem < 35 ? "warn" : "pos"}">${mem ?? "–"}%</b>`, `memory free${d.memory.swap_used_mb ? ` · swap ${(d.memory.swap_used_mb / 1024).toFixed(1)} GB` : ""}`],
    [`<b id="cc-next">${Math.floor(nextIn / 60)}:${String(Math.floor(nextIn % 60)).padStart(2, "0")}</b>`, "next research run"],
    [`<b>${d.learning.version ? "v" + d.learning.version : "–"}</b>`, `rug model · AUC ${d.learning.auc != null ? d.learning.auc.toFixed(2) : "–"}`],
    [`<b class="${d.rug_peak ? "neg" : "pos"}">${d.rug_peak ? "RUG PEAK" : "CALM"}</b>`, d.rug_peak ? "19–22 EET: riskiest hours" : "outside 19–22 EET"],
    [`<b class="cc-clock" id="cc-clock">${eet}</b>`, `EET · <span id="cc-utc">${utc}</span> UTC`],
  ].map(([v, l]) => `<div class="cc-s">${v}<span>${l}</span></div>`).join("");
  // equity
  const e = d.equity, pnl = e.total - e.start;
  $("#cc-eq").textContent = `${e.total.toFixed(2)} SOL`;
  $("#cc-pnl").innerHTML = `<span class="${pnl >= 0 ? "pos" : "neg"}">${ccSol(pnl)} SOL</span> <span class="muted">(${(100 * pnl / e.start).toFixed(2)}%) all-time</span>`;
  if (HON) $("#cc-pnl").innerHTML += `<div class="cc-honest" title="Closed trades minus the real-fill cost measured on dryrun quotes (${(100 * HON.cost.rate).toFixed(2)}% a trade). Raw records are unchanged.">
    closed trades: raw <b class="${cls(HON.total_raw)}">${ccSol(HON.total_raw)}</b> · honest <b class="${cls(HON.total_honest)}">${ccSol(HON.total_honest)}</b> SOL</div>`;
  const d24 = e.curve.at(-1) - e.curve[0];
  $("#cc-eq-sub").innerHTML = `24 h <span class="${d24 >= 0 ? "pos" : "neg"}">${ccSol(d24)}</span>`;
  $("#cc-curve").innerHTML = ccSpark(e.curve);
  // funnel
  const f = d.funnel, steps = [["ideas tested", f.tested], ["got the 9 checks", f.checked], ["near misses (≤2 fails)", f.near], ["newbies", f.newbies], ["candidates", f.candidates]];
  const mx = Math.max(1, ...steps.map(s => s[1]));
  $("#cc-funnel").innerHTML = steps.map(([l, v], i) => `<div class="cc-fs"><span class="cc-fl">${l}</span><span class="cc-fb"><span style="width:${Math.max(2, 100 * Math.log1p(v) / Math.log1p(mx))}%"></span></span><b>${v}</b></div>`).join("");
  $("#cc-await").innerHTML = d.awaiting.length ? `<div class="cc-alert">⚑ ${d.awaiting.length} newbie${d.awaiting.length > 1 ? "s" : ""} waiting for your decision</div>` + d.awaiting.map(n =>
    `<div class="cc-aw"><span>#${n.id} ${esc(n.summary || "")}</span><span><button class="cc-mini cc-go" data-gr="promote" data-id="${n.id}">Promote</button><button class="cc-mini cc-danger" data-gr="drop" data-id="${n.id}">Drop</button></span></div>`).join("")
    : `<p class="muted cc-none">No newbie waiting for a decision. ${f.near} ideas came within two checks of graduating in the last 24 h.</p>`;
  // controls
  const c = d.control;
  $("#cc-ctrl").innerHTML = `
    <div class="cc-row"><span><b>All paper trading</b><br><span class="muted">${c.pause_all ? "new entries paused · open positions still exit" : "running"}</span></span>
      <button class="cc-big-btn ${c.pause_all ? "cc-go" : "cc-danger"}" data-act="${c.pause_all ? "resume_all" : "pause_all"}">${c.pause_all ? "▶ Resume all" : "❚❚ Pause all"}</button></div>
    <div class="cc-row"><span><b>Research</b><br><span class="muted">${esc(d.research.status || "")}</span></span><button class="cc-big-btn" data-act="research_now">⟳ Run now</button></div>
    <div class="cc-row"><span><b>Rug model</b><br><span class="muted">retrains every 45 min, only replaces the active one if it's better</span></span><button class="cc-big-btn" data-act="retrain_model">∿ Retrain now</button></div>
    <div class="cc-row"><span><b>Paused desks</b><br><span class="muted">${c.paused_desks.length ? c.paused_desks.map(esc).join(", ") : "none"}</span></span>
      <span class="cc-sel"><select id="cc-desk-sel">${d.desks.map(x => `<option>${esc(x.desk)}</option>`).join("")}</select><button class="cc-mini" id="cc-desk-go">pause / resume</button></span></div>
    <div class="cc-row"><span><b>Sounds</b><br><span class="muted">alerts and trade cues</span></span><span class="cc-sel">
      <label><input type="checkbox" id="cc-snd-a" ${SND.get("alerts", "1") === "1" ? "checked" : ""}> alerts</label>
      <label><input type="checkbox" id="cc-snd-t" ${SND.get("trades", "1") === "1" ? "checked" : ""}> trades</label></span></div>`;
  // learning
  const L = d.learning, tr = L.trend.map(m => m.auc || 0);
  $("#cc-learn-sub").textContent = L.version ? `model v${L.version}` : "no model yet";
  const gens = Object.entries(L.allocation.gen || {}).sort((a, b) => b[1] - a[1]);
  $("#cc-learn").innerHTML = `<div class="cc-l2"><div><div class="cc-k">AUC trend</div>${tr.length > 1 ? `<svg viewBox="0 0 160 40" preserveAspectRatio="none" class="cc-mini-chart">${ccSpark(tr, 160, 40)}</svg>` : `<p class="muted">shows from the 2nd model version</p>`}
      <div class="cc-k">rug risk drivers</div>${L.top.map(t => `<div class="cc-kv"><span>${esc(t.feature)}</span><b class="${t.weight > 0 ? "neg" : "pos"}">${t.weight > 0 ? "▲" : "▼"} ${Math.abs(t.weight).toFixed(2)}</b></div>`).join("")}</div>
    <div><div class="cc-k">research budget</div>${gens.map(([k, v]) => `<div class="cc-bar"><span>${esc(k)}</span><i><u style="width:${100 * v}%"></u></i><b>${Math.round(100 * v)}%</b></div>`).join("")}</div></div>`;
  // market
  const M = d.market, pm = Math.max(1, ...M.pulse);
  $("#cc-market").innerHTML = `<div class="cc-pulse">${M.pulse.map(v => `<i style="height:${Math.max(4, 100 * v / pm)}%" title="${v}"></i>`).join("")}</div>
    <div class="cc-mk"><div><b>${M.new_tokens_h}</b><span>new tokens / h</span></div><div><b class="neg">${M.rugs_h}</b><span>rugs seen / h</span></div>
    <div><b class="pos">${M.mooned_h}</b><span>mooned / h</span></div><div><b>${M.snaps_5m}</b><span>price ticks / 5 min</span></div></div>`;
  // systems
  $("#cc-sys-sub").textContent = `${up}/${d.workers.length} up · ${d.workers.reduce((a, w) => a + (w.rss_mb || 0), 0)} MB`;
  $("#cc-sys").innerHTML = d.workers.map(w => `<div class="cc-w ${w.up ? "up" : "down"}" title="${esc(w.detail || "")}">
    <span class="cc-wd"></span><b>${esc(w.name)}</b><span class="muted">${w.up ? `${w.rss_mb} MB · ${w.uptime}` : "DOWN"}${w.last_restart ? ` · restarted ${w.last_restart.slice(11, 16)}` : ""}</span>
    ${w.restartable ? `<button class="cc-mini" data-restart="${esc(w.name)}">${w.up ? "restart" : "start"}</button>` : ""}</div>`).join("");
}
document.addEventListener("click", e => {
  const t = e.target.closest("button, [data-go]");
  if (!t || !t.closest("#tab-control")) return;
  if (t.dataset.act) {
    const T = { pause_all: ["Pause all paper trading?", "No new paper entries on any desk. Open paper positions still close on their exits."],
      resume_all: ["Resume all paper trading?", "Desks take new paper entries again."], research_now: ["Run research now?", "The research worker starts a run within ~10 s (it takes 3-4 min)."],
      retrain_model: ["Retrain the rug model now?", "Trains on every closed trade (~5 s). The new model only goes live if it beats the current one."] }[t.dataset.act];
    return ccAction(t.dataset.act, null, ...T);
  }
  if (t.dataset.desk || t.id === "cc-desk-go") {
    const desk = t.dataset.desk || $("#cc-desk-sel").value, paused = CC.d.control.paused_desks.includes(desk) || (t.dataset.p === "1");
    return ccAction(paused ? "resume_desk" : "pause_desk", desk, `${paused ? "Resume" : "Pause"} desk ${desk}?`,
      paused ? "It takes new paper entries again." : "No new paper entries for this desk (blocked buys are still followed as shadow trades). Open positions still exit.");
  }
  if (t.dataset.restart) return ccAction("restart_worker", t.dataset.restart, `Restart ${t.dataset.restart}?`, "It stops now and the keeper starts it again within about a minute.");
  if (t.dataset.gr) return ccGrad(t.dataset.gr, +t.dataset.id);
  if (t.dataset.go && !e.target.closest("button, select, input")) document.querySelector(`nav button[data-tab="${t.dataset.go}"]`)?.click();
});
document.addEventListener("change", e => {
  if (e.target.id === "cc-snd-a") SND.set("alerts", e.target.checked ? "1" : "0");
  if (e.target.id === "cc-snd-t") SND.set("trades", e.target.checked ? "1" : "0");
  if ($("#snd-alerts")) { $("#snd-alerts").checked = SND.get("alerts", "1") === "1"; $("#snd-trades").checked = SND.get("trades", "1") === "1"; }
});
setInterval(() => { if (activeTab === "control" && !document.hidden) loadControl().catch(() => {}); }, 5000);
setInterval(() => { if (activeTab === "control" && CC.d) { const n = Math.max(0, CC.d.research.next - Date.now() / 1000);
  const nx = $("#cc-next"), ck = $("#cc-clock"), ut = $("#cc-utc");
  if (nx) nx.textContent = `${Math.floor(n / 60)}:${String(Math.floor(n % 60)).padStart(2, "0")}`;
  if (ck) ck.textContent = new Date(Date.now() + 2 * 3600e3).toISOString().slice(11, 19);
  if (ut) ut.textContent = new Date().toISOString().slice(11, 19); } }, 1000);
document.querySelector('nav button[data-tab="control"]')?.addEventListener("click", () => loadControl().catch(() => {}));


// ---------------- merged home (memecoins): Overview inside the Control Centre ----------------
const CC_HOME = () => !isCrypto() && !!document.querySelector("#tab-control #floor-sec");
function ccPauseCell(desk) {
  if (!CC_HOME()) return "";
  const paused = !!CC.d && (CC.d.control.pause_all || CC.d.control.paused_desks.includes(desk));
  return `<td class="fb-ctl"><button class="cc-mini ${paused ? "cc-go" : ""}" data-desk="${esc(desk)}" data-p="${paused ? 1 : 0}">${paused ? "resume" : "pause"}</button></td>`;
}
function mergeHome() {
  const tab = $("#tab-control"), ov = $("#tab-overview");
  if (!tab || !ov || tab.dataset.merged) return;
  tab.dataset.merged = "1";
  const slot = (id, node) => { const el = $("#" + id); if (el && node) el.replaceWith(node); };
  const floorCard = document.createElement("div");
  floorCard.className = "card cc-floor";
  floorCard.appendChild($("#floor-sec"));
  slot("cc-floor-slot", floorCard);
  const eq = ov.querySelector(".eq-card"); eq.classList.add("pnl-card"); $("#tab-pnl").appendChild(eq);  // its own tab
  const feed = ov.querySelector(".feed-card"); feed.classList.add("cc-feedcard"); slot("cc-feed-slot", feed);
  const ops = ov.querySelector(".ops-card"); ops.classList.add("cc-ops"); slot("cc-ops-slot", ops);
  const guard = $("#guard"); if (guard) tab.insertBefore(guard, tab.querySelector(".cc-grid"));
  // the KPI row duplicates the status strip + equity panel: it stays (hidden) in the old section for loadOverview
  ov.classList.add("merged-away");
}


// ---------------- honest P/L + go/no-go (GO_NO_GO.md) ----------------
var HON = null;
function gngCell(h) {
  if (!h) return `<td class="muted">–</td>`;
  const tip = h.checks.map(c => `${c.ok ? "✓" : "✗"} ${c.text}`).join("\n");
  return `<td><span class="gng ${h.go ? "gng-go" : ""}" title="${esc(tip)}">${h.go ? "GO" : `${h.passed}/${h.total}`}</span></td>`;
}
function pnlHonestBar() {
  const card = $("#tab-pnl .pnl-card");
  if (!card || !HON) return;
  let bar = $("#pnl-honest");
  if (!bar) { bar = document.createElement("div"); bar.id = "pnl-honest"; bar.className = "pnl-honest"; card.querySelector(".card-h").after(bar); }
  const c = HON.cost, all = Object.entries(HON.desks).sort((a, b) => b[1].honest - a[1].honest).filter(([, d]) => d.trades >= 5);
  const big = all.filter(([, d]) => d.go || Math.abs(d.pnl) >= 0.1), rest = all.filter(x => !big.includes(x));
  const chip = ([k, d]) => `<span title="${esc(d.checks.map(x => (x.ok ? "✓ " : "✗ ") + x.text).join("\n"))}"><i style="background:${colorFor(k)}"></i>${esc(k)}
      <b class="${cls(d.pnl)}">${money(d.pnl)}</b> → <b class="${cls(d.honest)}">${money(d.honest)}</b> <span class="gng ${d.go ? "gng-go" : ""}">${d.go ? "GO" : d.passed + "/" + d.total}</span></span>`;
  const ds = big;
  bar.innerHTML = `<div class="ph-top"><span>Closed trades, all time: raw <b class="${cls(HON.total_raw)}">${money(HON.total_raw)}</b>
      → honest <b class="${cls(HON.total_honest)}">${money(HON.total_honest)}</b> ${MU()}</span>
    <span class="muted">honest = raw minus the real-fill cost measured on ${c.n_buy + c.n_sell} dryrun quotes: ${(100 * c.rate).toFixed(2)}% a trade
      (typical trade ${c.typical_rate != null ? (100 * c.typical_rate).toFixed(2) + "%" : "–"}; rare stuck sells drive the average). Raw records are unchanged.</span></div>
    <div class="ph-desks">${ds.map(chip).join("")}</div>
    ${rest.length ? `<details class="ph-more"><summary>${rest.length} smaller desks (under ±0.10 ${MU()})</summary><div class="ph-desks">${rest.map(chip).join("")}</div></details>` : ""}`;
}


// ---------------- open positions (memecoins): every desk's open positions, with a manual Sell ----------------
const OP = { d: null, kind: localStorage.getItem("op.kind") || "all", busy: false };
const OP_KINDS = [["all", "All"], ["main", "Main desks"], ["lab", "Lab"], ["newbie", "Newbies nb-"], ["candidate", "Candidates pc-"], ["copy", "Copy"]];
const opKind = d => d.startsWith("nb-") ? "newbie" : d.startsWith("pc-") ? "candidate" : d.startsWith("lab") ? "lab" : d === "copy" ? "copy" : "main";
const pxFmt = p => p == null ? "–" : p >= 1 ? p.toFixed(4) : p.toPrecision(4);
// ---------------- Strategies: one ladder ----------------
const LD = { stage: "all", d: null, confirm: null, err: "" };
const LD_STAGES = [["newbie", "Newbie", "12 h paper desk"], ["awaiting", "Your call", "Promote or Drop"], ["candidate", "Candidate", "paper desk, earning a lab slot"],
  ["lab", "Lab", "main trader, dryrun quotes"], ["core", "Core", "built-in desks"]];
async function loadLadder() {
  if (isCrypto()) return;
  const d = LD.d = await api("/api/grad/ladder");
  const by = {}; d.strategies.forEach(x => by[x.stage] = (by[x.stage] || 0) + 1);
  $("#ld-steps").innerHTML = LD_STAGES.map(([k, l, sub], i) =>
    `${i ? '<span class="ld-arrow">→</span>' : ""}<div class="ld-step ${LD.stage === k ? "on" : ""}" data-lds="${k}"><b>${by[k] || 0}</b><span>${l}</span><small>${k === "lab" ? `${d.lab_live}/${d.lab_slots} slots · ` : ""}${sub}</small></div>`).join("")
    + `<span class="ld-arrow">→</span><div class="ld-step live" data-ldgo="migrate"><b>⇢</b><span>Live</span><small>your choice, on Migrating</small></div>`;
  $("#ld-filter").innerHTML = `<span class="muted">to reach lab, a candidate needs ${d.bar.trades}+ trades, a real-price-adjusted average above ${signed(100 * d.bar.adj, 1)}% and rugs ≤ ${Math.round(100 * d.bar.rugs)}% · it keeps its number all the way up</span>`
    + (LD.stage !== "all" ? ` <button class="cc-mini" data-lds="all">show all stages</button>` : "");
  const rows = d.strategies.filter(x => LD.stage === "all" || x.stage === LD.stage);
  const name = x => x.id ? `<b>Strategy #${x.id}</b>` : `<b>${esc(x.name)}</b>`;
  const act = x => {
    if (x.stage !== "candidate") return "";
    if (LD.confirm === x.id) return `<div class="gr-confirm"><span>Move #${x.id} into a lab slot now${x.detail.startsWith("ready") ? "" : ", before it meets the bar"}? Its candidate desk stops and it trades in the main trader (paper).</span><span><button class="mg-btn go" data-ldmove="${x.id}">Yes, move it</button><button class="mg-btn" data-ldcancel="1">Cancel</button></span></div>`;
    return ` <button class="cc-mini" data-ldask="${x.id}">move to lab</button>`;
  };
  $("#ld-table tbody").innerHTML = rows.map(x => `<tr>
      <td>${name(x)}${x.summary ? `<div class="muted ld-sum" title="${esc(x.summary)}">${esc(x.summary)}</div>` : ""}</td>
      <td><span class="pill ld-${x.stage}">${esc((LD_STAGES.find(s => s[0] === x.stage) || [0, x.stage])[1])}</span>${x.mode === "live" ? ' <span class="pill st-live">LIVE</span>' : x.mode === "dryrun" ? ' <span class="pill">dryrun</span>' : ""}</td>
      <td class="muted">${x.desk === x.name ? "" : esc(x.desk)}</td>
      <td>${x.trades}${x.open ? ` <span class="muted">+${x.open} open</span>` : ""}</td>
      <td>${x.trades ? Math.round(100 * x.wins / x.trades) + "%" : "–"}</td>
      <td class="${cls(x.pnl)}">${money(x.pnl)}</td>
      <td class="${cls(x.honest)}">${money(x.honest)}</td>
      <td class="muted">${esc(x.detail || "")}${act(x)}${LD.err && LD.confirm === x.id ? `<div class="neg">${esc(LD.err)}</div>` : ""}</td></tr>`).join("")
    || `<tr><td colspan="8" class="muted">nothing on this step right now</td></tr>`;
}
document.addEventListener("click", async e => {
  const t = e.target.closest("[data-lds],[data-ldgo],[data-ldask],[data-ldcancel],[data-ldmove]");
  if (!t) return;
  if (t.dataset.lds) { LD.stage = LD.stage === t.dataset.lds ? "all" : t.dataset.lds; return loadLadder(); }
  if (t.dataset.ldgo) return document.querySelector(`nav button[data-tab=${t.dataset.ldgo}]`).click();
  if (t.dataset.ldask) { LD.confirm = +t.dataset.ldask; LD.err = ""; return loadLadder(); }
  if (t.dataset.ldcancel) { LD.confirm = null; return loadLadder(); }
  if (t.dataset.ldmove) {
    const r = await fetch("/api/grad/tolab", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ id: +t.dataset.ldmove, confirm: true }) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) LD.err = j.error || `refused (${r.status})`; else { LD.confirm = null; LD.err = ""; }
    return loadLadder();
  }
});

async function loadPositions() {
  if (isCrypto()) return;
  const d = OP.d = await api("/api/positions");
  const nav = $("#nav-op"); if (nav) nav.textContent = d.n ? d.n : "";
  const by = {}; d.positions.forEach(p => by[p.kind] = (by[p.kind] || 0) + 1);
  $("#op-filter").innerHTML = OP_KINDS.filter(([k]) => k === "all" || by[k]).map(([k, l]) =>
    `<button class="cc-mini ${OP.kind === k ? "on" : ""}" data-opk="${k}">${l} <b>${k === "all" ? d.n : by[k]}</b></button>`).join("");
  const rows = d.positions.filter(p => OP.kind === "all" || p.kind === OP.kind);
  const desks = new Set(d.positions.map(p => p.desk)).size;
  $("#op-sum").innerHTML = `<span><b>${d.n}</b> open on <b>${desks}</b> desk${desks === 1 ? "" : "s"}</span>
    <span>staked <b>${fmt(mv(d.exposure_sol), MDP())}</b> ${MU()}</span>
    <span>unrealized <b class="${cls(d.upnl_sol)}">${money(d.upnl_sol)}</b> ${MU()} <span class="muted">(at the last price, before exit fees and slippage)</span></span>
    <span title="unrealized minus the measured real-fill cost per trade">honest <b class="${cls(d.honest_upnl_sol)}">${money(d.honest_upnl_sol)}</b> ${MU()}</span>`;
  $("#op-empty").hidden = rows.length > 0;
  const R = d.realized;
  if (R) {
    const blk = (x, l) => `<span class="op-rb">${l} <b class="${cls(x.pnl)}">${money(x.pnl)}</b> ${MU()}
      ${x.pct != null ? `<span class="${cls(x.pct)}">(${signed(100 * x.pct, 1)}%)</span>` : ""}
      ${x.honest != null ? `· honest <b class="${cls(x.honest)}">${money(x.honest)}</b>` : ""}${x.honest_pct != null ? ` <span class="${cls(x.honest_pct)}">(${signed(100 * x.honest_pct, 1)}%)</span>` : ""}${x.n != null ? ` <span class="muted">(${x.n} trades, ${x.wins} won)</span>` : ""}${x.staked ? ` <span class="muted">on ${x.staked.toFixed(1)} ${MU()} staked over ${x.n_all} trades</span>` : ""}</span>`;
    const C = R.cost;
    $("#op-real").innerHTML = blk(R.today, "today") + blk(R.h24, "last 24 h") + blk(R.manual_today, "your manual sells today") + blk(R.all, "all time")
      + `<div class="muted op-hnote">honest = realized minus the real-fill cost measured on ${C.quotes} dryrun quotes: ${(100 * C.rate).toFixed(2)}% of the stake per trade${C.typical_rate != null ? ` (typical trade ${(100 * C.typical_rate).toFixed(2)}%; rare rugged sells drive the average)` : ""}. It moves as new dryrun quotes come in.</div>`;
    $("#op-closed").innerHTML = (d.recent || []).filter(r => OP.kind === "all" || opKind(r.desk) === OP.kind).map(r =>
      `<tr><td>${t(r.exit_ts)}</td><td><i class="op-dot" style="background:${colorFor(r.desk)}"></i>${esc(r.desk)}</td>
       <td title="${esc(r.mint)}"><b>${esc(r.symbol || r.mint.slice(0, 6))}</b></td><td class="muted">${esc(r.exit_reason || "")}</td>
       <td>${Math.round((r.exit_ts - r.entry_ts) / 60)} min</td><td class="num">${fmt(mv(r.size_sol), MDP())}</td>
       <td class="num ${cls(r.pnl_sol)}">${r.ret == null ? "–" : signed(100 * r.ret, 1) + "% · "}${money(r.pnl_sol)}</td>
       <td class="num ${cls(r.honest_sol)}">${money(r.honest_sol)}</td></tr>`).join("");
  }
  $("#op-rows").innerHTML = rows.map(p => {
    const hold = p.max_hold_min ? `${Math.floor(p.held_min)} / ${p.max_hold_min} min` : `${Math.floor(p.held_min)} min`;
    const tgt = p.take_profit != null ? `+${(100 * p.take_profit).toFixed(0)}% / −${(100 * (p.stop_loss || 0)).toFixed(0)}%` : "–";
    const w = p.limit_wait;
    const btn = !p.sellable ? `<span class="muted" title="live desk: sell real coins from the executor">live</span>`
      : w ? `<span class="op-pend" title="${esc(w.reason)}: best fill ${pxFmt(w.fill)} is under the limit ${pxFmt(w.limit)}">limit ${pxFmt(w.limit)} · waiting ${Math.round(Date.now() / 1000 - w.since)}s</span>`
      : p.sell_pending ? `<span class="op-pend">${p.sell_limit ? `limit ${pxFmt(p.sell_limit)}…` : "selling…"}</span>`
      : `<button class="cc-mini cc-danger" data-sell="${p.table}:${p.id}">Sell</button>`;
    return `<tr><td><i class="op-dot" style="background:${colorFor(p.desk)}"></i>${esc(p.desk)} <span class="op-k">${p.kind}</span></td>
      <td title="${esc(p.mint)}"><b>${esc(p.symbol || p.mint.slice(0, 6))}</b>${p.side === "short" ? ' <span class="op-k">short</span>' : ""}</td>
      <td><span class="op-mode op-${p.mode}">${p.mode}</span></td><td>${t(p.entry_ts)}</td><td>${hold}</td>
      <td class="num">${fmt(mv(p.size_sol), MDP())}</td><td class="num">${pxFmt(p.entry_price)}</td><td class="num">${pxFmt(p.last_price)}</td>
      <td class="num ${cls(p.ret)}">${p.ret == null ? "–" : `${signed(100 * p.ret, 1)}% · ${money(p.upnl_sol)}`}</td>
      <td class="num ${cls(p.honest_upnl_sol)}">${money(p.honest_upnl_sol)}</td>
      <td class="num muted">${tgt}</td><td class="op-act">${btn}</td></tr>`;
  }).join("");
}
function opConfirm(title, text, limit) {
  return new Promise(res => {
    $("#op-modal-t").textContent = title; $("#op-modal-p").textContent = text; $("#op-modal").hidden = false;
    $("#op-limit-row").hidden = limit == null; if (limit != null) $("#op-limit").value = limit;
    const done = v => { $("#op-modal").hidden = true; $("#op-yes").onclick = $("#op-no").onclick = null;
      res(v && limit != null ? { limit: parseFloat($("#op-limit").value) } : v); };
    $("#op-yes").onclick = () => done(true); $("#op-no").onclick = () => done(false);
  });
}
document.addEventListener("click", async e => {
  const b = e.target.closest("#tab-positions button");
  if (!b) return;
  if (b.dataset.opk) { OP.kind = b.dataset.opk; localStorage.setItem("op.kind", OP.kind); return loadPositions().catch(() => {}); }
  if (!b.dataset.sell || OP.busy) return;
  const [table, id] = b.dataset.sell.split(":");
  const p = (OP.d?.positions || []).find(x => x.table === table && String(x.id) === id);
  if (!p) return;
  const how = p.mode === "dryrun" ? "The paper trade closes on its normal exit path, and the executor then asks Jupiter for a real sell quote (dryrun: nothing is signed or sent)."
    : "The paper trade closes on its normal exit path at the current price (a Jupiter quote when one is available). Paper only: no real coins move.";
  const now = p.ret == null ? "" : ` It is ${signed(100 * p.ret, 1)}% (${money(p.upnl_sol)} ${MU()}) at the last price.`;
  const L = { on: false };  // manual sells are market sells (automatic exits keep their limits)
  const ans = await opConfirm(`Sell ${p.symbol || p.mint.slice(0, 6)} on ${p.desk}?`, how + now + (L.on
    ? " Limit sell: it only fills at your limit price or better, and waits (up to 1 h) until it can."
    : " The desk's own worker sells it within a few seconds."), L.on ? +pxFmt(p.last_price) : null);
  if (!ans) return;
  if (L.on && !(ans.limit > 0)) return cueToast("crash", "Enter a limit price above 0");
  OP.busy = true;
  try {
    const r = await ccPost("/api/positions/sell", { table, id: +id, confirm: true, ...(L.on ? { limit: ans.limit } : {}) });
    cueToast("buy", `Sell sent: ${r.symbol || ""} on ${r.desk} (the ${r.worker} closes it)`);
  } catch (err) { cueToast("crash", `Sell refused: ${err.message}`); }
  OP.busy = false; loadPositions().catch(() => {});
});
setInterval(() => { if (!isCrypto() && activeTab !== "positions" && !document.hidden)
  api("/api/positions").then(d => { const n = $("#nav-op"); if (n) n.textContent = d.n ? d.n : ""; }).catch(() => {}); }, 30000);
// live: the Open positions tab polls every second while it is visible (one request in flight at a time)
setInterval(() => { if (activeTab !== "positions" || isCrypto() || document.hidden || OP.busy || OP.loading || !$("#op-modal").hidden) return;
  OP.loading = true; loadPositions().catch(() => {}).finally(() => { OP.loading = false; }); }, 1000);
