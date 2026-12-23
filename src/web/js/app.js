let chart, payload, runsExpanded = false;
// 收益详情:折线图默认近 14 日,每日收益表默认近 7 日;日期筛选只作用于表格与 CSV。
const CHART_DAYS = 14;
const TABLE_DAYS = 7;
const earnFilter = { from: "", to: "" };
const RUN_PREVIEW = 5;
const POLL_MS = 15000;
const STALE_MS = 4 * 60 * 1000;
const TZ_SHANGHAI = "Asia/Shanghai";
let lastRefreshAt = 0;
let ageTimer = null;
const fmt = (n, d = 2) => Number(n).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
const ts = ms => ms ? new Date(ms).toLocaleString("zh-CN", { timeZone: TZ_SHANGHAI, hour12: false }) : "–";
const esc = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const displayCcy = c => (c === "UST" ? "USDT" : c);

function agoLabel(ms) {
  if (!ms) return "–";
  const sec = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (sec < 60) return `${sec} 秒前`;
  const min = Math.max(1, Math.round(sec / 60));
  return `${min} 分钟前`;
}
function formatUpdated(ms) {
  if (!ms) return "数据更新于 –";
  return `数据更新于 ${ts(ms)}（${agoLabel(ms)}）GMT+8`;
}
function dataIsStale(ms) {
  return !!ms && (Date.now() - ms > STALE_MS);
}
function liveSlotName(ms, offsetMin) {
  const d = new Date(ms + offsetMin * 60000);
  const p = n => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}${p(d.getUTCMonth() + 1)}${p(d.getUTCDate())}${p(d.getUTCHours())}${p(d.getUTCMinutes())}`;
}
async function fetchOnePayload(url) {
  const r = await fetch(url, { cache: "no-store", headers: { "Cache-Control": "no-cache", "Pragma": "no-cache" } });
  if (r.status === 404) return { missing: true };
  if (!r.ok) throw new Error("读取失败: HTTP " + r.status);
  const data = await r.json();
  return data && typeof data === "object" ? data : null;
}
async function fetchPayload() {
  // GitHub Pages CDN 对 data.json 固定 10 分钟缓存且忽略查询串。
  // live/YYYYMMDDHHMM.json 按 UTC 分钟命名,10 分钟内不复用,首次请求是未命中。
  const now = Date.now();
  const urls = [0, -1, -2].map(off => `live/${liveSlotName(now, off)}.json?t=${now}`);
  urls.push(`data.json?t=${now}`);
  const results = await Promise.all(urls.map(url => fetchOnePayload(url).catch(() => null)));
  const found = results.filter(x => x && !x.missing && x.generated_ms);
  if (found.length) {
    found.sort((a, b) => (b.generated_ms || 0) - (a.generated_ms || 0));
    return found[0];
  }
  if (results.every(x => x && x.missing)) throw new Error("暂无数据 — 等机器人跑完第一轮后就会出现");
  throw new Error("读取 data.json 失败");
}

function enrichDaily(rows) {
  // Prefer published net/gross/fee; else estimate 15% platform fee from 实领
  return (rows || []).map(r => {
    const net = Number(r.net != null ? r.net : r.amount) || 0;
    let gross = r.gross, fee = r.fee, est = !!r.fee_estimated;
    if (gross == null || fee == null) {
      gross = net / 0.85;
      fee = gross - net;
      est = true;
    }
    const out = { date: r.date, net, gross: Number(gross), fee: Number(fee), fee_estimated: est, amount: net };
    if (r.parts) out.parts = r.parts; // 合并视图:各币种当日实领
    return out;
  });
}
function windowMeta(daily) {
  const rows = enrichDaily(daily);
  const net = rows.reduce((s, r) => s + r.net, 0);
  const gross = rows.reduce((s, r) => s + r.gross, 0);
  const fee = rows.reduce((s, r) => s + r.fee, 0);
  return { rows, net, gross, fee, days: rows.length, estimated: rows.some(r => r.fee_estimated) };
}
let lastEarnSeries = [];
let lastEarnCtx = null; // { d, unit } 供日期筛选变更后只重绘总览
function earnFilterActive() { return !!(earnFilter.from || earnFilter.to); }
function onEarnFilterChange() {
  const f = document.getElementById("earnFrom");
  const t = document.getElementById("earnTo");
  earnFilter.from = (f && f.value) || "";
  earnFilter.to = (t && t.value) || "";
  if (lastEarnCtx) renderOverview(lastEarnCtx.d, lastEarnCtx.unit);
}
function resetEarnFilter() {
  earnFilter.from = "";
  earnFilter.to = "";
  const f = document.getElementById("earnFrom");
  const t = document.getElementById("earnTo");
  if (f) f.value = "";
  if (t) t.value = "";
  if (lastEarnCtx) renderOverview(lastEarnCtx.d, lastEarnCtx.unit);
}
function bindEarnFilter() {
  for (const id of ["earnFrom", "earnTo"]) {
    const el = document.getElementById(id);
    if (el && !el.dataset.bound) {
      el.dataset.bound = "1";
      el.addEventListener("change", onEarnFilterChange);
      el.addEventListener("input", onEarnFilterChange);
    }
  }
}
bindEarnFilter();
function downloadEarnCsv() {
  const rows = lastEarnSeries || [];
  if (!rows.length) { alert("暂无收益明细可下载"); return; }
  const split = rows.some(r => r.parts) ? earnSplitKeys(rows) : [];
  const lines = [["日期", "实领收益", "账面收益", "服务费", "费用是否估算", ...split.map(k => displayCcy(k) + "实领")].join(",")];
  for (const r of rows) {
    const cells = [r.date, r.net, r.gross, r.fee, r.fee_estimated ? "是" : "否"];
    for (const k of split) cells.push((r.parts && r.parts[k]) || 0);
    lines.push(cells.join(","));
  }
  const blob = new Blob(["\ufeff" + lines.join("\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "绿叶放贷-每日收益.csv";
  a.click();
  URL.revokeObjectURL(a.href);
}

function daysLeft(ms) {
  if (!ms) return null;
  const d = (ms - Date.now()) / 86400000;
  if (d < 0) return "已到期";
  if (d < 1) return "不到 1 天";
  return `约 ${Math.ceil(d)} 天`;
}
function fmtAmt(n) {
  const x = Number(n) || 0;
  if (x > 0 && x < 0.01) return fmt(x, 4);
  return fmt(x, 2);
}
function idleCopy(available) {
  if (available <= 0) return { count: "无余额", amt: "0.00", tip: null };
  if (available < 0.01) return { count: "少量闲置", amt: fmt(available, 4), tip: "不足最小挂单" };
  return { count: "可挂出", amt: fmt(available, 2), tip: null };
}

function setView(name) {
  for (const id of ["overview", "detail"])
    document.getElementById("view-" + id).hidden = id !== name;
  document.querySelectorAll(".nav button").forEach(btn => btn.classList.toggle("on", btn.dataset.view === name));
  if (name === "overview" && chart) setTimeout(() => { try { chart.resize(); } catch (_) {} }, 0);
  syncDesktopNav();
}

// PC 端(>=960px):把底部 Tab 导航移进顶栏,作为分段标签;手机端放回 body 末尾保持底部固定栏。
const desktopNavMq = window.matchMedia("(min-width: 960px)");
function syncDesktopNav() {
  const nav = document.querySelector(".nav");
  const topMain = document.querySelector(".top-main");
  if (!nav || !topMain) return;
  if (desktopNavMq.matches) {
    if (nav.parentElement !== topMain) topMain.insertBefore(nav, topMain.querySelector(".tools"));
  } else if (nav.parentElement !== document.body) {
    document.body.appendChild(nav);
  }
}
// 宽屏下明细页默认展开各折叠区,充分利用横向空间;手机端保持默认收起。
function applyDesktopDetailDefaults() {
  if (!desktopNavMq.matches) return;
  for (const id of ["lentFold", "lentTableFold", "offerFold", "runsFold"]) {
    const el = document.getElementById(id);
    if (el) el.open = true;
  }
}
if (desktopNavMq.addEventListener) desktopNavMq.addEventListener("change", syncDesktopNav);
else if (desktopNavMq.addListener) desktopNavMq.addListener(syncDesktopNav);
syncDesktopNav();
applyDesktopDetailDefaults();

async function refresh(fromButton) {
  const err = document.getElementById("error");
  const btn = document.getElementById("refreshBtn");
  if (btn && fromButton) {
    btn.classList.add("busy");
    btn.classList.remove("ok");
    const txt = btn.querySelector(".txt");
    if (txt) txt.textContent = "读取中";
  }
  try {
    payload = await fetchPayload();
    lastRefreshAt = Date.now();
    err.textContent = "";
    err.classList.remove("show");
  } catch (e) {
    err.textContent = "更新失败：" + e.message;
    err.classList.add("show");
    if (btn && fromButton) {
      btn.classList.remove("busy");
      const txt = btn.querySelector(".txt");
      if (txt) txt.textContent = "刷新";
    }
    return;
  }
  render();
  if (btn && fromButton) {
    btn.classList.remove("busy");
    btn.classList.add("ok");
    const txt = btn.querySelector(".txt");
    if (txt) txt.textContent = "已更新";
    // 看板约每 2 分钟由 Actions 发布;每次读取都带时间戳并禁用缓存
    const line = document.getElementById("statusLine");
    if (line) {
      const tip = document.createElement("span");
      tip.className = "sep";
      tip.textContent = "·";
      // soft note appended once visually via status rebuild on next render; keep button state briefly
    }
    setTimeout(() => {
      btn.classList.remove("ok");
      if (txt) txt.textContent = "刷新";
    }, 1600);
  }
}

function table(headers, rows) {
  if (!rows.length) return '<div class="empty">目前没有数据</div>';
  return `<div class="table-wrap"><table><tr>${headers.map(h => `<th>${h}</th>`).join("")}</tr>` +
    rows.map(r => `<tr>${r.map(c => `<td>${c}</td>`).join("")}</tr>`).join("") + "</table></div>";
}

function yesterdayAmount(daily) {
  if (!daily || !daily.length) return null;
  const last = daily[daily.length - 1].date;
  const dt = new Date(last + "T00:00:00Z");
  dt.setUTCDate(dt.getUTCDate() - 1);
  const hit = daily.find(x => x.date === dt.toISOString().slice(0, 10));
  return hit ? hit.amount : null;
}

function filterDaily(daily, range) {
  if (!daily || !daily.length) return [];
  if (range === "all") return daily.slice();
  const days = Number(range);
  if (!Number.isFinite(days)) return daily.slice();
  const last = daily[daily.length - 1].date;
  const end = new Date(last + "T00:00:00Z");
  const start = new Date(end);
  start.setUTCDate(start.getUTCDate() - (days - 1));
  return daily.filter(x => x.date >= start.toISOString().slice(0, 10));
}


function groupLoans(items) {
  const map = new Map();
  for (const p of items || []) {
    const rate = Number(p.rate_pct) || 0;
    const key = [p.period, rate.toFixed(8), p.used ? 1 : 0, fmt(p.amount, 2), p._ccy || ""].join("|");
    if (!map.has(key)) {
      map.set(key, {
        count: 0, amountEach: Number(p.amount) || 0, total: 0,
        rate_pct: rate, apr_pct: Number(p.apr_pct) || rate * 365,
        period: p.period, used: !!p.used,
        opened_ms: p.opened_ms, expires_ms: p.expires_ms, _ccy: p._ccy || "",
      });
    }
    const g = map.get(key);
    g.count += 1;
    g.total += Number(p.amount) || 0;
    g.opened_ms = Math.min(g.opened_ms || p.opened_ms, p.opened_ms);
    g.expires_ms = Math.max(g.expires_ms || p.expires_ms, p.expires_ms);
  }
  return [...map.values()].sort((a, b) => b.total - a.total);
}

function renderFreshness() {
  const updated = formatUpdated(payload && payload.generated_ms);
  const stale = dataIsStale(payload && payload.generated_ms);
  const foot = document.getElementById("updatedFoot");
  if (foot) foot.textContent = stale ? `${updated} · 数据可能已过时` : updated;
  return { updated, stale };
}
function renderStatus() {
  const el = document.getElementById("statusLine");
  if (!el || !payload) return;
  const { updated, stale } = renderFreshness();
  const runs = payload.runs || [];
  const staleHtml = stale
    ? `<span class="sep">·</span><span class="stale">数据可能已过时（已超过 ${Math.max(1, Math.round((Date.now() - payload.generated_ms) / 60000))} 分钟未更新）</span>`
    : "";
  if (!runs.length) {
    el.innerHTML = `<span>${esc(updated)}</span>${staleHtml}`;
    return;
  }
  const latest = runs[0];
  const cls = latest.ok ? "ok" : "bad";
  const label = latest.ok ? "运行正常" : "最近失败";
  const dry = latest.dry_run ? " · 模拟运行" : "";
  el.innerHTML = `<span class="${cls}">● ${label}${dry}</span><span class="sep">·</span><span>${esc(updated)}</span>${staleHtml}`;
}

function renderRuns(hostId, limit) {
  const runs = payload.runs || [];
  const host = document.getElementById(hostId);
  const runsSum = document.getElementById("runsSummary");
  if (runsSum && hostId === "runsFull") {
    runsSum.textContent = runs.length ? `运行记录 · ${runs.length} 条` : "运行记录 · 暂无";
  }
  if (!runs.length) { host.innerHTML = '<div class="empty">暂无记录</div>'; return; }
  const capped = limit != null;
  const show = capped ? runs.slice(0, limit) : runs;
  let html = show.map(r => `
    <details class="run">
      <summary>
        <span>${r.ok ? "✅" : "❌"}</span>
        <span class="runTime">${ts(r.ts_ms)}</span>
        ${r.dry_run ? '<span class="tag amber">模拟运行</span>' : ""}
      </summary>
      <pre>${esc(r.log || "(无输出)")}</pre>
    </details>`).join("");
  if (runs.length > RUN_PREVIEW) {
    html += capped
      ? `<button type="button" class="more" onclick="runsExpanded=true;renderDetailRuns()">展开更多（共 ${runs.length} 次）</button>`
      : `<button type="button" class="more" onclick="runsExpanded=false;renderDetailRuns()">收起，只看最近 ${RUN_PREVIEW} 次</button>`;
  }
  host.innerHTML = html;
}
function renderDetailRuns() { renderRuns("runsFull", runsExpanded ? null : RUN_PREVIEW); }

function historyLabel(daily, d30, d7) {
  const n = (daily || []).length;
  if (n <= 0) return "暂无利息记录";
  if (n < 7) return `近 ${n} 日记录合计`;
  if (n < 30) return `近 ${n} 日记录 · 近7日 +${fmt(d7, 2)}`;
  // only show 7d subline when it differs from 30d
  if (Math.abs(Number(d30) - Number(d7)) < 1e-9) return "近30日与近7日相同";
  return `含近7日 +${fmt(d7, 2)}`;
}

function renderEarnFilter(rows, filtering, lo, hi) {
  const f = document.getElementById("earnFrom");
  const t = document.getElementById("earnTo");
  const reset = document.getElementById("earnReset");
  const scope = document.getElementById("earnScope");
  const hint = document.getElementById("earnFilterHint");
  bindEarnFilter();
  if (rows.length) {
    const minD = rows[0].date, maxD = rows[rows.length - 1].date;
    for (const el of [f, t]) {
      if (!el) continue;
      el.min = minD; el.max = maxD; el.disabled = false;
    }
  } else {
    for (const el of [f, t]) if (el) el.disabled = true;
  }
  // 不覆盖用户正在编辑的输入框
  if (f && document.activeElement !== f && f.value !== earnFilter.from) f.value = earnFilter.from;
  if (t && document.activeElement !== t && t.value !== earnFilter.to) t.value = earnFilter.to;
  if (reset) reset.hidden = !filtering;
  const n = lastEarnSeries.length;
  const sum = lastEarnSeries.reduce((s, r) => s + r.net, 0);
  if (!filtering) {
    if (scope) scope.textContent = rows.length ? `近 ${Math.min(TABLE_DAYS, rows.length)} 日` : "";
    if (hint) hint.textContent = rows.length > TABLE_DAYS
      ? `默认显示近 ${TABLE_DAYS} 日，查看其他时间请使用上方日期筛选`
      : "";
    return;
  }
  if (scope) scope.textContent = `筛选结果 · ${n} 日`;
  let rangeText;
  if (lo && hi) rangeText = `${lo} 至 ${hi}`;
  else if (lo) rangeText = `${lo} 起`;
  else rangeText = `截至 ${hi}`;
  if (hint) {
    hint.textContent = n
      ? `筛选 ${rangeText} · 共 ${n} 日，实领合计 +${fmt(sum, 2)}`
      : `筛选 ${rangeText} · 共 0 日`;
  }
}

function groupByRate(items) {
  // 按日利率(保留 4 位小数)归并在贷仓位,利率从高到低
  const map = new Map();
  for (const p of items || []) {
    const rate = Number(p.rate_pct) || 0;
    const key = rate.toFixed(4);
    if (!map.has(key)) map.set(key, { key, rate: Number(key), count: 0, amount: 0, periods: new Set(), ccys: new Set() });
    const g = map.get(key);
    g.count += 1;
    g.amount += Number(p.amount) || 0;
    if (p.period != null) g.periods.add(Number(p.period));
    if (p._ccy) g.ccys.add(p._ccy);
  }
  return [...map.values()].sort((a, b) => b.rate - a.rate);
}


// ===== 合并视图:「全部 (USDT+USD)」 =====
// USDT 与 USD 都按 1:1 美元计价,合并视图金额单位显示 USD。
const ALL_KEY = "ALL";
const ALL_UNIT = "USD";
const CCY_ORDER = ["UST", "USD"];
function orderCcys(keys) {
  return keys.slice().sort((a, b) => {
    const ia = CCY_ORDER.indexOf(a), ib = CCY_ORDER.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
  });
}
function usableCcys() {
  const all = (payload && payload.currencies) || {};
  return orderCcys(Object.keys(all).filter(k => all[k] && typeof all[k] === "object" && !all[k].error));
}
function ccyTag(ccy) {
  if (!ccy) return "";
  return `<span class="ccy-tag ${ccy === "USD" ? "usd" : "ust"}">${esc(displayCcy(ccy))}</span>`;
}
function earnSplitKeys(rows) {
  const set = new Set();
  for (const r of rows || []) for (const k of Object.keys(r.parts || {})) set.add(k);
  return orderCcys([...set]);
}
function combineCurrencies(keys) {
  const num = x => Number(x) || 0;
  const parts = keys.map(k => ({ key: k, d: payload.currencies[k] }));
  const items = [], offers = [];
  let balance = 0, available = 0, lentTotal = 0, weightedSum = 0;
  const sums = { today: 0, d7: 0, d30: 0, window_total: 0, net_total: 0, gross_total: 0, fee_total: 0 };
  const byDate = new Map();
  let feeNote = "", feeEstimated = false;
  for (const { key, d } of parts) {
    balance += num(d.balance);
    available += Math.max(0, num(d.available));
    const lent = d.lent || {};
    let lt = num(lent.total);
    const its = lent.items || [];
    if (!lt && its.length) lt = its.reduce((s, p) => s + num(p.amount), 0);
    let wr = num(lent.weighted_rate_pct);
    if (!wr && lt) wr = its.reduce((s, p) => s + num(p.amount) * num(p.rate_pct), 0) / lt;
    lentTotal += lt;
    weightedSum += wr * lt;
    for (const p of its) items.push({ ...p, _ccy: key });
    for (const o of d.offers || []) offers.push({ ...o, _ccy: key });
    const e = d.earnings || {};
    const meta = windowMeta(e.daily || []);
    sums.today += num(e.today);
    sums.d7 += num(e.d7);
    sums.d30 += num(e.d30);
    const net = e.net_total != null ? num(e.net_total) : (e.window_total != null ? num(e.window_total) : meta.net);
    sums.net_total += net;
    sums.window_total += e.window_total != null ? num(e.window_total) : net;
    sums.gross_total += e.gross_total != null ? num(e.gross_total) : net / 0.85;
    sums.fee_total += e.fee_total != null ? num(e.fee_total) : (e.gross_total != null ? num(e.gross_total) : net / 0.85) - net;
    if ((e.fee_mode || "").startsWith("estimated") || e.gross_total == null || meta.estimated) feeEstimated = true;
    if (!feeNote && e.fee_note) feeNote = e.fee_note;
    for (const r of meta.rows) {
      const cur = byDate.get(r.date) || { date: r.date, net: 0, gross: 0, fee: 0, amount: 0, fee_estimated: false, parts: {} };
      cur.net += r.net; cur.gross += r.gross; cur.fee += r.fee; cur.amount += r.net;
      cur.fee_estimated = cur.fee_estimated || r.fee_estimated;
      cur.parts[key] = (cur.parts[key] || 0) + r.net;
      byDate.set(r.date, cur);
    }
  }
  items.sort((a, b) => (num(b.rate_pct) - num(a.rate_pct)));
  const daily = [...byDate.values()].sort((a, b) => a.date.localeCompare(b.date));
  const weighted = lentTotal > 0 ? weightedSum / lentTotal : 0;
  // 窗口天数:各币种里记录天数最多的那个(同一天多币种只算一天)
  const windowDays = Math.max(daily.length, ...parts.map(({ d }) => num((d.earnings || {}).window_days)));
  return {
    _all: true,
    _keys: keys,
    _parts: parts.map(({ key, d }) => ({
      key, balance: num(d.balance), available: Math.max(0, num(d.available)),
      lent: num(d.lent && d.lent.total),
      offers: (d.offers || []).reduce((s, o) => s + num(o.amount), 0),
      weighted: num(d.lent && d.lent.total) > 0 ? num(d.lent.weighted_rate_pct) : null,
      frr: d.frr && typeof d.frr === "object" ? d.frr : null,
      offerList: d.offers || [],
    })),
    currency: ALL_UNIT,
    balance, available,
    lent: { total: lentTotal, weighted_rate_pct: weighted, apr_pct: weighted * 365, items },
    offers,
    earnings: {
      ...sums,
      fee_mode: feeEstimated ? "estimated_15pct" : "",
      fee_note: feeNote,
      window_days: windowDays,
      window_apr_pct: lentTotal && windowDays ? (sums.net_total / windowDays) * 365 / lentTotal * 100 : 0,
      daily,
    },
  };
}
function diffText(weighted, frrDaily) {
  if (frrDaily == null || weighted == null) return "–";
  const diff = weighted - frrDaily;
  const sign = diff > 0.00005 ? "+" : diff < -0.00005 ? "-" : "";
  return `${sign}${Math.abs(diff).toFixed(4)} 个百分点`;
}
function renderFrrCompare(d) {
  const card = document.getElementById("frrCard");
  const box = document.getElementById("frrCompare");
  if (!card || !box) return;
  const isAll = !!d._all;
  card.classList.toggle("all-mode", isAll);
  box.hidden = !isAll;
  if (!isAll) { box.innerHTML = ""; return; }
  box.innerHTML = `<div class="frr-cmp-grid">` + d._parts.map(p => {
    const name = displayCcy(p.key);
    const frrDaily = p.frr && Number(p.frr.daily_pct) > 0 ? Number(p.frr.daily_pct) : null;
    const amt = p.frr && p.frr.amount_available != null ? Number(p.frr.amount_available) : null;
    const offers = p.offerList || [];
    const offerTotal = offers.reduce((s, o) => s + (Number(o.amount) || 0), 0);
    return `<div class="frr-cmp">
      <div class="frr-cmp-h">${ccyTag(p.key)}<span>${esc(name)} FRR</span></div>
      <div class="frr-cmp-rate">${frrDaily != null ? `${frrDaily.toFixed(4)}%<small>/日</small>` : "–"}</div>
      <div class="frr-cmp-apr">年化 <b>${frrDaily != null ? (frrDaily * 365).toFixed(2) + "%" : "–"}</b></div>
      <dl class="frr-cmp-rows">
        <div><dt>在贷加权</dt><dd>${p.weighted != null ? p.weighted.toFixed(4) + "%/日" : "–"}</dd></div>
        <div><dt>相对 FRR</dt><dd>${diffText(p.weighted, frrDaily)}</dd></div>
        <div><dt>在贷金额</dt><dd>${fmt(p.lent, 2)}</dd></div>
        <div><dt>挂单 / 闲置</dt><dd>${fmt(offerTotal, 0)} / ${fmt(p.available, 0)}</dd></div>
        <div><dt>FRR 可借量</dt><dd>${amt != null && isFinite(amt) ? fmt(amt, 0) : "–"}</dd></div>
      </dl>
    </div>`;
  }).join("") + `</div>`;
}

function renderMarketCards(d, unit) {
  const items = (d.lent && d.lent.items) || [];
  const offers = d.offers || [];
  const available = Math.max(0, Number(d.available) || 0);
  const lentTotal = Number(d.lent && d.lent.total) || 0;
  const weighted = lentTotal > 0 ? Number(d.lent.weighted_rate_pct) || 0 : null;

  // USDT 牌价 FRR:来自发布端写入的 data.json currencies.<ccy>.frr;缺失时显示 –
  const frr = d.frr && typeof d.frr === 'object' ? d.frr : null;
  const frrDaily = frr && Number(frr.daily_pct) > 0 ? Number(frr.daily_pct) : null;
  const set = (id, html) => { const el = document.getElementById(id); if (el) el.innerHTML = html; };
  renderFrrCompare(d);
  if (d._all) {
    set('frrTitle', '牌价 FRR 对比');
    set('frrNote', esc('新挂单从各自币种当时的牌价 FRR 起挂。' + d._parts.map(p => {
      const n = (p.offerList || []).length;
      return `${displayCcy(p.key)} 挂单 ${n} 笔、闲置 ${fmt(p.available, 2)}`;
    }).join('；') + '。' + (d._parts.some(p => !(p.frr && Number(p.frr.daily_pct) > 0)) ? ' 部分币种 FRR 暂未取到。' : '')));
  } else {
  set('frrTitle', `${esc(unit)} 牌价 FRR`);
  set('frrRate', frrDaily != null ? `${frrDaily.toFixed(4)}%<small>/日</small>` : '–');
  set('frrApr', frrDaily != null ? `${(frrDaily * 365).toFixed(2)}%` : '–');
  set('frrWeighted', weighted != null ? `${weighted.toFixed(4)}%/日` : '–');
  if (frrDaily != null && weighted != null) {
    const diff = weighted - frrDaily;
    const sign = diff > 0.00005 ? '+' : diff < -0.00005 ? '-' : '';
    set('frrDiff', `${sign}${Math.abs(diff).toFixed(4)} 个百分点`);
  } else {
    set('frrDiff', '–');
  }
  const amtAvail = frr && frr.amount_available != null ? Number(frr.amount_available) : null;
  set('frrAmount', amtAvail != null && isFinite(amtAvail) ? `${fmt(amtAvail, 0)} ${esc(unit)}` : '–');

  const offerTotal = offers.reduce((s, o) => s + (Number(o.amount) || 0), 0);
  let note;
  if (offers.length) {
    const rates = offers.map(o => Number(o.rate_pct) || 0).filter(x => x > 0);
    const lo = rates.length ? Math.min(...rates) : null;
    const hi = rates.length ? Math.max(...rates) : null;
    const rateText = lo == null ? '' : (lo.toFixed(4) === hi.toFixed(4)
      ? `，利率 ${lo.toFixed(4)}%/日`
      : `，利率 ${lo.toFixed(4)}%–${hi.toFixed(4)}%/日`);
    note = `新挂单从当时的牌价 FRR 起挂。当前挂单 ${offers.length} 笔，合计 ${fmt(offerTotal, 2)} ${unit}${rateText}；闲置 ${fmt(available, 2)} ${unit}。`;
  } else {
    note = `新挂单从当时的牌价 FRR 起挂。当前没有挂单，闲置 ${fmt(available, 2)} ${unit}。`;
  }
  if (frrDaily == null) note += ' FRR 暂未取到。';
  set('frrNote', esc(note));
  }

  // 在贷仓位 · 按利率
  const groups = groupByRate(items);
  const sumAmt = items.reduce((s, p) => s + (Number(p.amount) || 0), 0);
  const base = sumAmt > 0 ? sumAmt : lentTotal;
  set('posCount', d._all ? `${items.length} 笔 · ${d._keys.map(displayCcy).join("+")}` : `${items.length} 笔`);
  const head = '<thead><tr><th>日利率</th><th>年化</th><th>笔数</th><th>金额</th><th>天期</th><th>占比</th><th class="barcell"></th></tr></thead>';
  const body = groups.length ? groups.map(g => {
    const share = base > 0 ? g.amount / base * 100 : 0;
    const periods = [...g.periods].sort((a, b) => a - b).join('/') + ' 天';
    return `<tr>
      <td class="rate">${g.rate.toFixed(4)}%</td>
      <td>${(g.rate * 365).toFixed(2)}%</td>
      <td>${g.count}</td>
      <td>${fmt(g.amount, 2)}${d._all ? `<div class="ccy-sub">${orderCcys([...g.ccys]).map(ccyTag).join("")}</div>` : ""}</td>
      <td>${esc(periods)}</td>
      <td>${share.toFixed(1)}%</td>
      <td class="barcell"><div class="sharebar"><i style="width:${Math.max(0, Math.min(100, share)).toFixed(1)}%"></i></div></td>
    </tr>`;
  }).join('') : '<tr><td class="pos-empty" colspan="7">当前无在贷</td></tr>';
  set('posTable', head + `<tbody>${body}</tbody>`);
  set('posTotal', `${fmt(lentTotal || sumAmt, 2)} ${esc(unit)}`);
}

function renderOverview(d, unit) {
  const items = (d.lent && d.lent.items) || [];
  const offers = d.offers || [];
  const balance = Number(d.balance) || 0;
  const available = Math.max(0, Number(d.available) || 0);
  const lentTotal = Number(d.lent.total) || 0;
  const offerTotal = offers.reduce((s, o) => s + (Number(o.amount) || 0), 0);
  const denom = balance > 0 ? balance : (lentTotal + offerTotal + available);
  const pct = amt => denom > 0 ? amt / denom * 100 : 0;
  const today = Number(d.earnings.today) || 0;
  const tomorrow = items.reduce((s, p) => s + (Number(p.amount) || 0) * (Number(p.rate_pct) || 0) / 100, 0);
  const yAmt = yesterdayAmount(d.earnings.daily);

  document.getElementById("heroCcy").textContent = d._all ? d._keys.map(displayCcy).join(" + ") : unit;
  document.getElementById("heroTotal").innerHTML =
    `${fmt(balance, 2)}<span class="balance-unit" id="heroUnit">${esc(unit)}</span>`;
  document.getElementById("heroSub").innerHTML =
    `今日实领 <strong>+${fmt(today, 2)} ${esc(unit)}</strong>` +
    (yAmt != null ? ` · 昨日 +${fmt(yAmt, 2)}` : "");
  const splitEl = document.getElementById("heroSplit");
  if (splitEl) {
    splitEl.hidden = !d._all;
    splitEl.innerHTML = d._all ? d._parts.map(p =>
      `<span><i>${esc(displayCcy(p.key))}</i> ${fmt(p.balance, 2)}</span>`).join('<b>·</b>') : "";
  }
  document.getElementById("heroShare").textContent =
    lentTotal > 0 ? `已放贷 ${fmt(pct(lentTotal), 0)}%` : "暂无放贷";

  const usedItems = items.filter(p => p.used);
  const unusedItems = items.filter(p => !p.used);
  const usedTotal = usedItems.reduce((s, p) => s + (Number(p.amount) || 0), 0);
  const unusedTotal = unusedItems.reduce((s, p) => s + (Number(p.amount) || 0), 0);
  const idle = idleCopy(available);
  const lentCount = unusedTotal > 0
    ? `生息中 ${fmt(usedTotal, 2)} · 已提供 ${fmt(unusedTotal, 2)}`
    : `${items.length} 笔`;
  const rows = [
    { name: "放贷中", count: lentCount, amtText: fmt(lentTotal, 2), p: pct(lentTotal), color: "var(--mint)", tip: null },
    { name: "挂单中", count: `${offers.length} 笔`, amtText: fmt(offerTotal, 2), p: pct(offerTotal), color: "var(--sky)", tip: null },
    { name: "闲置", count: idle.count, amtText: idle.amt, p: pct(available), color: "var(--sand)", tip: idle.tip },
  ];
  // One horizontal row of three cells; keep 笔数 / 不足最小挂单 under the amount
  document.getElementById("alloc").innerHTML = rows.map(r => `
    <div class="alloc-row">
      <div class="name">${esc(r.name)}</div>
      <div class="amt" style="color:${r.color}">${esc(r.amtText)}</div>
      <div class="meta"><span>${esc(r.tip || r.count)}</span><span>${fmt(r.p, 1)}%</span></div>
    </div>`).join("");
  document.getElementById("allocBar").innerHTML =
    `<i class="lent" style="width:${pct(usedTotal).toFixed(2)}%"></i>` +
    `<i class="provided" style="width:${pct(unusedTotal).toFixed(2)}%"></i>` +
    `<i class="offer" style="width:${pct(offerTotal).toFixed(2)}%"></i>` +
    `<i class="idle" style="width:${pct(available).toFixed(2)}%"></i>`;

  const histSub = historyLabel(d.earnings.daily, d.earnings.d30, d.earnings.d7);
  const ledger = windowMeta(d.earnings.daily || []);
  const ledgerHint = (() => {
    if (!ledger.rows.length) return "暂无入账记录";
    const first = ledger.rows[0].date;
    const last = ledger.rows[ledger.rows.length - 1].date;
    if (ledger.rows.length === 1) return `${first} · 仅 1 日记录`;
    return `${first} 至 ${last} · ${ledger.rows.length} 日记录`;
  })();
  const tomorrowNet = tomorrow * 0.85;
  const grossApr = lentTotal ? d.lent.apr_pct : 0;
  const netApr = grossApr * 0.85;
  const kpiHtml = [];
  if (items.length) {
    kpiHtml.push(`
    <div class="kpi split">
      <div class="col">
        <div class="lab">预计明日收益</div>
        <div class="num pos">+${fmt(tomorrow, 2)}</div>
      </div>
      <div class="col">
        <div class="lab">实际收益</div>
        <div class="num pos">+${fmt(tomorrowNet, 2)}</div>
        <div class="hint">扣15%后</div>
      </div>
    </div>`);
  } else {
    kpiHtml.push(`
    <div class="kpi">
      <div class="lab">预计明日收益</div>
      <div class="num">–</div>
      <div class="sub">当前无在贷</div>
    </div>`);
  }
  if (lentTotal) {
    kpiHtml.push(`
    <div class="kpi split">
      <div class="col">
        <div class="lab">在贷年化</div>
        <div class="num pos">${fmt(grossApr, 1)}%</div>
      </div>
      <div class="col">
        <div class="lab">实际年化</div>
        <div class="num pos">${fmt(netApr, 1)}%</div>
        <div class="hint">扣15%后</div>
      </div>
    </div>`);
  } else {
    kpiHtml.push(`
    <div class="kpi">
      <div class="lab">在贷年化</div>
      <div class="num">–</div>
      <div class="sub">无在贷</div>
    </div>`);
  }
  kpiHtml.push(`
    <div class="kpi">
      <div class="lab">窗口实领</div>
      <div class="num pos">+${fmt(d.earnings.window_total != null ? d.earnings.window_total : d.earnings.d30, 2)}</div>
      <div class="sub">${esc(histSub)}</div>
    </div>`);
  kpiHtml.push(`
    <div class="kpi split">
      <div class="col">
        <div class="lab">总收益</div>
        <div class="num pos">${ledger.rows.length ? "+" + fmt(ledger.net, 2) : "–"}</div>
      </div>
      <div class="col">
        <div class="lab">账面</div>
        <div class="num pos">${ledger.rows.length ? "+" + fmt(ledger.gross, 2) : "–"}</div>
      </div>
      <div class="range">${esc(ledgerHint)}</div>
    </div>`);
  document.getElementById("kpis").innerHTML = kpiHtml.join("");
  renderMarketCards(d, unit);

  // Interest history + 收益详情
  lastEarnCtx = { d, unit };
  const daily = d.earnings.daily || [];
  const allMeta = windowMeta(daily);
  // 折线图固定展示近 14 日
  const chartMeta = windowMeta(filterDaily(daily, String(CHART_DAYS)));
  // 每日收益表:默认近 7 日;选了日期筛选则展示区间内全部记录
  const filtering = earnFilterActive();
  let lo = earnFilter.from, hi = earnFilter.to;
  if (lo && hi && lo > hi) { const tmp = lo; lo = hi; hi = tmp; }
  const tableRows = filtering
    ? allMeta.rows.filter(r => (!lo || r.date >= lo) && (!hi || r.date <= hi))
    : windowMeta(filterDaily(daily, String(TABLE_DAYS))).rows;
  lastEarnSeries = tableRows.slice().reverse(); // newest first for table/csv
  renderEarnFilter(allMeta.rows, filtering, lo, hi);
  const e = d.earnings || {};
  const netTotal = e.net_total != null ? Number(e.net_total) : allMeta.net;
  const grossTotal = e.gross_total != null ? Number(e.gross_total) : (allMeta.days ? allMeta.gross : (netTotal / 0.85));
  const feeTotal = e.fee_total != null ? Number(e.fee_total) : (grossTotal - netTotal);
  const winDays = e.window_days != null ? Number(e.window_days) : allMeta.days;
  const winApr = e.window_apr_pct != null ? Number(e.window_apr_pct)
    : (lentTotal && winDays ? (netTotal / winDays) * 365 / lentTotal * 100 : 0);
  const feeEst = (e.fee_mode || "").startsWith("estimated") || allMeta.estimated || e.gross_total == null;
  document.getElementById("earnCards").innerHTML = [
    { lab: "实领收益", val: "+" + fmt(allMeta.net, 4), pos: true, tiny: winDays ? `近 ${winDays} 日记录` : "暂无记录" },
    { lab: "账面收益", val: "+" + fmt(allMeta.gross, 4), pos: true, tiny: feeEst ? "由实领反推毛利息" : "账本毛利息" },
    { lab: "服务费", val: fmt(allMeta.fee, 4), tiny: feeEst ? "估算 · 按 15% 平台费" : "账本费用" },
    { lab: "窗口年化", val: winDays && lentTotal ? fmt(winApr, 2) + "%" : "–",
      tiny: winDays && lentTotal ? `按近期实领与当前本金 · ${winDays} 日，非在贷年化` : "本金或天数不足" },
  ].map(c => `
    <div class="earn-card">
      <div class="lab">${esc(c.lab)}</div>
      <div class="val ${c.pos ? "pos" : ""}">${esc(c.val)}</div>
      <div class="tiny">${esc(c.tiny)}</div>
    </div>`).join("");

  const table = document.getElementById("earnTable");
  table.classList.toggle("earn-split", !!d._all);
  const splitKeys = d._all ? earnSplitKeys(allMeta.rows) : [];
  const splitHead = splitKeys.map(k => `<th>${esc(displayCcy(k))}</th>`).join("");
  const splitCells = r => splitKeys.map(k => `<td>${r.parts && r.parts[k] ? "+" + fmt(r.parts[k], 4) : "–"}</td>`).join("");
  const cols = 4 + splitKeys.length;
  if (!allMeta.rows.length) {
    table.innerHTML = '<tr><td class="empty" style="border:0">暂无每日收益</td></tr>';
  } else if (!lastEarnSeries.length) {
    table.innerHTML = '<tr><th>日期</th><th>实领收益</th><th>账面收益</th><th>服务费</th></tr>' +
      `<tr><td class="empty earn-empty" colspan="${cols}">所选日期范围内没有收益记录，换个日期试试，或点「重置」回到近 7 日</td></tr>`;
  } else {
    table.innerHTML = `<tr><th>日期</th><th>${splitKeys.length ? "合计实领" : "实领收益"}</th><th>账面收益</th><th>服务费</th></tr>` +
      lastEarnSeries.map(r => `<tr>
        <td>${esc(r.date)}</td>
        <td>+${fmt(r.net, 4)}${splitKeys.length ? `<div class="earn-sub">${splitKeys.map(k => `<span>${esc(displayCcy(k))} ${r.parts && r.parts[k] ? "+" + fmt(r.parts[k], 4) : "–"}</span>`).join("")}</div>` : ""}</td>
        <td>+${fmt(r.gross, 4)}</td>
        <td>${fmt(r.fee, 4)}${r.fee_estimated ? " ·估" : ""}</td>
      </tr>`).join("");
  }
  document.getElementById("feeNote").textContent = e.fee_note ||
    (feeEst ? "说明：实领来自 Bitfinex 入账；账面/服务费按 15% 平台费估算。预计明日收益是在贷毛利息合计，实际收益为扣15%后的估算，与已入账的今日实领不是同一口径。" :
      "说明：预计明日收益是在贷毛利息合计，实际收益为扣15%后的估算，与已入账的今日实领不是同一口径。");

  const meta = chartMeta;
  const sum = meta.net;
  const list = document.getElementById("dayList");
  const wrap = document.getElementById("chartWrap");
  const title = document.getElementById("chartTitle");
  if (list) { list.hidden = true; list.innerHTML = ""; }
  if (!meta.rows.length) {
    wrap.classList.remove("show");
    if (title) title.hidden = true;
    if (chart) { chart.destroy(); chart = null; }
    document.getElementById("chartHint").textContent = "暂无每日利息历史";
  } else {
    if (title) title.hidden = false;
    wrap.classList.add("show");
    const labels = meta.rows.map(x => x.date.slice(5));
    const values = meta.rows.map(x => x.net);
    const n = values.length;
    const pointR = n <= 4 ? 5 : (n <= 14 ? 4 : 3);
    if (chart) chart.destroy();
    chart = new Chart(document.getElementById("chart"), {
      type: "line",
      data: {
        labels,
        datasets: [{
          label: "每日实领",
          data: values,
          borderColor: "#4ade80",
          backgroundColor: "rgba(74, 222, 128, 0.14)",
          fill: true,
          tension: n < 3 ? 0 : 0.3,
          borderWidth: 2.5,
          pointRadius: pointR,
          pointHoverRadius: pointR + 2,
          pointBackgroundColor: "#4ade80",
          pointBorderColor: "#0a0f0c",
          pointBorderWidth: 2,
          pointHitRadius: 16,
        }],
      },
      options: {
        maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        layout: { padding: { top: 10, right: 10 } },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: "#182119",
            titleColor: "#f2f7f3",
            bodyColor: "#4ade80",
            borderColor: "#2a3a2f",
            borderWidth: 1,
            displayColors: false,
            padding: 10,
            titleFont: { size: 12, weight: "700" },
            bodyFont: { size: 13, weight: "800" },
            callbacks: {
              title: items => {
                const i = items[0] && items[0].dataIndex;
                return (meta.rows[i] && meta.rows[i].date) || "";
              },
              label: ctx => "实领 +" + fmt(ctx.parsed.y, 4),
            },
          },
        },
        scales: {
          x: {
            offset: true,
            ticks: {
              color: "#9bb0a3",
              maxRotation: 0,
              minRotation: 0,
              autoSkip: true,
              maxTicksLimit: n <= 6 ? n : 6,
              font: { size: 11, weight: "700" },
            },
            grid: { display: false },
            border: { color: "#2a3a2f" },
          },
          y: {
            beginAtZero: true,
            grace: "8%",
            ticks: {
              color: "#9bb0a3",
              font: { size: 11, weight: "700" },
              maxTicksLimit: 5,
              callback: v => {
                if (typeof v !== "number" || !Number.isFinite(v)) return "";
                if (Math.abs(v) < 1e-9) return "0";
                return "+" + fmt(v, v < 0.1 ? 3 : 2);
              },
            },
            grid: { color: "#24312a" },
            border: { color: "#2a3a2f" },
          },
        },
      },
    });
    document.getElementById("chartHint").textContent =
      `近 ${CHART_DAYS} 日 · 实领合计 +${fmt(sum, 2)} · ${n} 个交易日`;
  }

}

function renderDetail(d, unit) {
  const items = d.lent.items || [];
  const groups = groupLoans(items);
  const offers = d.offers || [];
  const lentTotal = Number(d.lent.total) || 0;
  const sumEl = document.getElementById("lentSummary");
  if (!groups.length) {
    sumEl.textContent = "放贷中 · 暂无";
  } else {
    sumEl.textContent = `放贷中 · ${items.length} 笔 · 合计 ${fmt(lentTotal, 2)} ${unit}`;
  }
  const tableSum = document.getElementById("lentTableSummary");
  if (tableSum) {
    tableSum.textContent = items.length ? `展开逐笔明细表 · ${items.length} 笔` : "展开逐笔明细表 · 暂无";
  }

  document.getElementById("lentGroups").innerHTML = groups.length ? groups.map(g => {
    const left = daysLeft(g.expires_ms);
    const soon = left && (left === "已到期" || left === "不到 1 天" || /^约 [1-3] 天$/.test(left));
    return `
    <details class="loan-card">
      <summary>
        <div class="loan-head">
          <div>
            <div class="loan-count">${g.count} 笔${g._ccy ? " " + ccyTag(g._ccy) : ""}</div>
            <div class="loan-each">每笔 ${fmt(g.amountEach, 2)} ${esc(g._ccy ? displayCcy(g._ccy) : unit)}</div>
          </div>
          <div class="loan-total">${fmt(g.total, 2)}</div>
        </div>
        <div class="loan-peek">
          <span>在贷年化 <b>${fmt(g.apr_pct, 1)}%</b></span>
          <span>实际年化 <b>${fmt(g.apr_pct * 0.85, 1)}%</b></span>
          <span class="${soon ? "soon" : ""}">到期 ${esc(left || "–")}</span>
        </div>
        <div class="loan-toggle loan-toggle-open">展开交易细节</div>
        <div class="loan-toggle loan-toggle-close">收起交易细节</div>
      </summary>
      <div class="loan-detail">
        <div class="loan-grid">
          <div><span>日息</span><b>${fmt(g.rate_pct, 4)}%</b><i>实领 ${fmt(g.rate_pct * 0.85, 4)}%</i></div>
          <div><span>在贷年化</span><b>${fmt(g.apr_pct, 1)}%</b><i>实际年化 ${fmt(g.apr_pct * 0.85, 1)}%</i></div>
          <div><span>期限</span><b>${g.period} 天</b></div>
          <div><span>状态</span><b>${g.used ? "生息中" : "已提供"}</b></div>
        </div>
        <div class="loan-expire">
          <span>到期 ${esc(ts(g.expires_ms))}</span>
          <strong class="${soon ? "soon" : ""}">${esc(left || "–")}</strong>
        </div>
      </div>
    </details>`;
  }).join("") : '<div class="empty">目前没有放贷中部位</div>';

  document.getElementById("lentTable").innerHTML = table(
    [...(d._all ? ["币种"] : []), "状态", "金额", "日利率", "年化", "天数", "开始", "到期"],
    items.map(p => [
      ...(d._all ? [ccyTag(p._ccy)] : []),
      p.used ? '<span class="tag">生息中</span>' : '<span class="tag mute">已提供</span>',
      fmt(p.amount, 2), fmt(p.rate_pct, 4) + "%", fmt(p.apr_pct, 1) + "%（实际 " + fmt(p.apr_pct * 0.85, 1) + "%）",
      p.period, ts(p.opened_ms), ts(p.expires_ms),
    ]));

  document.getElementById("offerTable").innerHTML = offers.length ? offers.map(o => `
    <div class="offer-card">
      <div class="offer-head">
        <div>
          <div class="loan-count">挂单${o._ccy ? " " + ccyTag(o._ccy) : ""}</div>
          <div class="loan-each">${esc(ts(o.created_ms))}</div>
        </div>
        <div class="offer-amt">${fmt(o.amount, 2)} ${esc(o._ccy ? displayCcy(o._ccy) : unit)}</div>
      </div>
      <div class="offer-grid">
        <div><span>日息</span><b>${fmt(o.rate_pct, 4)}%</b><i>实领 ${fmt(o.rate_pct * 0.85, 4)}%</i></div>
        <div><span>年化</span><b>${fmt(o.apr_pct, 1)}%</b><i>实际 ${fmt(o.apr_pct * 0.85, 1)}%</i></div>
        <div><span>期限</span><b>${o.period} 天</b></div>
        <div><span>状态</span><b>等待成交</b></div>
      </div>
    </div>`).join("") : '<div class="empty">当前没有挂单</div>';
  const offerSum = document.getElementById("offerSummary");
  if (offerSum) {
    if (!offers.length) {
      offerSum.textContent = "挂单等待成交 · 暂无";
    } else {
      const offerTotal = offers.reduce((s, o) => s + (Number(o.amount) || 0), 0);
      offerSum.textContent = `挂单等待成交 · ${offers.length} 笔 · ${fmt(offerTotal, 2)} ${unit}`;
    }
  }
  renderDetailRuns();
}

let ccyChoice = ""; // 用户手动选过的币种;为空时多币种默认「全部」
function render() {
  const sel = document.getElementById("ccy");
  const currencies = orderCcys(Object.keys(payload.currencies || {}));
  const usable = usableCcys();
  const multi = usable.length >= 2;
  const prev = ccyChoice || sel.value;
  sel.innerHTML = (multi ? `<option value="${ALL_KEY}">全部 (${esc(usable.map(displayCcy).join("+"))})</option>` : "") +
    currencies.map(c => `<option value="${esc(c)}">${esc(displayCcy(c))}</option>`).join("");
  if (prev === ALL_KEY && multi) sel.value = ALL_KEY;
  else if (prev && currencies.includes(prev)) sel.value = prev;
  else if (multi) sel.value = ALL_KEY;
  else if (currencies.includes("UST")) sel.value = "UST";
  else if (currencies[0]) sel.value = currencies[0];
  sel.onchange = () => { ccyChoice = sel.value; render(); };

  const ccyKey = sel.value || currencies[0];
  const err = document.getElementById("error");
  let d, unit;
  if (ccyKey === ALL_KEY && multi) {
    d = combineCurrencies(usable);
    unit = ALL_UNIT;
    const failed = currencies.filter(c => payload.currencies[c] && payload.currencies[c].error);
    if (failed.length) {
      err.textContent = failed.map(c => `${displayCcy(c)} 数据读取失败：${payload.currencies[c].error}`).join("；") + "（合计未包含该币种）";
      err.classList.add("show");
    }
  } else {
    d = payload.currencies[ccyKey];
    unit = displayCcy((d && d.currency) || ccyKey || "");
    if (d && d.error) { err.textContent = "此币种数据读取失败：" + d.error; err.classList.add("show"); }
  }

  if (d && !d.error) {
    renderOverview(d, unit);
    renderDetail(d, unit);
  }
  renderStatus();
}

function maybeRefresh() {
  if (Date.now() - lastRefreshAt < 2000) return;
  refresh();
}
refresh();
setInterval(refresh, POLL_MS);
if (ageTimer) clearInterval(ageTimer);
ageTimer = setInterval(() => { if (payload) renderStatus(); }, 1000);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") maybeRefresh();
});
window.addEventListener("focus", maybeRefresh);
(function applyViewQuery() {
  const q = new URLSearchParams(location.search);
  const v = q.get("view");
  if (v === "detail") setView(v);
  if (q.get("expand") === "1") {
    const openFirst = () => {
      const fold = document.getElementById("lentFold");
      if (fold) fold.open = true;
      const card = document.querySelector("details.loan-card");
      if (card) card.open = true;
    };
    openFirst();
    setTimeout(openFirst, 400);
  }
})();
