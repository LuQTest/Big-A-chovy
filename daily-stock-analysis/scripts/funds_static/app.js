"use strict";

const WINDOWS = [30, 60, 180, 300];
const stocks = [
  { code: "600101", name: "示例电子", sector: "半导体", price: 24.18, vwap: 24.16, status: "近均价，待确认", tone: "watch", focus: true, pattern: "retest", recent: [40, 112, 240, 166, 355, 268, 393, 224, 540, 396] },
  { code: "300102", name: "示例材料", sector: "电池材料", price: 38.65, vwap: 38.57, status: "资金连续流入", tone: "", focus: true, pattern: "early", recent: [62, 47, 85, 103, 177, 205, 243, 385, 222, 284] },
  { code: "002103", name: "示例智造", sector: "工业设备", price: 16.52, vwap: 16.10, status: "价格已离均价", tone: "watch", focus: true, pattern: "rise", recent: [170, 220, 188, 215, 121, 148, 268, 138, 145, 82] },
  { code: "688104", name: "示例光电", sector: "光学光电", price: 48.07, vwap: 47.98, status: "资金刚转正", tone: "", focus: true, pattern: "early", recent: [-72, -48, -14, 44, 80, 114, 162, 186, 190, 268] },
  { code: "000105", name: "示例电网", sector: "电网设备", price: 9.47, vwap: 9.48, status: "观察中", tone: "", focus: false, pattern: "early", recent: [23, 14, 45, 67, 78, 66, 89, 98, 72, 116] },
  { code: "600106", name: "示例资源", sector: "有色金属", price: 12.76, vwap: 12.75, status: "回踩中，资金回吐", tone: "fade", focus: true, pattern: "retest", recent: [220, 340, 295, 225, 169, 75, -65, -189, -318, -262] },
  { code: "300107", name: "示例软件", sector: "计算机应用", price: 32.64, vwap: 32.43, status: "观察中", tone: "", focus: false, pattern: "early", recent: [29, 44, 61, 72, 88, 95, 67, 69, 40, 52] },
  { code: "002108", name: "示例化学", sector: "化学制品", price: 13.25, vwap: 13.28, status: "短窗待采集", tone: "watch", focus: true, pattern: "early", recent: [-21, 11, 58, 44, 86, 36, 20, 45, 28, 61], shortMissing: true },
];

const patterns = {
  retest: [-.19, -.20, -.14, -.18, -.08, -.11, -.02, .18, .37, .78, 1.06, .94, .82, .56, .44, .31, .25, .14, -.03, -.05, 0],
  early: [-.46, -.47, -.38, -.32, -.43, -.38, -.31, -.25, -.16, -.25, -.21, -.14, -.22, -.13, -.19, -.09, -.04, -.01, .03, -.02, 0],
  rise: [-1.7, -1.75, -1.59, -1.43, -1.49, -1.22, -1.24, -1.05, -.88, -.78, -.57, -.62, -.52, -.38, -.4, -.26, -.12, -.18, -.06, -.08, 0],
};

// Fixed demonstration series. Live windows will arrive from the Python calculation module.
function buildHistory(stock, offset) {
  const prefix = [-91, 23, -51, 41, 10, 46, -7, 61, 97, 34].map(n => Math.round(n * (1 - offset * .07)));
  let cumulative = 210 + offset * 40;
  return [0, ...prefix, ...stock.recent].map((net, i) => ({
    time: `10:${String(8 + Math.floor(i / 2)).padStart(2, "0")}:${i % 2 ? "30" : "00"}`,
    net: i === 0 ? null : net,
    at: (2 * 60 + 8) * 60 + i * 30,
    span: i ? 30 : null,
    cumulative: cumulative += net,
    price: stock.price * (1 + patterns[stock.pattern][i] / 100),
    vwap: stock.vwap * (1 - (20 - i) * .000092),
  }));
}
stocks.forEach((stock, i) => { stock.history = buildHistory(stock, i); });

let scope = "market";
let sortWindow = 180;
let scenario = "normal";
let selected = stocks[0].code;
let replay = null;
let displayedRows = [];
let segmentsOpen = true;
let detailChart = null;
let priceRange = [0, 100];
let stockSearch = "";
const liveAvailable = location.protocol === "http:";
const focusAvailable = liveAvailable && location.pathname.startsWith("/funds/");
const following = liveAvailable;
let liveRevision = null;
let liveError = false;
let liveRequest = false;
let focusInterval = 12;
let watchlistLimit = null;
let focusCodes = null;
let requestedCodes = new Set();
let preferShortSort = false;
let watchlistCodes = new Set();
let watchlistBusy = false;
const waiting = {sample: false, frames: [{receivedAt: null, state: "waiting", data: null}]};
if (following) replay = waiting;

const byId = (id) => document.getElementById(id);
const palette = byId("palette");
const paletteKey = "funds.palette.v2";
const legacyPaletteKey = "funds.palette.v1";
const defaults = {accent:"#315fa7", in:"#a72c46", out:"#176c50"};
const colors = {...defaults};
function applyColors(values) {
  for (const name of Object.keys(defaults)) {
    const color = /^#[0-9a-f]{6}$/i.test(values?.[name]) ? values[name] : defaults[name];
    colors[name] = color;
    palette.querySelector('[name="'+name+'"]').value = color;
    document.documentElement.style.setProperty("--"+name, color);
  }
}
try {
  const current = localStorage.getItem(paletteKey);
  const saved = JSON.parse(current ?? localStorage.getItem(legacyPaletteKey));
  if (current === null && saved && typeof saved.accent === "string" && saved.accent.toLowerCase() === "#146448") {
    saved.accent = defaults.accent;
  }
  if (current === null && saved) {
    try { localStorage.setItem(paletteKey, JSON.stringify(saved)); } catch {}
  }
  applyColors(saved);
} catch { applyColors(defaults); }
function saveColors(values) {
  applyColors(values);
  try { localStorage.setItem(paletteKey, JSON.stringify(colors)); }
  catch { palette.querySelector("p").textContent = "浏览器未允许保存，配色仅本次有效。"; }
  render();
}
byId("palette-open").onclick = () => palette.showModal();
palette.onchange = event => saveColors({...colors, [event.target.name]:event.target.value});
byId("palette-reset").onclick = () => saveColors(defaults);

const focusHelp = byId("focus-help");
function positionFocusHelp() {
  const anchor = byId("focus-rules").getBoundingClientRect();
  focusHelp.style.left = Math.max(8, Math.min(anchor.left, innerWidth - focusHelp.offsetWidth - 8)) + "px";
  focusHelp.style.top = Math.max(8, Math.min(anchor.bottom + 8, innerHeight - focusHelp.offsetHeight - 8)) + "px";
}
focusHelp.addEventListener("toggle", () => {
  if (focusHelp.matches(":popover-open")) positionFocusHelp();
});
window.addEventListener("resize", () => {
  if (focusHelp.matches(":popover-open")) positionFocusHelp();
});
const scopeButtons = [...document.querySelectorAll("[data-scope]")];
const windowButtons = [...document.querySelectorAll("[data-window]")];
const number = new Intl.NumberFormat("zh-CN");
const fundNumber = new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 1, maximumFractionDigits: 1});
const fundAmount = value => {
  if (value === null) return "—";
  if (Math.abs(value) < .05) return "0.0";
  return `${value > 0 ? "+" : ""}${fundNumber.format(value)}`;
};
const signed = (n, decimals = 0) => n === null ? "—" : `${n > 0 ? "+" : ""}${decimals ? n.toFixed(decimals) : number.format(n)}`;
const tone = (n) => n === null ? "missing" : n > 0 ? "in" : n < 0 ? "out" : "neutral";
const stockChange = (stock) => Number.isFinite(stock?.change) ? stock.change : null;
const changeText = (change) => change === null ? "—" : `${signed(change, 2)}%`;
const priceLineColor = (change) => change > 0 ? colors.in : change < 0 ? colors.out : colors.accent;
const currentFrame = () => replay?.frames[0];
const followsFocus = () => following && (scope === "focus" || scope === "watchlist");
const followsWatchlist = () => following && scope === "watchlist";
const isStaleMarket = () => replay ? currentFrame().state !== "complete" : scope === "market" && scenario === "incomplete";
const snapshotIndex = () => isStaleMarket() ? 17 : 20;
const distance = (quote) => quote.price !== null && quote.vwap > 0 ? (quote.price / quote.vwap - 1) * 100 : null;
const fixed = (value) => value === null ? "—" : value.toFixed(2);
const clock = new Intl.DateTimeFormat("zh-CN", {timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"});
const timeLabel = (epoch) => clock.format(epoch * 1000);
const dateLabel = new Intl.DateTimeFormat("zh-CN", {timeZone: "Asia/Shanghai", month: "numeric", day: "numeric"});
const escapeHTML = (value) => String(value).replace(/[&<>"']/g, char => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"})[char]);
function eastmoneyStockUrl(code) {
  const c = String(code == null ? "" : code).trim();
  if (!/^\d{6}$/.test(c)) return "";
  if (c.startsWith("60")) return `https://quote.eastmoney.com/sh${c}.html`;
  if (c.startsWith("68")) return `https://quote.eastmoney.com/kcb/${c}.html`;
  if (c.startsWith("00") || c.startsWith("30")) return `https://quote.eastmoney.com/sz${c}.html`;
  return "";
}
function renderEastmoneyLink(code, label = code) {
  const text = escapeHTML(label);
  const url = eastmoneyStockUrl(code);
  if (!url) return text;
  return `<a class="eastmoney-link" href="${url}" target="_blank" rel="noopener noreferrer" title="在东方财富查看个股" aria-label="在东方财富查看个股 ${escapeHTML(code)}（新标签页）">${text} ↗</a>`;
}
const quoteFor = (stock) => replay ? stock : stock.history[snapshotIndex()];
const spanLabel = (seconds) => `${Math.round(seconds)} 秒`;

function interval(stock, seconds) {
  if (replay) {
    const value = stock.windows[seconds];
    return value == null ? null : value.net / 10000;
  }
  if (seconds <= 60 && (scope === "market" || scenario === "warming" || stock.shortMissing)) return null;
  const end = snapshotIndex();
  return stock.history[end].cumulative - stock.history[end - seconds / 30].cumulative;
}

function observationFor(stock, stale) {
  if (stock.awaitingQuote) {
    const state = currentFrame().state;
    if (state === "closed") return {text: "休市 · 暂停采集"};
    if (state === "disabled") return {text: "快轨未启用"};
    if (state === "unavailable") return {text: "快轨暂不可用"};
    return {text: requestedCodes.has(stock.code) ? "已入批 · 等待新行情" : "未进本轮快轨"};
  }
  if (stale) return {text: "上一轮快照"};
  if (!replay) return {text: stock.status, tone: stock.tone};
  if (followsWatchlist() && interval(stock, 30) === null && interval(stock, 60) === null) {
    return {text: "短窗基准积累中"};
  }
  const item = stock.observation;
  if (!followsFocus() || !item) return {text: "仅观察"};
  const flow = item.retreat ? `回落时${item.flow}` : item.flow;
  return {
    text: [item.position, flow].filter(Boolean).join(" · ") || "仅观察",
    tone: item.net < 0 ? "fade" : item.position === "均价附近" ? "watch" : "",
    title: item.span ? `最近两次快轨采样 · ${spanLabel(item.span)}` : "",
  };
}

function rowsForScope() {
  let rows = replay ? currentFrame().data?.rows || [] : stocks.filter(stock => scope === "market" || stock.focus);
  if (followsWatchlist()) {
    const quotes = new Map(rows.map(stock => [stock.code, stock]));
    rows = [...watchlistCodes].map(code => {
      const stock = quotes.get(code);
      return stock ? {...stock, key: code} : {
        key: code, code, name: code, price: null, vwap: null, windows: {}, awaitingQuote: true,
      };
    });
  } else if (followsFocus() && focusCodes) {
    rows = rows.filter(stock => focusCodes.has(stock.code));
  }
  return rows.filter(stock => {
    const price = quoteFor(stock).price;
    const matchesPrice = followsWatchlist() || (price !== null && price >= priceRange[0] && price <= priceRange[1]);
    return matchesPrice && (!stockSearch || stock.code.includes(stockSearch) || stock.name.toLowerCase().includes(stockSearch));
  });
}

function selectStock(code) {
  selected = code;
  for (const button of byId("ranking-body").querySelectorAll("button[data-stock]")) {
    const active = button.dataset.stock === code;
    button.setAttribute("aria-pressed", String(active));
    button.closest("tr").classList.toggle("selected", active);
  }
  renderDetail(displayedRows.find(stock => (stock.key || stock.code) === code));
  if (matchMedia("(max-width: 990px)").matches) {
    byId("detail").scrollIntoView({ block: "start", behavior: "instant" });
  }
}

function render() {
  const sectors = following && scope === "sector";
  if (scope !== "focus" && focusHelp.matches(":popover-open")) focusHelp.hidePopover();
  byId("focus-rules").hidden = !following || scope !== "focus";
  byId("sector-filter").hidden = !sectors;
  byId("sector-table").hidden = !sectors;
  byId("stock-table").hidden = sectors;
  byId("ranking-title").textContent = sectors ? "板块资金榜" : "资金流入榜";
  byId("stock-search").placeholder = sectors ? "搜索板块或 BK 代码" : "搜索代码或名称";
  document.querySelector('[data-scope="sector"]').hidden = !following;
  if (sectors) return renderSectors();
  if (byId("board-chart")) disposeDetailChart();
  const sorted = rowsForScope();
  const visibleWindows = WINDOWS.filter(seconds =>
    seconds >= 180 || sorted.some(stock => interval(stock, seconds) !== null));
  if (preferShortSort && visibleWindows.includes(60)) {
    sortWindow = 60;
    preferShortSort = false;
  }
  if (!visibleWindows.includes(sortWindow)) sortWindow = 180;
  byId("flows-head").colSpan = visibleWindows.length;
  sorted.sort((a, b) => {
    const left = interval(a, sortWindow);
    const right = interval(b, sortWindow);
    if (left === null) return right === null ? a.code.localeCompare(b.code) : 1;
    if (right === null) return -1;
    return right - left || a.code.localeCompare(b.code);
  });
  byId("ranking-title").closest(".panel-head").querySelector(".segmented").hidden = Boolean(replay) && !following;
  for (const button of scopeButtons) {
    button.setAttribute("aria-pressed", String(button.dataset.scope === scope));
    if (["watchlist", "focus"].includes(button.dataset.scope)) button.hidden = !focusAvailable || !following;
  }
  byId("scenario-label").hidden = Boolean(replay);
  byId("fund-watchlist").hidden = !followsWatchlist();
  byId("price-range").hidden = followsWatchlist();
  byId("source-label").textContent = replay && !following ? (replay.sample ? "东财六股样本" : "东财慢轨回放") : "模拟行情";
  for (const button of windowButtons) {
    const seconds = Number(button.dataset.window);
    button.setAttribute("aria-pressed", String(seconds === sortWindow));
    const header = button.closest("th");
    header.hidden = !visibleWindows.includes(seconds);
    header.setAttribute("aria-sort", seconds === sortWindow ? "descending" : "none");
  }
  const rows = replay && !followsWatchlist() ? sorted.slice(0, 50) : sorted;
  const barMax = Object.fromEntries([180, 300].map(seconds =>
    [seconds, Math.max(0, ...rows.map(stock => Math.abs(interval(stock, seconds) ?? 0)))]));
  displayedRows = rows;
  if (!rows.some(stock => (stock.key || stock.code) === selected)) selected = rows[0]?.key || rows[0]?.code;
  const stale = isStaleMarket();
  const frame = currentFrame();
  const stamp = replay ? (frame.data ? timeLabel(frame.data.asOf) : "—") : stocks[0].history[snapshotIndex()].time;
  byId("snapshot-time").textContent = following && frame.data
    ? `${dateLabel.format(frame.data.asOf * 1000)} ${stamp}` : stamp;
  byId("range-note").textContent = followsWatchlist()
    ? `自选 ${watchlistCodes.size} 只${watchlistLimit ? ` · 上限 ${watchlistLimit} 只` : ""} · 约 ${focusInterval} 秒采集`
    : followsFocus()
    ? `重点股 ${focusCodes?.size ?? frame.data?.coverage ?? "—"} 只 · 约 ${focusInterval} 秒采集`
    : replay
    ? (replay.sample ? "六股抽样回放" : `所选交易板覆盖 ${frame.data?.coverage ?? "—"} 只 · 约 90 秒采集`)
    : scope === "market" ? "全市场快照 · 90 秒慢轨" : "重点股批量跟踪 · 12 秒采集目标";
  const notice = byId("data-notice");
  const noBaseline = replay && !stale && sorted.length && !sorted.some(stock => interval(stock, sortWindow) !== null);
  notice.hidden = !stale && !noBaseline && !(!replay && scope === "focus" && scenario === "warming");
  notice.textContent = replay
    ? (stale
      ? `${frame.state === "incomplete" ? "本轮行情不完整或已降级" : "本轮来源时段无效或行情时间未推进"}。${frame.data ? `保留 ${stamp} 的完整榜单。` : "本时段尚无完整榜单。"}`
      : `当前没有可用的${sortLabel(sortWindow)}资金基准。`)
    : stale
    ? "本轮全市场行情缺页。榜单保留 10:16:30 的完整快照，暂停显示新异动。"
    : "约 30 秒和 1 分钟的资金基准正在采集，数据就绪后会显示。";
  if (following && frame.state === "waiting") {
    notice.textContent = followsFocus() ? "等待快轨提供新鲜行情。" : "等待慢轨写入第一份行情。";
  }
  if (followsFocus()) {
    const messages = {
      disabled: "快轨尚未启用。",
      closed: "休市期间暂停重点跟踪。",
      unavailable: "快轨行情暂不可用，等下一轮采集。",
    };
    if (messages[frame.state]) notice.textContent = messages[frame.state];
    if (!stale && !visibleWindows.includes(60) && sorted.length) {
      notice.hidden = false;
      notice.textContent = "正在采集短窗基准。有数据的窗口会自动显示。";
    }
  }
  byId("ranking-count").textContent = followsWatchlist()
    ? `自选 ${rows.length} 只 · ${rows.filter(stock => !stock.awaitingQuote).length} 只有行情`
    : `显示 ${rows.length}${replay ? ` / ${sorted.length} 只更新标的` : " 只模拟标的"} · 按${sortLabel(sortWindow)}净增量排序`;
  byId("ranking-body").innerHTML = rows.map(stock => {
    const key = stock.key || stock.code;
    const isSelected = key === selected;
    const watched = watchlistCodes.has(stock.code);
    const observation = observationFor(stock, stale);
    const quote = quoteFor(stock);
    const spread = distance(quote);
    const change = stockChange(stock);
    const cells = visibleWindows.map(seconds => {
      const value = interval(stock, seconds);
      const span = replay && stock.windows[seconds]?.span_seconds;
      const slow = stock.windows?.[seconds]?.baseline_source === "slow";
      const hint = slow ? `<small class="slow-span">慢轨基准 · ${spanLabel(span)}</small>` : "";
      const width = value && barMax[seconds] ? Math.abs(value) / barMax[seconds] * 100 : 0;
      return `<td class="money ${tone(value)}"${span ? ` title="实际跨度 ${spanLabel(span)}"` : ""}>${fundAmount(value)}${hint}${width ? `<span class="money-bar" aria-hidden="true" style="--bar-width:${width.toFixed(2)}%"></span>` : ""}</td>`;
    }).join("");
    return `<tr class="stock-row${isSelected ? " selected" : ""}">
      <td><div class="stock-cell">
      ${focusAvailable && following && !followsWatchlist() ? `<button type="button" class="stock-star" data-watch-code="${escapeHTML(stock.code)}" aria-label="${escapeHTML(stock.name)}自选" aria-pressed="${watched}" title="${watched ? "移出自选" : "加入自选"}">${watched ? "★" : "☆"}</button>` : ""}
      <div class="stock-identity"><button type="button" class="stock-button" data-stock="${escapeHTML(key)}" aria-label="${escapeHTML(stock.name)} ${escapeHTML(stock.code)}" aria-pressed="${isSelected}" aria-controls="detail"><strong>${escapeHTML(stock.name)}</strong></button><small>${replay ? renderEastmoneyLink(stock.code, stock.name === stock.code && eastmoneyStockUrl(stock.code) ? "东财" : stock.code) : escapeHTML(stock.code)}${stock.sector ? ` · ${escapeHTML(stock.sector)}` : ""}</small></div></div></td>
      <td class="numeric"><span class="quote-price ${tone(change)}">${fixed(quote.price)}</span><small class="quote-change ${tone(change)}">${changeText(change)}</small></td>${cells}
      <td class="numeric ${tone(spread)}">${spread === null ? "—" : `${signed(spread, 2)}%`}</td>
      <td><span class="row-status ${observation.tone || "plain"}"${observation.title ? ` title="${observation.title}"` : ""}>${escapeHTML(observation.text)}</span></td></tr>`;
  }).join("") || (followsWatchlist() || !replay || frame.data
    ? `<tr><td class="empty-ranking" colspan="${4 + visibleWindows.length}">${stockSearch ? "当前范围内没有匹配的股票。" : followsWatchlist() ? "还没有自选股，可输入代码加入。" : "这个现价区间暂无标的。"}</td></tr>` : "");
  renderDetail(rows.find(stock => (stock.key || stock.code) === selected));
  renderLiveStatus();
}

function renderLiveStatus() {
  if (!following) return;
  const frame = currentFrame();
  const lastQuote = scope === "sector" ? Math.max(0,...(frame.data?.sectors || []).map(b=>b.at)) : frame.data?.asOf;
  byId("source-label").textContent = liveError ? "本地连接中断"
    : followsFocus() ? (lastQuote ? "自动更新 · 快轨" : "重点跟踪")
    : !lastQuote ? "等待慢轨"
    : Date.now() / 1000 - lastQuote > 240 || frame.state !== "complete" ? "上次完整行情"
    : "自动更新 · 慢轨";
}

async function refreshLive() {
  if (!following || liveRequest) return;
  liveRequest = true;
  const requestedScope = scope;
  const focus = followsFocus();
  try {
    const headers = !focus && liveRevision ? {"If-None-Match": `"${liveRevision}"`} : {};
    const response = await fetch(focus ? "./api/focus" : "./api/funds", {headers, cache: "no-store"});
    if (!following || scope !== requestedScope) return;
    if (response.status !== 304) {
      if (!response.ok) throw new Error("local funds endpoint unavailable");
      const data = await response.json();
      if (!following || scope !== requestedScope) return;
      const incoming = data.replay.frames.length ? data.replay : waiting;
      const frame = incoming.frames[0];
      if (focus) {
        if (Number.isFinite(data.interval_seconds)) focusInterval = data.interval_seconds;
        watchlistLimit = data.watchlist_limit ?? null;
        focusCodes = Array.isArray(data.focus_codes) ? new Set(data.focus_codes) : null;
        requestedCodes = new Set(data.requested_codes || []);
      }
      const revision = focus
        ? JSON.stringify([frame.state, frame.receivedAt, focusInterval, watchlistLimit, data.focus_codes, data.requested_codes])
        : data.revision;
      liveError = false;
      if (revision !== liveRevision) {
        replay = incoming;
        liveRevision = revision;
        render();
      }
    }
    liveError = false;
  } catch {
    liveError = true;
  } finally {
    liveRequest = false;
    renderLiveStatus();
    if (following && scope !== requestedScope) refreshLive();
  }
}

function sortLabel(seconds) {
  return seconds === 30 ? "约 30 秒" : `${seconds / 60} 分钟`;
}

function renderDetail(stock) {
  const detail = byId("detail");
  segmentsOpen = detail.querySelector("details")?.open ?? segmentsOpen;
  if (!stock) {
    disposeDetailChart();
    detail.innerHTML = '<h2 id="detail-title">单股详情</h2><p class="quiet">等待可回放的股票行情。</p>';
    return;
  }
  if (stock.awaitingQuote) {
    disposeDetailChart();
    const link = eastmoneyStockUrl(stock.code) ? renderEastmoneyLink(stock.code, "东财") : "";
    detail.innerHTML = `<div class="detail-name"><h2 id="detail-title">${escapeHTML(stock.code)}</h2>${link}</div><p class="quiet">${observationFor(stock, false).text}</p>`;
    return;
  }
  const stale = isStaleMarket();
  const observation = observationFor(stock, stale);
  const quote = quoteFor(stock);
  const spread = distance(quote);
  const change = stockChange(stock);
  const lineColor = priceLineColor(change);
  const detailWindow = sortWindow;
  const net = interval(stock, detailWindow);
  const span = replay && stock.windows[detailWindow]?.span_seconds;
  const points = chartPoints(stock);
  const segments = points.slice(-6).reverse();
  const chartNode = detailChart?.getDom();
  const watched = watchlistCodes.has(stock.code);
  const chartHelp = stale ? "当前保留上一轮完整行情。"
    : followsFocus() && observation.title ? `${observation.title}，主力净增量 ${fundAmount(stock.observation.net / 10000)} 万元。`
    : replay?.sample ? "这份六股样本只记录价格和资金，均价留空。"
    : "现价线颜色表示当天相对昨收的涨跌。移动鼠标可查看现价、均价和该段资金增量。";
  detail.innerHTML = `<div class="detail-heading">
    <div><div class="detail-name"><h2 id="detail-title">${escapeHTML(stock.name)}</h2>
    ${focusAvailable && following ? `<button class="stock-star" type="button" data-watch-code="${escapeHTML(stock.code)}" aria-pressed="${watched}" aria-label="资金自选" title="${watched ? "移出资金自选" : "加入资金自选"}">${watched ? "★" : "☆"}</button>` : ""}
    ${replay && eastmoneyStockUrl(stock.code) ? renderEastmoneyLink(stock.code, "东财") : ""}</div>
    <p class="detail-sub">${escapeHTML(stock.code)}${stock.sector ? ` · ${escapeHTML(stock.sector)}` : ""}${replay ? ` · ${timeLabel(stock.at)}` : ""}</p></div>
    <div class="detail-price"><span class="${tone(change)}">${fixed(quote.price)}</span><small>涨跌幅 <span class="${tone(change)}">${changeText(change)}</span></small><small>均价 ${fixed(quote.vwap)}</small></div>
  </div>
  <div class="evidence">
    <div class="detail-stat">距均价线<strong class="${tone(spread)}">${spread === null ? "—" : `${signed(spread, 2)}%`}</strong></div>
    <div class="detail-stat">${sortLabel(detailWindow)}主力增量<strong class="${tone(net)}">${net === null ? "—" : `${fundAmount(net)} 万`}</strong>${span ? `<small>${stock.windows?.[detailWindow]?.baseline_source === "slow" ? "慢轨基准 · " : "实际 "}${spanLabel(span)}</small>` : ""}</div>
    <div class="detail-stat">观察状态<strong>${escapeHTML(observation.text)}</strong></div>
  </div>
  <div class="chart-section">
    <div class="chart-title"><h3>近 10 分钟价格与资金 <span class="chart-help"><button type="button" aria-label="图表说明" aria-describedby="chart-help-text">?</button><span id="chart-help-text" role="tooltip">${escapeHTML(chartHelp)}</span></span></h3><div class="chart-key"><span><i style="border-color:${lineColor}"></i>现价</span><span><i class="vwap-key"></i>均价</span></div></div>
    ${stale && !replay ? '<p class="quiet">本轮数据不完整，趋势图待下一份完整行情。</p>' : '<div class="funds-chart" aria-label="现价、均价及分段主力资金图，同行数据也可在下方表格查看" role="img"></div>'}
  </div>
  ${stale && !replay ? "" : `<details${segmentsOpen ? " open" : ""}><summary>查看最近分段数据</summary>
    <table><thead><tr><th scope="col">时间</th><th scope="col" class="numeric">现价</th>${replay ? '<th scope="col" class="numeric">跨度</th>' : ""}<th scope="col" class="numeric">主力净增量（万元）</th></tr></thead>
    <tbody>${segments.map(point => {
      const net = point.net !== null ? fundAmount(point.net) : point.span == null ? "缺基准" : "缺资金数据";
      return `<tr><td>${point.time}</td><td class="numeric">${fixed(point.price)}</td>${replay ? `<td class="numeric">${point.span == null ? "—" : spanLabel(point.span)}</td>` : ""}<td class="money ${tone(point.net)}">${net}</td></tr>`;
    }).join("")}</tbody></table>
  </details>`}`;
  const chartSlot = detail.querySelector(".funds-chart");
  if (chartSlot && chartNode) chartSlot.replaceWith(chartNode);
  if (chartSlot) drawDetailChart(chartNode || chartSlot, points, lineColor);
  else disposeDetailChart();
}

function chartPoints(stock) {
  if (!replay) return stock.history;
  return stock.history.map(point => ({
    ...point, time: timeLabel(point.at),
    net: point.net === null ? null : point.net / 10000,
  }));
}

function disposeDetailChart() {
  detailChart?.dispose();
  detailChart = null;
}

function drawDetailChart(element, points, priceColor) {
  if (!points.length || !window.echarts) {
    element.textContent = points.length ? "图表暂不可用，可查看下方分段数据。" : "暂无可绘制的数据。";
    return;
  }
  detailChart ??= window.echarts.init(element, null, {renderer: "svg"});
  const start = points[0].at * 1000;
  const end = points.at(-1).at * 1000;
  const padding = Math.max(4000, (end - start) * .025);
  const showSeconds = end - start < 240000;
  const axisText = {color: "#546962", fontSize: 10};
  const timeAxis = {
    type: "time", min: start - padding, max: end + padding, splitNumber: 4, containShape: false,
    axisLine: {show: false}, axisTick: {show: false},
    axisPointer: {snap: true, label: {show: false}},
  };
  const line = (name, field, color, type) => ({
    name, type: "line", symbol: "circle", symbolSize: 4, showSymbol: points.length <= 8,
    connectNulls: false, lineStyle: {color, type, width: field === "price" ? 2 : 1.4},
    itemStyle: {color},
    areaStyle: field === "price" ? {origin: "start", color: new window.echarts.graphic.LinearGradient(0, 0, 0, 1, [
      {offset: 0, color: color+"25"}, {offset: 1, color: color+"00"},
    ])} : undefined,
    data: points.map(point => [point.at * 1000, point[field]]),
  });
  detailChart.setOption({
    animation: false,
    grid: [{left: 57, right: 14, top: 10, height: 112, outerBoundsMode: "none"},
           {left: 57, right: 14, top: 169, bottom: 24, outerBoundsMode: "none"}],
    graphic: {elements: [{type: "text", left: 0, top: 142, silent: true,
                        style: {text: "分段资金 · 万元", fill: "#546962", fontSize: 11, fontWeight: 650}}]},
    axisPointer: {link: [{xAxisIndex: "all"}], lineStyle: {type: "dashed", color: "#70857b"}},
    tooltip: {
      trigger: "axis", confine: true, transitionDuration: 0, backgroundColor: "#fff", borderColor: "#dce6e1",
      textStyle: {color: "#142f29", fontSize: 12},
      formatter(params) {
        const point = points[params[0]?.dataIndex];
        if (!point) return "";
        const net = point.net === null ? "—" : `${fundAmount(point.net)} 万元${point.span ? ` · ${spanLabel(point.span)}` : ""}`;
        return `<strong>${point.time}（北京时间）</strong><br>现价 ${fixed(point.price)} 元<br>均价 ${fixed(point.vwap)} 元<br>主力净增量 ${net}`;
      },
    },
    xAxis: [
      {...timeAxis, axisLabel: {show: false}},
      {...timeAxis, gridIndex: 1, axisLabel: {
        ...axisText, hideOverlap: true,
        formatter: value => showSeconds ? timeLabel(value / 1000) : timeLabel(value / 1000).slice(0, 5),
      }},
    ],
    yAxis: [
      {type: "value", scale: true, splitNumber: 3, minInterval: .01,
       axisLabel: {...axisText, formatter: value => value.toFixed(2)},
       splitLine: {lineStyle: {color: "#e0e9e4"}}},
      {type: "value", gridIndex: 1, splitNumber: 3, axisLabel: {...axisText, formatter: value => signed(value)},
       splitLine: {lineStyle: {color: "#e0e9e4"}}},
    ],
    series: [
      line("现价", "price", priceColor, "solid"),
      line("均价", "vwap", "#8a7055", "dashed"),
      {name: "主力净增量", type: "bar", xAxisIndex: 1, yAxisIndex: 1, barMaxWidth: 12,
       markLine: {silent: true, symbol: "none", label: {show: false}, lineStyle: {type: "solid", color: "#a4b7af"}, data: [{yAxis: 0}]},
       data: points.map(point => ({value: [point.at * 1000, point.net],
                                   itemStyle: {color: point.net >= 0 ? colors.in : colors.out,
                                               borderRadius: point.net >= 0 ? [2, 2, 0, 0] : [0, 0, 2, 2]}}))},
    ],
  });
  detailChart.resize();
}

function switchScope(nextScope, code) {
  if (scope === nextScope && !code) return;
  if (code) selected = code;
  if (scope !== nextScope) {
    if (scope === "sector" || nextScope === "sector") {
      stockSearch = byId("stock-search").value = "";
      sectorView.member = null;
      document.querySelector(".table-scroll").scrollTop = 0;
      byId("detail").scrollTop = 0;
    }
    scope = nextScope;
    sortWindow = followsFocus() ? 60 : 180;
    preferShortSort = followsFocus();
    if (following) {
      liveRevision = null;
      replay = waiting;
    }
  }
  render();
  if (following) refreshLive();
}

for (const button of scopeButtons) {
  button.addEventListener("click", () => switchScope(button.dataset.scope));
}
for (const button of windowButtons) {
  button.addEventListener("click", () => {
    preferShortSort = false;
    sortWindow = Number(button.dataset.window);
    render();
  });
}
byId("ranking-body").addEventListener("click", event => {
  const control = event.target.closest("button, a, input, select, textarea");
  const stockButton = control || event.target.closest(".stock-row")?.querySelector("button[data-stock]");
  if (stockButton?.dataset.stock) selectStock(stockButton.dataset.stock);
});
byId("scenario").addEventListener("change", event => {
  scenario = event.target.value;
  render();
});
const pricePresets = [...document.querySelectorAll("[data-price-max]")];
function applyPriceRange() {
  const lower = byId("price-min");
  const upper = byId("price-max");
  const maximum = upper.value === "" ? Infinity : upper.valueAsNumber;
  const invalid = !lower.validity.valid || !upper.validity.valid || lower.valueAsNumber > maximum;
  byId("price-error").hidden = !invalid;
  for (const button of pricePresets) {
    button.setAttribute("aria-pressed", String(!invalid && lower.valueAsNumber === 0 && button.dataset.priceMax === upper.value));
  }
  if (invalid) return;
  priceRange = [lower.valueAsNumber, maximum];
  byId("ranking-body").closest(".table-scroll").scrollTop = 0;
  render();
}
for (const input of [byId("price-min"), byId("price-max")]) input.addEventListener("input", applyPriceRange);
for (const button of pricePresets) {
  button.addEventListener("click", () => {
    byId("price-min").value = "0";
    byId("price-max").value = button.dataset.priceMax;
    applyPriceRange();
  });
}
byId("stock-search").addEventListener("input", event => {
  stockSearch = event.target.value.trim().toLowerCase();
  event.target.closest(".ranking").querySelector(".table-scroll").scrollTop = 0;
  render();
});
new ResizeObserver(() => detailChart?.resize()).observe(byId("detail"));

function setWatchlist(codes) {
  watchlistCodes = new Set(codes);
  byId("watchlist-clear").disabled = watchlistBusy || !watchlistCodes.size;
  byId("watchlist-codes").innerHTML = codes.map(code =>
    `<button type="button" class="follow-button" data-watch-code="${escapeHTML(code)}" aria-label="移出自选 ${escapeHTML(code)}">${escapeHTML(code)} ×</button>`).join("");
  render();
}

function watchlistMessage(text) {
  const node = byId("watchlist-message");
  node.textContent = text;
  node.hidden = !text;
}

async function changeWatchlist(code) {
  if (watchlistBusy) return;
  watchlistBusy = true;
  byId("watchlist-clear").disabled = true;
  const included = !watchlistCodes.has(code);
  try {
    const response = await fetch("/api/funds-watchlist", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({code, selected: included}),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    setWatchlist(data.codes);
    byId("watchlist-form").reset();
    watchlistMessage(included ? `${code} 已加入资金自选。` : `${code} 已移出资金自选。`);
    if (included && following && scope !== "sector") switchScope("watchlist", code);
  } catch (error) {
    watchlistMessage(error.message || "资金自选暂无法保存。");
  } finally {
    watchlistBusy = false;
    byId("watchlist-clear").disabled = !watchlistCodes.size;
  }
}

async function clearWatchlist() {
  if (watchlistBusy || !watchlistCodes.size) return;
  if (!window.confirm(`确定清空全部 ${watchlistCodes.size} 只资金自选吗？`)) return;
  watchlistBusy = true;
  byId("watchlist-clear").disabled = true;
  try {
    const response = await fetch("/api/funds-watchlist", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({clear: true}),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    setWatchlist(data.codes);
    watchlistMessage("资金自选已清空。");
  } catch (error) {
    watchlistMessage(error.message || "资金自选暂无法保存。");
  } finally {
    watchlistBusy = false;
    byId("watchlist-clear").disabled = !watchlistCodes.size;
  }
}

byId("watchlist-clear").addEventListener("click", clearWatchlist);
byId("watchlist-form").addEventListener("submit", event => {
  event.preventDefault();
  const code = byId("watchlist-code").value;
  if (watchlistCodes.has(code)) watchlistMessage(`${code} 已在资金自选。`);
  else changeWatchlist(code);
});
for (const region of ["detail", "watchlist-codes", "ranking-body"]) {
  byId(region).addEventListener("click", event => {
    const button = event.target.closest("[data-watch-code]");
    if (button) changeWatchlist(button.dataset.watchCode);
  });
}
render();
if (following && location.hash === "#sectors") switchScope("sector");
if (location.pathname.startsWith("/funds/")) document.querySelector(".old-link").href = "/";
if (liveAvailable) {
  if (focusAvailable) {
    fetch("/api/funds-watchlist", {cache: "no-store"})
      .then(response => {
        if (!response.ok) throw new Error("资金自选暂不可读。");
        return response.json();
      })
      .then(data => setWatchlist(data.codes))
      .catch(() => watchlistMessage("资金自选暂不可读。"));
  }
  refreshLive();
  setInterval(() => { if (!followsFocus()) refreshLive(); }, 10000);
  setInterval(() => { if (followsFocus()) refreshLive(); }, 3000);
}
