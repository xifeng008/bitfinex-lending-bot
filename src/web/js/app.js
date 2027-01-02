let chart, payload;
const TABLE_DAYS = 7;
const earnFilter = { from: "", to: "", preset: "7" };
let chartRange = "14";
let chartType = "line"; // "line" | "bar" | "cum"
let posTab = "lent"; // "lent" | "offers"
let posMatFilter = null; // null(=全部) | "7" | "30" | "gt30"
let posSort = { key: "rate", dir: "desc" }; // "rate" | "apr" | "amount" | "days" | "share"
const expandedPosGroups = new Set();
let lastPosCtx = null;
let mobileTab = "overview"; // "overview" | "positions" | "earnings"
try {
  const savedMTab = sessionStorage.getItem("leaf_mtab");
  if (savedMTab === "overview" || savedMTab === "positions" || savedMTab === "earnings") mobileTab = savedMTab;
} catch (_) {}
let privacyMode = false;
let themeMode = "dark";
try {
  privacyMode = localStorage.getItem("leaf_privacy") === "1";
  const savedTheme = localStorage.getItem("leaf_theme");
  if (savedTheme === "light" || savedTheme === "dark") themeMode = savedTheme;
} catch (_) {}

const POLL_MS = 15000;
const STALE_MS = 4 * 60 * 1000;
const TZ_SHANGHAI = "Asia/Shanghai";
let lastRefreshAt = 0;
let lastRenderedMs = 0;
let lastStatusStale = null;
let ageTimer = null;

const fmt = (n, d = 2) => Number(n).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
const ts = ms => ms ? new Date(ms).toLocaleString("zh-CN", { timeZone: TZ_SHANGHAI, hour12: false }) : "–";
const esc = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const displayCcy = c => (c === "UST" ? "USDT" : c);

const MASK = "••••";
const maskAmt = (n, d = 2, prefix = "") => (privacyMode ? MASK : prefix + fmt(n, d));
const maskSigned = (n, d = 2) => (privacyMode ? MASK : "+" + fmt(n, d));
function fmtBalanceHtml(n) {
  if (privacyMode) return MASK;
  const s = fmt(n, 2);
  const dot = s.lastIndexOf(".");
  if (dot < 0) return esc(s);
  return `${esc(s.slice(0, dot))}<span class="dec">${esc(s.slice(dot))}</span>`;
}

function applyTheme() {
  if (themeMode === "light") document.documentElement.setAttribute("data-theme", "light");
  else document.documentElement.removeAttribute("data-theme");
  const meta = document.getElementById("themeMeta");
  if (meta) meta.setAttribute("content", themeMode === "light" ? "#f3f6f9" : "#090b0d");
}
function toggleTheme() {
  themeMode = themeMode === "dark" ? "light" : "dark";
  try { localStorage.setItem("leaf_theme", themeMode); } catch (_) {}
  applyTheme();
  if (lastEarnCtx) renderChart(lastEarnCtx.d, lastEarnCtx.unit);
}
applyTheme();

function syncPrivacyBtn() {
  const btn = document.getElementById("privacyBtn");
  if (btn) btn.setAttribute("aria-pressed", privacyMode ? "true" : "false");
}
function togglePrivacy() {
  privacyMode = !privacyMode;
  try { localStorage.setItem("leaf_privacy", privacyMode ? "1" : "0"); } catch (_) {}
  syncPrivacyBtn();
  if (payload) render(true);
}
syncPrivacyBtn();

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
  return (rows || []).map(r => {
    const net = Number(r.net != null ? r.net : r.amount) || 0;
    let gross = r.gross, fee = r.fee, est = !!r.fee_estimated;
    if (gross == null || fee == null) {
      gross = net / 0.85;
      fee = gross - net;
      est = true;
    }
    const out = { date: r.date, net, gross: Number(gross), fee: Number(fee), fee_estimated: est, amount: net };
    if (r.parts) out.parts = r.parts;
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
let lastEarnCtx = null;

function earnFilterActive() { return !!(earnFilter.from || earnFilter.to); }
function onEarnFilterChange() {
  const f = document.getElementById("earnFrom");
  const t = document.getElementById("earnTo");
  earnFilter.from = (f && f.value) || "";
  earnFilter.to = (t && t.value) || "";
  earnFilter.preset = earnFilterActive() ? "custom" : "7";
  syncPresetButtons();
  if (lastEarnCtx) renderOverview(lastEarnCtx.d, lastEarnCtx.unit);
}
function resetEarnFilter() {
  earnFilter.from = "";
  earnFilter.to = "";
  earnFilter.preset = "7";
  const f = document.getElementById("earnFrom");
  const t = document.getElementById("earnTo");
  if (f) f.value = "";
  if (t) t.value = "";
  syncPresetButtons();
  if (lastEarnCtx) renderOverview(lastEarnCtx.d, lastEarnCtx.unit);
}
function applyEarnPreset(preset) {
  earnFilter.preset = preset;
  const f = document.getElementById("earnFrom");
  const t = document.getElementById("earnTo");
  const allRows = lastEarnCtx ? windowMeta((lastEarnCtx.d.earnings && lastEarnCtx.d.earnings.daily) || []).rows : [];
  if (preset === "7") {
    earnFilter.from = "";
    earnFilter.to = "";
  } else if (preset === "all") {
    earnFilter.from = allRows.length ? allRows[0].date : "";
    earnFilter.to = allRows.length ? allRows[allRows.length - 1].date : "";
  } else if (preset === "30" && allRows.length) {
    const last = allRows[allRows.length - 1].date;
    const end = new Date(last + "T00:00:00Z");
    const start = new Date(end);
    start.setUTCDate(start.getUTCDate() - 29);
    earnFilter.from = start.toISOString().slice(0, 10);
    earnFilter.to = last;
  } else if (preset === "month" && allRows.length) {
    const last = allRows[allRows.length - 1].date;
    earnFilter.from = last.slice(0, 7) + "-01";
    earnFilter.to = last;
  }
  if (f) f.value = earnFilter.from;
  if (t) t.value = earnFilter.to;
  syncPresetButtons();
  if (lastEarnCtx) renderOverview(lastEarnCtx.d, lastEarnCtx.unit);
}
function syncPresetButtons() {
  document.querySelectorAll("#earnPresets .preset-btn").forEach(btn => {
    btn.classList.toggle("on", btn.dataset.preset === earnFilter.preset);
  });
}
function bindStaticControls() {
  for (const id of ["earnFrom", "earnTo"]) {
    const el = document.getElementById(id);
    if (el && !el.dataset.bound) {
      el.dataset.bound = "1";
      el.addEventListener("change", onEarnFilterChange);
      el.addEventListener("input", onEarnFilterChange);
    }
  }
  const presets = document.getElementById("earnPresets");
  if (presets && !presets.dataset.bound) {
    presets.dataset.bound = "1";
    presets.addEventListener("click", e => {
      const btn = e.target.closest(".preset-btn");
      if (btn && btn.dataset.preset) applyEarnPreset(btn.dataset.preset);
    });
  }
  const rangeBox = document.getElementById("chartRangeChips");
  if (rangeBox && !rangeBox.dataset.bound) {
    rangeBox.dataset.bound = "1";
    rangeBox.addEventListener("click", e => {
      const btn = e.target.closest(".chip");
      if (!btn || !btn.dataset.range || btn.dataset.range === chartRange) return;
      chartRange = btn.dataset.range;
      rangeBox.querySelectorAll(".chip").forEach(b => b.classList.toggle("on", b.dataset.range === chartRange));
      if (lastEarnCtx) renderChart(lastEarnCtx.d, lastEarnCtx.unit);
    });
  }
  const typeBox = document.getElementById("chartTypeChips");
  if (typeBox && !typeBox.dataset.bound) {
    typeBox.dataset.bound = "1";
    typeBox.addEventListener("click", e => {
      const btn = e.target.closest(".chip");
      if (!btn || !btn.dataset.type || btn.dataset.type === chartType) return;
      chartType = btn.dataset.type;
      typeBox.querySelectorAll(".chip").forEach(b => b.classList.toggle("on", b.dataset.type === chartType));
      if (lastEarnCtx) renderChart(lastEarnCtx.d, lastEarnCtx.unit);
    });
  }
  const posTabs = document.getElementById("posTabs");
  if (posTabs && !posTabs.dataset.bound) {
    posTabs.dataset.bound = "1";
    posTabs.addEventListener("click", e => {
      const btn = e.target.closest(".chip");
      if (!btn || !btn.dataset.tab || btn.dataset.tab === posTab) return;
      posTab = btn.dataset.tab;
      posTabs.querySelectorAll(".chip").forEach(b => {
        const on = b.dataset.tab === posTab;
        b.classList.toggle("on", on);
        b.setAttribute("aria-selected", on ? "true" : "false");
      });
      if (lastPosCtx) renderPositionCard(lastPosCtx.d, lastPosCtx.unit);
    });
  }
  const matStrip = document.getElementById("maturityStrip");
  if (matStrip && !matStrip.dataset.bound) {
    matStrip.dataset.bound = "1";
    matStrip.addEventListener("click", e => {
      const pill = e.target.closest(".mat-pill");
      const key = pill && pill.dataset.mat;
      if (!key) return;
      // 「全部」是明确的“显示全部”入口:已选时再点仍保持全部;其余卡片保留再次点击取消筛选。
      if (key === "all") posMatFilter = null;
      else posMatFilter = posMatFilter === key ? null : key;
      if (lastPosCtx) renderPositionCard(lastPosCtx.d, lastPosCtx.unit);
    });
  }
  const posFilterBar = document.getElementById("posFilterBar");
  if (posFilterBar && !posFilterBar.dataset.bound) {
    posFilterBar.dataset.bound = "1";
    posFilterBar.addEventListener("click", e => {
      if (e.target.closest(".pos-filter-clear")) {
        posMatFilter = null;
        if (lastPosCtx) renderPositionCard(lastPosCtx.d, lastPosCtx.unit);
      }
    });
  }
  const posTable = document.getElementById("posTable");
  if (posTable && !posTable.dataset.bound) {
    posTable.dataset.bound = "1";
    posTable.addEventListener("click", e => {
      const sortBtn = e.target.closest(".th-sort");
      if (sortBtn && sortBtn.dataset.sort) {
        const key = sortBtn.dataset.sort;
        if (posSort.key === key) posSort.dir = posSort.dir === "desc" ? "asc" : "desc";
        else posSort = { key, dir: key === "days" ? "asc" : "desc" };
        if (lastPosCtx) renderPositionCard(lastPosCtx.d, lastPosCtx.unit);
        return;
      }
      const row = e.target.closest("tr.pos-row");
      if (row && row.dataset.key) {
        const k = row.dataset.key;
        if (expandedPosGroups.has(k)) expandedPosGroups.delete(k);
        else expandedPosGroups.add(k);
        if (lastPosCtx) renderPositionCard(lastPosCtx.d, lastPosCtx.unit);
      }
    });
  }
  const modNav = document.getElementById("modNav");
  if (modNav && !modNav.dataset.bound) {
    modNav.dataset.bound = "1";
    modNav.addEventListener("click", e => {
      const btn = e.target.closest(".mod-tab");
      if (!btn || !btn.dataset.mod || btn.dataset.mod === mobileTab) return;
      setMobileTab(btn.dataset.mod, true);
    });
  }
}
function setMobileTab(mod, scrollTop) {
  mobileTab = mod;
  document.body.setAttribute("data-mtab", mod);
  try { sessionStorage.setItem("leaf_mtab", mod); } catch (_) {}
  document.querySelectorAll("#modNav .mod-tab").forEach(b => {
    const on = b.dataset.mod === mod;
    b.classList.toggle("on", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  });
  if (scrollTop && window.scrollY > 10) window.scrollTo({ top: 0, behavior: "instant" });
  if (mod === "earnings" && lastEarnCtx) {
    requestAnimationFrame(() => renderChart(lastEarnCtx.d, lastEarnCtx.unit));
  }
}
bindStaticControls();
setMobileTab(mobileTab, false);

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

function idleCopy(available) {
  if (available <= 0) return { count: "无余额", amt: maskAmt(0, 2), tip: null };
  if (available < 0.01) return { count: "少量闲置", amt: maskAmt(available, 4), tip: "不足最小挂单" };
  return { count: "可挂出", amt: maskAmt(available, 2), tip: null };
}

async function refresh(fromButton) {
  const err = document.getElementById("error");
  const btn = document.getElementById("refreshBtn");
  if (btn && fromButton) {
    btn.classList.add("busy");
    btn.classList.remove("ok");
    const txt = btn.querySelector(".txt");
    if (txt) txt.textContent = "读取中";
  }
  let nextPayload;
  try {
    nextPayload = await fetchPayload();
    lastRefreshAt = Date.now();
    err.textContent = "";
    err.classList.remove("show");
  } catch (e) {
    document.body.classList.remove("loading");
    err.textContent = "更新失败：" + e.message;
    err.classList.add("show");
    if (btn && fromButton) {
      btn.classList.remove("busy");
      const txt = btn.querySelector(".txt");
      if (txt) txt.textContent = "刷新";
    }
    return;
  }
  const unchanged = !fromButton && payload && nextPayload.generated_ms === lastRenderedMs;
  payload = nextPayload;
  document.body.classList.remove("loading");
  if (unchanged) {
    updateFreshnessOnly();
  } else {
    render(true);
  }
  if (btn && fromButton) {
    btn.classList.remove("busy");
    btn.classList.add("ok");
    const txt = btn.querySelector(".txt");
    if (txt) txt.textContent = "已更新";
    setTimeout(() => {
      btn.classList.remove("ok");
      if (txt) txt.textContent = "刷新";
    }, 1500);
  }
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

function historyLabel(daily, d30, d7) {
  const n = (daily || []).length;
  if (n <= 0) return "暂无利息记录";
  if (n < 7) return `近 ${n} 日记录合计`;
  if (n < 30) return `近 ${n} 日记录 · 近7日 ${maskSigned(d7, 2)}`;
  if (Math.abs(Number(d30) - Number(d7)) < 1e-9) return "近30日与近7日相同";
  return `含近7日 ${maskSigned(d7, 2)}`;
}

function renderFreshness() {
  const updated = formatUpdated(payload && payload.generated_ms);
  const stale = dataIsStale(payload && payload.generated_ms);
  const foot = document.getElementById("updatedFoot");
  if (foot) foot.textContent = stale ? `${updated} · 数据可能已过时` : updated;
  return { updated, stale };
}
function updateFreshnessOnly() {
  updatePositionCountdowns();
  if (!payload) return;
  const { updated, stale } = renderFreshness();
  if (stale !== lastStatusStale) {
    renderStatus();
    return;
  }
  const timeEl = document.getElementById("statusTime");
  if (timeEl) timeEl.textContent = updated;
  const staleEl = document.getElementById("statusStale");
  if (staleEl && stale) {
    staleEl.textContent = `数据可能已过时（已超过 ${Math.max(1, Math.round((Date.now() - payload.generated_ms) / 60000))} 分钟未更新）`;
  }
}
function renderStatus() {
  const el = document.getElementById("statusLine");
  if (!el || !payload) return;
  const { updated, stale } = renderFreshness();
  lastStatusStale = stale;
  const runs = payload.runs || [];
  const staleHtml = stale
    ? `<span class="sep">·</span><span class="stale" id="statusStale">数据可能已过时（已超过 ${Math.max(1, Math.round((Date.now() - payload.generated_ms) / 60000))} 分钟未更新）</span>`
    : "";
  if (!runs.length) {
    el.innerHTML = `<span id="statusTime">${esc(updated)}</span>${staleHtml}`;
    return;
  }
  const latest = runs[0];
  const cls = latest.ok ? "ok" : "bad";
  const label = latest.ok ? "运行正常" : "最近失败";
  const dry = latest.dry_run ? " · 模拟运行" : "";
  el.innerHTML = `<span class="status-badge ${cls}"><span class="status-dot" aria-hidden="true"></span>${label}${dry}</span><span class="sep">·</span><span id="statusTime">${esc(updated)}</span>${staleHtml}`;
}

function renderEarnFilter(rows, filtering, lo, hi) {
  const f = document.getElementById("earnFrom");
  const t = document.getElementById("earnTo");
  const reset = document.getElementById("earnReset");
  const scope = document.getElementById("earnScope");
  const hint = document.getElementById("earnFilterHint");
  bindStaticControls();
  if (rows.length) {
    const minD = rows[0].date, maxD = rows[rows.length - 1].date;
    for (const el of [f, t]) {
      if (!el) continue;
      el.min = minD; el.max = maxD; el.disabled = false;
    }
  } else {
    for (const el of [f, t]) if (el) el.disabled = true;
  }
  if (f && document.activeElement !== f && f.value !== earnFilter.from) f.value = earnFilter.from;
  if (t && document.activeElement !== t && t.value !== earnFilter.to) t.value = earnFilter.to;
  if (reset) reset.hidden = !filtering;
  const n = lastEarnSeries.length;
  const sum = lastEarnSeries.reduce((s, r) => s + r.net, 0);
  if (!filtering) {
    if (scope) scope.textContent = rows.length ? `近 ${Math.min(TABLE_DAYS, rows.length)} 日` : "";
    if (hint) hint.textContent = "";
    return;
  }
  if (scope) scope.textContent = `筛选结果 · ${n} 日`;
  let rangeText;
  if (lo && hi) rangeText = `${lo} 至 ${hi}`;
  else if (lo) rangeText = `${lo} 起`;
  else rangeText = `截至 ${hi}`;
  if (hint) {
    hint.textContent = n
      ? `筛选 ${rangeText} · 共 ${n} 日，实领合计 ${maskSigned(sum, 2)}`
      : `筛选 ${rangeText} · 共 0 日`;
  }
}

function daysLeft(expiresMs) {
  if (!expiresMs) return null;
  return Math.max(0, (Number(expiresMs) - Date.now()) / 86400000);
}
function fmtDaysLeft(d) {
  if (d == null || !isFinite(d)) return "–";
  if (d <= 0) return "已到期";
  // 剩余时间向下取整;微小补偿只用于消除加权平均带来的浮点误差。
  if (d < 1) {
    const totalMinutes = Math.min(1439, Math.floor(d * 1440 + 1e-7));
    if (totalMinutes < 1) return "< 1 分钟";
    const hours = Math.floor(totalMinutes / 60);
    const minutes = totalMinutes % 60;
    if (hours === 0) return `${minutes} 分钟`;
    return minutes === 0 ? `${hours} 小时` : `${hours} 小时 ${minutes} 分钟`;
  }
  const totalHours = Math.floor(d * 24 + 1e-8);
  const days = Math.floor(totalHours / 24);
  const hours = totalHours % 24;
  return hours === 0 ? `${days} 天` : `${days} 天 ${hours} 小时`;
}

// 即使 data.json 没有变化,也按当前时间更新剩余到期文本,不重绘整张表。
let posCountdown = [];
function positionCountdownAttr(items, prefix) {
  const index = posCountdown.length;
  posCountdown.push({ items, prefix: prefix || "" });
  return `data-pos-countdown="${index}"`;
}
function countdownHtml(text) {
  return esc(text).replace(/(\d+) (天|小时|分钟)/g, '<span class="pos-time-unit">$1 $2</span>');
}
function updatePositionCountdowns() {
  if (!posCountdown.length || typeof document.querySelectorAll !== "function") return;
  const now = Date.now();
  document.querySelectorAll("#posTable [data-pos-countdown]").forEach(el => {
    const entry = posCountdown[Number(el.getAttribute("data-pos-countdown"))];
    if (!entry) return;
    let sum = 0, weight = 0;
    for (const p of entry.items) {
      if (!p.expires_ms) continue;
      const dl = Math.max(0, (Number(p.expires_ms) - now) / 86400000);
      const w = Number(p.amount) || 1;
      sum += dl * w;
      weight += w;
    }
    const days = weight > 0 ? sum / weight : null;
    const text = entry.prefix + fmtDaysLeft(days);
    if (el.textContent !== text) el.innerHTML = countdownHtml(text);
  });
}

function fmtShortDate(ms) {
  if (!ms) return "–";
  const d = new Date(ms);
  const parts = d.toLocaleDateString("zh-CN", { timeZone: TZ_SHANGHAI, month: "2-digit", day: "2-digit" }).split("/");
  return parts.length === 2 ? `${parts[0]}-${parts[1]}` : d.toISOString().slice(5, 10);
}

function groupByRate(items) {
  const map = new Map();
  const now = Date.now();
  for (const p of items || []) {
    const rate = Number(p.rate_pct) || 0;
    const ccy = p._ccy || "";
    const key = `${rate.toFixed(4)}|${ccy}`;
    if (!map.has(key)) {
      map.set(key, {
        key, rate: Number(rate.toFixed(4)), ccy, count: 0, amount: 0,
        usedCount: 0, unusedCount: 0, periods: new Set(), ccys: new Set(),
        items: [], daysSum: 0, daysW: 0, minDays: Infinity, maxDays: -Infinity,
      });
    }
    const g = map.get(key);
    const amt = Number(p.amount) || 0;
    g.count += 1;
    g.amount += amt;
    if (p.used) g.usedCount += 1; else g.unusedCount += 1;
    if (p.period != null) g.periods.add(Number(p.period));
    if (ccy) g.ccys.add(ccy);
    const dl = p.expires_ms ? Math.max(0, (Number(p.expires_ms) - now) / 86400000) : null;
    if (dl != null) {
      g.daysSum += dl * (amt || 1);
      g.daysW += (amt || 1);
      if (dl < g.minDays) g.minDays = dl;
      if (dl > g.maxDays) g.maxDays = dl;
    }
    g.items.push({ ...p, _daysLeft: dl });
  }
  return [...map.values()].map(g => {
    g.items.sort((a, b) => (a._daysLeft == null ? 9999 : a._daysLeft) - (b._daysLeft == null ? 9999 : b._daysLeft));
    g.avgDays = g.daysW > 0 ? g.daysSum / g.daysW : null;
    if (!isFinite(g.minDays)) g.minDays = null;
    if (!isFinite(g.maxDays)) g.maxDays = null;
    return g;
  });
}

// 到期分桶:「7 日内」「30 日内」为累计口径,「30 日以上」为剩余 > 30 天(含 60/120 天长单)。
const MATURITY_BUCKETS = [
  { key: "7", lab: "7 日内到期", soon: true },
  { key: "30", lab: "30 日内到期", soon: false },
  { key: "gt30", lab: "30 日以上", soon: false },
];

function maturityDaysLeft(p, now) {
  if (!p || !p.expires_ms) return null;
  return (Number(p.expires_ms) - now) / 86400000;
}

function matchesMaturityFilter(days, key) {
  if (days == null || !isFinite(days)) return false;
  if (key === "gt30") return days > 30;
  if (key === "7") return days <= 7;
  if (key === "30") return days <= 30;
  return false;
}

function maturityFilterLabel(key) {
  return key === "gt30" ? "30 日以上到期" : key + " 日内到期";
}

function computeMaturityBuckets(items, total) {
  const now = Date.now();
  const buckets = MATURITY_BUCKETS.map(b => ({ ...b, amt: 0, count: 0 }));
  for (const p of items || []) {
    const days = maturityDaysLeft(p, now);
    if (days == null) continue;
    const amt = Number(p.amount) || 0;
    for (const b of buckets) {
      if (matchesMaturityFilter(days, b.key)) {
        b.amt += amt;
        b.count += 1;
      }
    }
  }
  return buckets.map(b => ({ ...b, pct: total > 0 ? (b.amt / total) * 100 : 0 }));
}

function renderMaturityStrip(hostId, items, total) {
  const el = document.getElementById(hostId);
  if (!el) return;
  if (!items || !items.length || total <= 0) {
    el.hidden = true;
    el.innerHTML = "";
    return;
  }
  const buckets = computeMaturityBuckets(items, total);
  el.hidden = false;
  const allAmt = (items || []).reduce((s, p) => s + (Number(p.amount) || 0), 0);
  const allActive = posMatFilter == null;
  const allCard = `
    <button type="button" class="mat-pill mat-all${allActive ? " active" : ""}" data-mat="all" aria-pressed="${allActive}" title="点击显示全部在贷仓位">
      <div class="mat-lab">全部</div>
      <div class="mat-amt">${esc(maskAmt(allAmt, 0))}</div>
      <div class="mat-sub">${(items || []).length} 笔 · ${total > 0 ? Math.min(100, (allAmt / total) * 100).toFixed(0) : "0"}%</div>
    </button>`;
  el.innerHTML = buckets.map(b => {
    const isActive = posMatFilter === b.key;
    const cls = `mat-pill${b.soon && b.amt > 0 ? " soon" : ""}${isActive ? " active" : ""}`;
    return `
    <button type="button" class="${cls}" data-mat="${b.key}" aria-pressed="${isActive}" title="点击筛选 ${esc(maturityFilterLabel(b.key))}仓位">
      <div class="mat-lab">${esc(b.lab)}</div>
      <div class="mat-amt">${esc(maskAmt(b.amt, 0))}</div>
      <div class="mat-sub">${b.count} 笔 · ${b.pct.toFixed(0)}%</div>
    </button>`;
  }).join("") + allCard;
}

// ===== 合并视图:「全部 (USDT+USD)」 =====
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

function diffInfo(weighted, frrDaily) {
  if (frrDaily == null || weighted == null) return { text: "–", cls: "", ratio: null };
  const diff = weighted - frrDaily;
  const sign = diff > 0.00005 ? "+" : diff < -0.00005 ? "-" : "";
  const cls = diff > 0.00005 ? "diff-pos" : diff < -0.00005 ? "diff-neg" : "";
  const ratio = frrDaily > 0 ? (weighted / frrDaily) * 100 : null;
  return { text: `${sign}${Math.abs(diff).toFixed(4)} 个百分点`, cls, ratio };
}

function renderFrrCompare(d) {
  rememberDepthScroll();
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
    const di = diffInfo(p.weighted, frrDaily);
    return `<div class="frr-cmp">
      <div class="frr-cmp-h">${ccyTag(p.key)}<span>${esc(name)} FRR</span></div>
      <div class="frr-cmp-rate">${frrDaily != null ? `${frrDaily.toFixed(4)}%<small>/日</small>` : "–"}</div>
      <div class="frr-cmp-apr">年化 <b>${frrDaily != null ? (frrDaily * 365).toFixed(2) + "%" : "–"}</b></div>
      <dl class="frr-cmp-rows">
        <div><dt>在贷加权</dt><dd>${p.weighted != null ? p.weighted.toFixed(4) + "%/日" : "–"}</dd></div>
        <div><dt>相对 FRR</dt><dd class="${di.cls}">${esc(di.text)}</dd></div>
        <div><dt>在贷金额</dt><dd>${esc(maskAmt(p.lent, 2))}</dd></div>
      </dl>
      <div class="frr-depth" data-depth-ccy="${esc(p.key)}"></div>
    </div>`;
  }).join("") + `</div>`;
}

function renderMarketCards(d, unit) {
  const items = (d.lent && d.lent.items) || [];
  const offers = d.offers || [];
  const available = Math.max(0, Number(d.available) || 0);
  const lentTotal = Number(d.lent && d.lent.total) || 0;
  const weighted = lentTotal > 0 ? Number(d.lent.weighted_rate_pct) || 0 : null;

  const frr = d.frr && typeof d.frr === "object" ? d.frr : null;
  const frrDaily = frr && Number(frr.daily_pct) > 0 ? Number(frr.daily_pct) : null;
  const set = (id, html) => { const el = document.getElementById(id); if (el) el.innerHTML = html; };
  renderFrrCompare(d);
  const gaugeEl = document.getElementById("frrGauge");

  if (d._all) {
    set("frrTitle", "牌价 FRR 对比");
    if (gaugeEl) { gaugeEl.hidden = true; gaugeEl.innerHTML = ""; }
  } else {
    set("frrTitle", `${esc(unit)} 牌价 FRR`);
    set("frrRate", frrDaily != null ? `${frrDaily.toFixed(4)}%<small>/日</small>` : "–");
    set("frrApr", frrDaily != null ? `${(frrDaily * 365).toFixed(2)}%` : "–");
    set("frrWeighted", weighted != null ? `${weighted.toFixed(4)}%/日` : "–");
    const di = diffInfo(weighted, frrDaily);
    const diffEl = document.getElementById("frrDiff");
    if (diffEl) {
      diffEl.textContent = di.text;
      diffEl.className = "v" + (di.cls ? " " + di.cls : "");
    }
    if (gaugeEl) {
      if (frrDaily != null && weighted != null && di.ratio != null) {
        const up = weighted >= frrDaily;
        const fillW = Math.max(8, Math.min(98, 55 * (weighted / frrDaily)));
        const relPct = ((weighted - frrDaily) / frrDaily) * 100;
        gaugeEl.hidden = false;
        gaugeEl.innerHTML = `
          <div class="gauge-labels">
            <span>你的加权 vs FRR 基准</span>
            <b>${up ? "跑赢" : "低于"} FRR ${Math.abs(relPct).toFixed(1)}%</b>
          </div>
          <div class="gauge-track" title="竖线为 FRR 基准线">
            <div class="gauge-fill ${up ? "up" : "down"}" style="width:${fillW.toFixed(1)}%"></div>
            <div class="gauge-marker" style="left:55%"></div>
          </div>`;
      } else {
        gaugeEl.hidden = true;
        gaugeEl.innerHTML = "";
      }
    }
  }

  lastPosCtx = { d, unit };
  renderPositionCard(d, unit);
}

// ===== 挂单深度(USDT / USD 公开资金盘卖盘,按 0.001%/日 分档)=====
const DEPTH_CCYS = ["UST", "USD"];
function depthRateLabel(pct) {
  return Number(pct).toFixed(3) + "%";
}
function depthTableHtml(ccy, snap) {
  const head = `<div class="depth-ccy-h">${ccyTag(ccy)}<span>${esc(displayCcy(ccy))} 挂单</span></div>`;
  const rowsAll = snap && Array.isArray(snap.buckets) ? snap.buckets.filter(b => Number(b.rate_pct) <= 0.06) : [];
  if (snap && snap.ok === true && Array.isArray(snap.buckets) && !rowsAll.length) {
    return `<div class="depth-col" data-ccy="${esc(ccy)}">${head}<div class="depth-empty">0.061%/日以下暂无挂单</div></div>`;
  }
  if (!snap || snap.ok !== true || !Array.isArray(snap.buckets) || !snap.buckets.length) {
    return `<div class="depth-col" data-ccy="${esc(ccy)}">${head}<div class="depth-empty">深度暂不可用</div></div>`;
  }
  const rows = rowsAll.slice().sort((a, b) => Number(a.rate_pct) - Number(b.rate_pct));
  const maxAmt = rows.reduce((m, b) => Math.max(m, Number(b.amount) || 0), 0);
  const body = rows.map(b => {
    const amt = Number(b.amount) || 0;
    const w = maxAmt > 0 ? Math.max(2, amt / maxAmt * 100) : 0;
    return `<tr>
      <td class="depth-rate"><i class="depth-bar" style="width:${w.toFixed(1)}%"></i><span>${esc(depthRateLabel(b.rate_pct))}</span></td>
      <td>${esc(fmt(amt, 0))}</td>
      <td>${esc(fmt(Number(b.cumulative) || 0, 0))}</td>
    </tr>`;
  }).join("");
  const total = Number(rows[rows.length - 1].cumulative) || 0;
  return `<div class="depth-col" data-ccy="${esc(ccy)}">${head}
    <div class="depth-scroll" tabindex="0">
      <table class="depth-table">
        <thead><tr><th>利率档</th><th>挂单量</th><th>累计</th></tr></thead>
        <tbody>${body}</tbody>
      </table>
    </div>
    <div class="depth-foot"><span>合计</span><span>${esc(fmt(total, 0))}</span></div>
  </div>`;
}
const depthScrollPositions = {};
function rememberDepthScroll() {
  document.querySelectorAll("#frrCard .depth-col[data-ccy]").forEach(col => {
    const sc = col.querySelector(".depth-scroll");
    if (sc) depthScrollPositions[col.dataset.ccy] = sc.scrollTop;
  });
}
function renderDepth(selected) {
  rememberDepthScroll();
  const fallback = document.getElementById("depthGrid");
  const compare = document.getElementById("frrCompare");
  if (!fallback || !compare) return;
  const depth = payload && payload.funding_depth && typeof payload.funding_depth === "object" ? payload.funding_depth : null;
  const ccys = depth && depth.currencies && typeof depth.currencies === "object" ? depth.currencies : {};
  const sel = document.getElementById("ccy");
  const choice = selected || (sel && sel.value) || ALL_KEY;
  const single = DEPTH_CCYS.includes(choice);
  // 单币种只显示该币种的深度；「全部」显示 USDT 和 USD
  const visible = single ? [choice] : DEPTH_CCYS;
  if (single) {
    const card = document.getElementById("frrCard");
    if (card) card.classList.remove("all-mode");
    if (!compare.hidden) compare.innerHTML = "";
    compare.hidden = true;
  }
  const slots = compare.hidden ? [] : Array.from(compare.querySelectorAll(".frr-depth[data-depth-ccy]"));
  const remaining = [];
  visible.forEach(c => {
    const slot = slots.find(el => el.dataset.depthCcy === c);
    if (slot) slot.innerHTML = depthTableHtml(c, ccys[c]);
    else remaining.push(depthTableHtml(c, ccys[c]));
  });
  fallback.hidden = remaining.length === 0;
  fallback.classList.toggle("single", single);
  fallback.innerHTML = remaining.join("");
  document.querySelectorAll("#frrCard .depth-col[data-ccy]").forEach(col => {
    const sc = col.querySelector(".depth-scroll");
    if (sc && depthScrollPositions[col.dataset.ccy]) sc.scrollTop = depthScrollPositions[col.dataset.ccy];
  });
}

function sortArrow(key) {
  // 内联 SVG 双三角:避免 iOS 把上下箭头字符渲染成蓝色 emoji。未排序两枚灰色;升序上三角 / 降序下三角高亮。
  const state = posSort.key !== key ? "none" : (posSort.dir === "asc" ? "asc" : "desc");
  return `<svg class="sort-ico ${state}" viewBox="0 0 8 12" width="8" height="12" aria-hidden="true" focusable="false"><path class="sort-up" d="M4 0.9 7.3 4.9H0.7Z"/><path class="sort-down" d="M4 11.1 0.7 7.1h6.6Z"/></svg>`;
}

function renderPositionCard(d, unit) {
  posCountdown = [];
  const set = (id, html) => { const el = document.getElementById(id); if (el) el.innerHTML = html; };
  const items = (d.lent && d.lent.items) || [];
  const offers = d.offers || [];
  const lentTotal = Number(d.lent && d.lent.total) || 0;
  const offerTotal = offers.reduce((s, o) => s + (Number(o.amount) || 0), 0);

  set("posTabLentN", String(items.length));
  set("posTabOfferN", String(offers.length));

  const matEl = document.getElementById("maturityStrip");
  const filterEl = document.getElementById("posFilterBar");

  if (posTab === "offers") {
    set("posTitle", "挂单仓位 · 等待成交");
    set("posCount", d._all ? `${offers.length} 笔 · ${d._keys.map(displayCcy).join("+")}` : `${offers.length} 笔`);
    if (matEl) { matEl.hidden = true; matEl.innerHTML = ""; }
    if (filterEl) { filterEl.hidden = true; filterEl.innerHTML = ""; }
    const sortedOffers = offers.slice().sort((a, b) => (Number(b.rate_pct) || 0) - (Number(a.rate_pct) || 0));
    const head = '<thead><tr><th>日利率</th><th>年化 / 实际</th><th>金额</th><th>天期</th><th>状态</th></tr></thead>';
    const body = sortedOffers.length ? sortedOffers.map(o => {
      const rate = Number(o.rate_pct) || 0;
      const grossApr = rate * 365;
      const netApr = grossApr * 0.85;
      const amt = Number(o.amount) || 0;
      const period = o.period != null ? `${o.period} 天` : "–";
      const tag = d._all && o._ccy ? ccyTag(o._ccy) : "";
      const created = o.created_ms ? fmtShortDate(o.created_ms) : "挂单中";
      return `<tr>
        <td class="rate"><span class="pos-rate-cell"><span>${rate.toFixed(4)}%</span>${tag}</span></td>
        <td><div>${grossApr.toFixed(2)}%</div><div class="pos-sub pos-net-apr">实 ${netApr.toFixed(2)}%</div></td>
        <td>${esc(maskAmt(amt, 2))}</td>
        <td>${esc(period)}</td>
        <td><span class="pos-st unused">${esc(created)}</span></td>
      </tr>`;
    }).join("") : '<tr><td class="pos-empty" colspan="5">当前无挂单</td></tr>';
    set("posTable", head + `<tbody>${body}</tbody>`);
    set("posFootLabel", "挂单合计");
    set("posTotal", `${maskAmt(offerTotal, 2)} ${esc(unit)}`);
    return;
  }

  set("posTitle", "在贷仓位 · 按利率");
  const sumAmt = items.reduce((s, p) => s + (Number(p.amount) || 0), 0);
  const base = sumAmt > 0 ? sumAmt : lentTotal;
  set("posCount", d._all ? `${items.length} 笔 · ${d._keys.map(displayCcy).join("+")}` : `${items.length} 笔`);
  renderMaturityStrip("maturityStrip", items, base);

  const now = Date.now();
  const activeItems = posMatFilter != null
    ? items.filter(p => matchesMaturityFilter(maturityDaysLeft(p, now), posMatFilter))
    : items;
  const activeTotal = activeItems.reduce((s, p) => s + (Number(p.amount) || 0), 0);

  if (filterEl) {
    if (posMatFilter != null) {
      filterEl.hidden = false;
      filterEl.innerHTML = `<span>已筛选：${esc(maturityFilterLabel(posMatFilter))}（${activeItems.length} 笔 · ${esc(maskAmt(activeTotal, 2))} ${esc(unit)}）</span><button type="button" class="pos-filter-clear">清除筛选</button>`;
    } else {
      filterEl.hidden = true;
      filterEl.innerHTML = "";
    }
  }

  const groups = groupByRate(activeItems);
  const dir = posSort.dir === "asc" ? 1 : -1;
  groups.sort((a, b) => {
    // 「占比」= 该组金额 / 当前展示口径的合计,与金额同序。
    if (posSort.key === "amount" || posSort.key === "share") return (a.amount - b.amount) * dir || (b.rate - a.rate);
    if (posSort.key === "days") {
      const da = a.avgDays == null ? 9999 : a.avgDays;
      const db = b.avgDays == null ? 9999 : b.avgDays;
      return (da - db) * dir || (b.rate - a.rate);
    }
    // 「年化 / 实际」= 日利率 × 365(实际 = 年化 × 0.85),与日利率同序。
    return (a.rate - b.rate) * dir || (b.amount - a.amount);
  });

  const sortTh = (key, label) => {
    const on = posSort.key === key;
    const aria = on ? (posSort.dir === "desc" ? "descending" : "ascending") : "none";
    return `<th aria-sort="${aria}"><button type="button" class="th-sort${on ? " on" : ""}" data-sort="${key}" title="点击按${label}排序">${label}${sortArrow(key)}</button></th>`;
  };
  const head = `<thead><tr>
    ${sortTh("rate", "日利率")}
    ${sortTh("apr", "年化 / 实际")}
    <th>笔数</th>
    ${sortTh("amount", "金额")}
    ${sortTh("days", "剩余到期")}
    ${sortTh("share", "占比")}
  </tr></thead>`;

  const chevSvg = '<svg class="pos-chev" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4l4 4-4 4"/></svg>';

  const body = groups.length ? groups.map(g => {
    const share = base > 0 ? g.amount / base * 100 : 0;
    const grossApr = g.rate * 365;
    const netApr = grossApr * 0.85;
    const periods = [...g.periods].sort((a, b) => a - b).join("/") + " 天";
    const tag = d._all && g.ccy ? ccyTag(g.ccy) : "";
    const isOpen = expandedPosGroups.has(g.key);
    const expDays = g.avgDays;
    const expCls = g.minDays != null && g.minDays <= 3 ? " soon" : (expDays != null && expDays <= 7 ? " mid" : "");
    const expLabel = fmtDaysLeft(expDays);
    const rowUnit = g.ccy ? displayCcy(g.ccy) : unit;

    let detailHtml = "";
    if (isOpen) {
      const avgLoan = g.count ? g.amount / g.count : 0;
      const maxShow = 40;
      const shown = g.items.slice(0, maxShow);
      const more = g.items.length - shown.length;
      const loanRows = shown.map(p => {
        const stCls = p.used ? "used" : "unused";
        const stTxt = p.used ? "生息中" : "已提供";
        const pDays = p._daysLeft;
        const pSoon = pDays != null && pDays <= 3 ? " soon" : "";
        const expPrefix = p.expires_ms ? `${fmtShortDate(p.expires_ms)} · ` : "";
        const expText = p.expires_ms ? expPrefix + fmtDaysLeft(pDays) : "–";
        const expAttr = p.expires_ms ? " " + positionCountdownAttr([p], expPrefix) : "";
        return `<div class="pos-loan-item">
          <div class="pos-loan-l">
            <span class="pos-loan-amt">${esc(maskAmt(p.amount, 2))} ${esc(rowUnit)}</span>
            <span class="pos-st ${stCls}">${stTxt}</span>
          </div>
          <div class="pos-loan-r">
            <span>${p.period != null ? `${p.period}天` : ""}</span>
            <span class="${pSoon}"${expAttr}>${countdownHtml(expText)}</span>
          </div>
        </div>`;
      }).join("");
      detailHtml = `<tr class="pos-detail-row"><td colspan="6">
        <div class="pos-detail-box">
          <div class="pos-detail-meta">
            <span>每笔均额 <strong>${esc(maskAmt(avgLoan, 2))} ${esc(rowUnit)}</strong></span>
            <span>生息中 <strong>${g.usedCount}</strong> 笔${g.unusedCount ? ` · 已提供 <strong>${g.unusedCount}</strong> 笔` : ""}</span>
            <span>原天期 <strong>${esc(periods)}</strong></span>
          </div>
          <div class="pos-detail-list">${loanRows}</div>
          ${more > 0 ? `<div class="pos-detail-more">仅展示最近到期的 ${maxShow} 笔，其余 ${more} 笔已折叠</div>` : ""}
        </div>
      </td></tr>`;
    }

    return `<tr class="pos-row${isOpen ? " open" : ""}" data-key="${esc(g.key)}" title="点击展开或收起交易细节">
      <td class="rate"><span class="pos-rate-cell">${chevSvg}<span>${g.rate.toFixed(4)}%</span>${tag}</span></td>
      <td><div>${grossApr.toFixed(2)}%</div><div class="pos-sub pos-net-apr">实 ${netApr.toFixed(2)}%</div></td>
      <td>${g.count}</td>
      <td>${esc(maskAmt(g.amount, 2))}</td>
      <td><div class="pos-exp${expCls}" ${positionCountdownAttr(g.items, "")}>${countdownHtml(expLabel)}</div><div class="pos-sub">${esc(periods)}</div></td>
      <td class="pos-share-cell"><div class="pos-share-val">${share.toFixed(1)}%</div><div class="sharebar"><i style="width:${Math.max(0, Math.min(100, share)).toFixed(1)}%"></i></div></td>
    </tr>${detailHtml}`;
  }).join("") : `<tr><td class="pos-empty" colspan="6">${posMatFilter != null ? (posMatFilter === "gt30" ? "暂无 30 日以上到期仓位" : `近 ${posMatFilter} 日内暂无到期仓位`) : "当前无在贷"}</td></tr>`;

  set("posTable", head + `<tbody>${body}</tbody>`);
  set("posFootLabel", posMatFilter != null ? `筛选合计（${activeItems.length} 笔）` : "在贷合计");
  set("posTotal", `${maskAmt(posMatFilter != null ? activeTotal : (lentTotal || sumAmt), 2)} ${esc(unit)}`);
}

function movingAvg(arr, win) {
  return arr.map((_, i) => {
    const start = Math.max(0, i - win + 1);
    let s = 0;
    for (let j = start; j <= i; j++) s += arr[j];
    return s / (i - start + 1);
  });
}

function renderChart(d, unit) {
  const daily = (d.earnings && d.earnings.daily) || [];
  const meta = windowMeta(filterDaily(daily, chartRange));
  const sum = meta.net;
  const wrap = document.getElementById("chartWrap");
  const head = document.getElementById("chartHead");
  const titleEl = document.getElementById("chartTitle");
  if (!meta.rows.length) {
    wrap.classList.remove("show");
    if (head) head.hidden = true;
    if (chart) { chart.destroy(); chart = null; }
    document.getElementById("chartHint").textContent = "暂无每日利息历史";
    return;
  }
  if (head) head.hidden = false;
  if (titleEl) {
    titleEl.textContent = chartType === "cum" ? "累计实领成长" : "每日实领趋势";
  }
  wrap.classList.add("show");

  const cs = getComputedStyle(document.documentElement);
  const gridColor = cs.getPropertyValue("--chart-grid").trim() || "rgba(255,255,255,0.06)";
  const tickColor = cs.getPropertyValue("--chart-tick").trim() || "#8492a0";
  const tooltipBg = cs.getPropertyValue("--tooltip-bg").trim() || "#171d23";
  const isLight = themeMode === "light";

  const canvas = document.getElementById("chart");
  const ctx2d = canvas.getContext("2d");
  const labels = meta.rows.map(x => x.date.slice(5));
  const nets = meta.rows.map(x => x.net);
  const n = meta.rows.length;
  const splitKeys = d._all ? earnSplitKeys(meta.rows) : [];
  const isStackedBar = chartType === "bar" && d._all && splitKeys.length >= 2;

  let datasets;
  let actualType = chartType === "bar" ? "bar" : "line";

  if (chartType === "cum") {
    let acc = 0;
    const cumVals = nets.map(v => (acc += v));
    const grad = ctx2d.createLinearGradient(0, 0, 0, wrap.clientHeight || 260);
    grad.addColorStop(0, isLight ? "rgba(5, 150, 105, 0.24)" : "rgba(16, 185, 129, 0.30)");
    grad.addColorStop(1, "rgba(16, 185, 129, 0.0)");
    datasets = [{
      label: "累计实领",
      data: cumVals,
      borderColor: isLight ? "#059669" : "#34d399",
      backgroundColor: grad,
      fill: true,
      tension: 0.25,
      borderWidth: 2.4,
      pointRadius: n <= 14 ? 3 : 1.8,
      pointHoverRadius: 5.5,
      pointBackgroundColor: isLight ? "#059669" : "#34d399",
      pointBorderColor: isLight ? "#ffffff" : "#090b0d",
      pointBorderWidth: 2,
    }];
  } else if (isStackedBar) {
    const palette = {
      UST: { bg: isLight ? "rgba(5, 150, 105, 0.85)" : "rgba(16, 185, 129, 0.85)", hover: "#34d399" },
      USD: { bg: isLight ? "rgba(2, 132, 199, 0.82)" : "rgba(56, 189, 248, 0.82)", hover: "#38bdf8" },
    };
    datasets = splitKeys.map((k, idx) => {
      const c = palette[k] || { bg: idx % 2 ? "rgba(245, 158, 11, 0.8)" : "rgba(16, 185, 129, 0.8)", hover: "#10b981" };
      return {
        label: displayCcy(k),
        data: meta.rows.map(r => (r.parts && Number(r.parts[k])) || 0),
        backgroundColor: c.bg,
        hoverBackgroundColor: c.hover,
        borderRadius: 4,
        maxBarThickness: 28,
        stack: "earn",
      };
    });
  } else if (chartType === "bar") {
    const grad = ctx2d.createLinearGradient(0, 0, 0, wrap.clientHeight || 260);
    grad.addColorStop(0, isLight ? "rgba(5, 150, 105, 0.9)" : "rgba(52, 211, 153, 0.9)");
    grad.addColorStop(1, isLight ? "rgba(16, 185, 129, 0.4)" : "rgba(16, 185, 129, 0.3)");
    datasets = [{
      label: "每日实领",
      data: nets,
      backgroundColor: grad,
      hoverBackgroundColor: "#34d399",
      borderRadius: 5,
      maxBarThickness: 28,
    }];
  } else {
    const grad = ctx2d.createLinearGradient(0, 0, 0, wrap.clientHeight || 260);
    grad.addColorStop(0, isLight ? "rgba(5, 150, 105, 0.22)" : "rgba(16, 185, 129, 0.28)");
    grad.addColorStop(0.75, "rgba(16, 185, 129, 0.04)");
    grad.addColorStop(1, "rgba(16, 185, 129, 0.00)");
    const pointR = n <= 4 ? 4.5 : (n <= 16 ? 3.5 : 2.2);
    datasets = [{
      label: "每日实领",
      data: nets,
      borderColor: isLight ? "#059669" : "#34d399",
      backgroundColor: grad,
      fill: true,
      tension: n < 3 ? 0 : 0.3,
      borderWidth: 2.3,
      pointRadius: pointR,
      pointHoverRadius: pointR + 2.5,
      pointBackgroundColor: isLight ? "#059669" : "#34d399",
      pointBorderColor: isLight ? "#ffffff" : "#090b0d",
      pointBorderWidth: 2,
      pointHitRadius: 16,
    }];
    if (n >= 5) {
      datasets.push({
        label: "7日均线",
        data: movingAvg(nets, 7),
        borderColor: isLight ? "rgba(2, 132, 199, 0.8)" : "rgba(56, 189, 248, 0.78)",
        backgroundColor: "transparent",
        fill: false,
        tension: 0.35,
        borderWidth: 1.6,
        borderDash: [4, 4],
        pointRadius: 0,
        pointHoverRadius: 3.5,
      });
    }
  }

  if (chart) chart.destroy();
  chart = new Chart(canvas, {
    type: actualType,
    data: { labels, datasets },
    options: {
      maintainAspectRatio: false,
      animation: { duration: 260 },
      interaction: { mode: "index", intersect: false },
      layout: { padding: { top: 8, right: 8 } },
      plugins: {
        legend: {
          display: isStackedBar || (chartType === "line" && n >= 5),
          position: "top",
          align: "end",
          labels: { color: tickColor, boxWidth: 10, boxHeight: 10, usePointStyle: true, pointStyle: "circle", font: { size: 11, weight: "600" } },
        },
        tooltip: {
          backgroundColor: tooltipBg,
          titleColor: "#f3f6f9",
          bodyColor: "#34d399",
          footerColor: "#94a3b8",
          borderColor: "rgba(255, 255, 255, 0.14)",
          borderWidth: 1,
          displayColors: isStackedBar || (chartType === "line" && n >= 5),
          padding: 10,
          cornerRadius: 10,
          titleFont: { size: 12, weight: "700" },
          bodyFont: { size: 12.5, weight: "700" },
          footerFont: { size: 11, weight: "500" },
          callbacks: {
            title: items => {
              const i = items[0] && items[0].dataIndex;
              return (meta.rows[i] && meta.rows[i].date) || "";
            },
            label: ctx => {
              if (privacyMode) return `${ctx.dataset.label} ${MASK}`;
              return `${ctx.dataset.label} +${fmt(ctx.parsed.y, 4)} ${unit}`;
            },
            afterBody: items => {
              if (chartType === "cum" || isStackedBar) return [];
              const i = items[0] && items[0].dataIndex;
              const row = meta.rows[i];
              if (!row || !d._all || !row.parts || splitKeys.length < 2) return [];
              return splitKeys.map(k => `  ${displayCcy(k)}: ${privacyMode ? MASK : "+" + fmt(row.parts[k] || 0, 4)}`);
            },
            footer: items => {
              if (chartType === "cum" || privacyMode) return "";
              const i = items[0] && items[0].dataIndex;
              const row = meta.rows[i];
              if (!row) return "";
              return `账面 +${fmt(row.gross, 4)} · 服务费 ${fmt(row.fee, 4)}${row.fee_estimated ? " (估)" : ""}`;
            },
          },
        },
      },
      scales: {
        x: {
          stacked: isStackedBar,
          offset: true,
          ticks: { color: tickColor, maxRotation: 0, minRotation: 0, autoSkip: true, maxTicksLimit: n <= 7 ? n : 7, font: { size: 11, weight: "600" } },
          grid: { display: false },
          border: { color: gridColor },
        },
        y: {
          stacked: isStackedBar,
          beginAtZero: true,
          grace: "8%",
          ticks: {
            color: tickColor,
            font: { size: 11, weight: "600" },
            maxTicksLimit: 5,
            callback: v => {
              if (privacyMode) return "••";
              if (typeof v !== "number" || !Number.isFinite(v)) return "";
              if (Math.abs(v) < 1e-9) return "0";
              return "+" + fmt(v, v < 0.1 ? 3 : 2);
            },
          },
          grid: { color: gridColor },
          border: { display: false },
        },
      },
    },
  });
  const rangeLabel = chartRange === "all" ? "全部记录" : `近 ${chartRange} 日`;
  const avg = n ? sum / n : 0;
  document.getElementById("chartHint").textContent =
    `${rangeLabel} · 实领合计 ${maskSigned(sum, 2)} ${unit} · 日均 ${maskSigned(avg, 2)} · ${n} 个入账日`;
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

  let deltaBadge = "";
  if (yAmt != null && yAmt > 0 && today > 0 && !privacyMode) {
    const chg = ((today - yAmt) / yAmt) * 100;
    if (Math.abs(chg) >= 0.1) {
      deltaBadge = `<span class="delta-pill ${chg >= 0 ? "up" : "down"}">${chg >= 0 ? "▲" : "▼"} ${Math.abs(chg).toFixed(1)}%</span>`;
    }
  }

  document.getElementById("heroCcy").textContent = d._all ? d._keys.map(displayCcy).join(" + ") : unit;
  document.getElementById("heroTotal").innerHTML =
    `${fmtBalanceHtml(balance)}<span class="balance-unit" id="heroUnit">${esc(unit)}</span>`;
  document.getElementById("heroSub").innerHTML =
    `今日实领 <strong>${esc(maskSigned(today, 2))} ${esc(unit)}</strong>` +
    (yAmt != null ? ` <span>· 昨日 ${esc(maskSigned(yAmt, 2))}</span>${deltaBadge}` : "");
  const splitEl = document.getElementById("heroSplit");
  if (splitEl) {
    splitEl.hidden = !d._all;
    splitEl.innerHTML = d._all ? d._parts.map(p =>
      `<span><i>${esc(displayCcy(p.key))}</i> ${esc(maskAmt(p.balance, 2))}</span>`).join("<b>·</b>") : "";
  }
  document.getElementById("heroShare").textContent =
    lentTotal > 0 ? `已放贷 ${fmt(pct(lentTotal), 0)}%` : "暂无放贷";

  const usedItems = items.filter(p => p.used);
  const unusedItems = items.filter(p => !p.used);
  const usedTotal = usedItems.reduce((s, p) => s + (Number(p.amount) || 0), 0);
  const unusedTotal = unusedItems.reduce((s, p) => s + (Number(p.amount) || 0), 0);
  const idle = idleCopy(available);
  const lentLines = unusedTotal > 0
    ? [`生息中 ${maskAmt(usedTotal, 2)}`, `已提供 ${maskAmt(unusedTotal, 2)}`]
    : [`${items.length} 笔`];
  const rows = [
    { name: "放贷中", lines: lentLines, amtText: maskAmt(lentTotal, 2), p: pct(lentTotal), color: "var(--mint-bright)" },
    { name: "挂单中", lines: [`${offers.length} 笔`], amtText: maskAmt(offerTotal, 2), p: pct(offerTotal), color: "var(--sky)" },
    { name: "闲置", lines: [idle.tip || idle.count], amtText: idle.amt, p: pct(available), color: "var(--sand)" },
  ];
  document.getElementById("alloc").innerHTML = rows.map(r => `
    <div class="alloc-row">
      <div class="name"><span class="alloc-dot" style="background:${r.color}"></span>${esc(r.name)}</div>
      <div class="amt" style="color:${r.color}">${esc(r.amtText)}</div>
      <div class="meta">${r.lines.map(line => `<span class="meta-line">${esc(line)}</span>`).join("")}<span class="meta-pct">${fmt(r.p, 1)}%</span></div>
    </div>`).join("");
  document.getElementById("allocBar").innerHTML =
    `<i class="lent" title="生息中 ${fmt(pct(usedTotal), 1)}%" style="width:${pct(usedTotal).toFixed(2)}%"></i>` +
    `<i class="provided" title="已提供 ${fmt(pct(unusedTotal), 1)}%" style="width:${pct(unusedTotal).toFixed(2)}%"></i>` +
    `<i class="offer" title="挂单中 ${fmt(pct(offerTotal), 1)}%" style="width:${pct(offerTotal).toFixed(2)}%"></i>` +
    `<i class="idle" title="闲置 ${fmt(pct(available), 1)}%" style="width:${pct(available).toFixed(2)}%"></i>`;
  const legendEl = document.getElementById("allocLegend");
  if (legendEl) {
    if (unusedTotal > 0) {
      legendEl.hidden = false;
      legendEl.innerHTML =
        `<span><i style="background:var(--mint)"></i>生息中 ${fmt(pct(usedTotal), 1)}%</span>` +
        `<span><i style="background:#14b8a6;opacity:.72"></i>已提供 ${fmt(pct(unusedTotal), 1)}%</span>`;
    } else {
      legendEl.hidden = true;
      legendEl.innerHTML = "";
    }
  }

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
        <div class="num soft">${esc(maskSigned(tomorrow, 2))}</div>
        <div class="hint">账面毛息</div>
      </div>
      <div class="col">
        <div class="lab">实际收益</div>
        <div class="num pos">${esc(maskSigned(tomorrowNet, 2))}</div>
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
        <div class="num soft">${fmt(grossApr, 1)}%</div>
        <div class="hint">加权毛利率</div>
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
      <div class="num pos">${esc(maskSigned(d.earnings.window_total != null ? d.earnings.window_total : d.earnings.d30, 2))}</div>
      <div class="sub">${esc(histSub)}</div>
    </div>`);
  kpiHtml.push(`
    <div class="kpi split">
      <div class="col">
        <div class="lab">总收益</div>
        <div class="num pos">${ledger.rows.length ? esc(maskSigned(ledger.net, 2)) : "–"}</div>
      </div>
      <div class="col">
        <div class="lab">账面</div>
        <div class="num soft">${ledger.rows.length ? esc(maskSigned(ledger.gross, 2)) : "–"}</div>
      </div>
      <div class="range">${esc(ledgerHint)}</div>
    </div>`);
  document.getElementById("kpis").innerHTML = kpiHtml.join("");
  renderMarketCards(d, unit);

  lastEarnCtx = { d, unit };
  const daily = d.earnings.daily || [];
  const allMeta = windowMeta(daily);
  const filtering = earnFilterActive();
  let lo = earnFilter.from, hi = earnFilter.to;
  if (lo && hi && lo > hi) { const tmp = lo; lo = hi; hi = tmp; }
  const tableRows = filtering
    ? allMeta.rows.filter(r => (!lo || r.date >= lo) && (!hi || r.date <= hi))
    : windowMeta(filterDaily(daily, String(TABLE_DAYS))).rows;
  lastEarnSeries = tableRows.slice().reverse();
  renderEarnFilter(allMeta.rows, filtering, lo, hi);

  const e = d.earnings || {};
  const netTotal = e.net_total != null ? Number(e.net_total) : allMeta.net;
  const winDays = e.window_days != null ? Number(e.window_days) : allMeta.days;
  const winApr = e.window_apr_pct != null ? Number(e.window_apr_pct)
    : (lentTotal && winDays ? (netTotal / winDays) * 365 / lentTotal * 100 : 0);
  const feeEst = (e.fee_mode || "").startsWith("estimated") || allMeta.estimated || e.gross_total == null;
  const badgeEl = document.getElementById("earnWindowBadge");
  if (badgeEl) {
    badgeEl.textContent = allMeta.rows.length
      ? `${allMeta.rows[0].date} 至 ${allMeta.rows[allMeta.rows.length - 1].date}`
      : "";
  }
  document.getElementById("earnCards").innerHTML = [
    { lab: "实领收益", val: maskSigned(allMeta.net, 4), pos: true, tiny: winDays ? `近 ${winDays} 日记录` : "暂无记录" },
    { lab: "账面收益", val: maskSigned(allMeta.gross, 4), pos: true, tiny: feeEst ? "由实领反推毛利息" : "账本毛利息" },
    { lab: "服务费", val: maskAmt(allMeta.fee, 4), pos: false, tiny: feeEst ? "估算 · 15% 平台费" : "账本费用" },
    { lab: "窗口年化", val: winDays && lentTotal ? fmt(winApr, 2) + "%" : "–", pos: false,
      tiny: winDays && lentTotal ? `近 ${winDays} 日实领 / 当前在贷` : "本金或天数不足" },
  ].map(c => `
    <div class="earn-card">
      <div class="lab">${esc(c.lab)}</div>
      <div class="val ${c.pos ? "pos" : ""}">${esc(c.val)}</div>
      <div class="tiny">${esc(c.tiny)}</div>
    </div>`).join("");

  const insEl = document.getElementById("earnInsights");
  if (insEl) {
    if (allMeta.rows.length || tomorrowNet > 0) {
      const avgAll = allMeta.rows.length ? allMeta.net / allMeta.rows.length : 0;
      const d7Rows = windowMeta(filterDaily(daily, "7")).rows;
      const avg7 = d7Rows.length ? d7Rows.reduce((s, r) => s + r.net, 0) / d7Rows.length : 0;
      let best = null;
      for (const r of allMeta.rows) if (!best || r.net > best.net) best = r;
      const estMonth = tomorrowNet * 30;
      const estYear = tomorrowNet * 365;
      insEl.hidden = false;
      insEl.innerHTML = `
        <div class="ins-item">
          <div class="ins-k">日均实领</div>
          <div class="ins-v pos">${allMeta.rows.length ? esc(maskSigned(avgAll, 2)) : "–"}</div>
          <div class="ins-s">${d7Rows.length ? `近7日均 ${esc(maskSigned(avg7, 2))}` : "暂无"}</div>
        </div>
        <div class="ins-item">
          <div class="ins-k">单日最高</div>
          <div class="ins-v">${best ? esc(maskSigned(best.net, 2)) : "–"}</div>
          <div class="ins-s">${best ? esc(best.date.slice(5)) : "暂无"}</div>
        </div>
        <div class="ins-item">
          <div class="ins-k">预估月实领</div>
          <div class="ins-v pos">${tomorrowNet > 0 ? esc(maskSigned(estMonth, 2)) : "–"}</div>
          <div class="ins-s">按当前在贷 × 30日</div>
        </div>
        <div class="ins-item">
          <div class="ins-k">预估年实领</div>
          <div class="ins-v">${tomorrowNet > 0 ? esc(maskSigned(estYear, 2)) : "–"}</div>
          <div class="ins-s">按当前在贷 × 365日</div>
        </div>`;
    } else {
      insEl.hidden = true;
      insEl.innerHTML = "";
    }
  }

  const tableEl = document.getElementById("earnTable");
  tableEl.classList.toggle("earn-split", !!d._all);
  const splitKeys = d._all ? earnSplitKeys(allMeta.rows) : [];
  if (!allMeta.rows.length) {
    tableEl.innerHTML = '<tbody><tr><td class="empty" style="border:0">暂无每日收益</td></tr></tbody>';
  } else if (!lastEarnSeries.length) {
    tableEl.innerHTML = '<thead><tr><th>日期</th><th>实领收益</th><th>账面收益</th><th>服务费</th></tr></thead>' +
      '<tbody><tr><td class="empty earn-empty" colspan="4">所选日期范围内没有收益记录，换个日期试试，或点「重置」回到近 7 日</td></tr></tbody>';
  } else {
    tableEl.innerHTML = `<thead><tr><th>日期</th><th>${splitKeys.length ? "合计实领" : "实领收益"}</th><th>账面收益</th><th>服务费</th></tr></thead><tbody>` +
      lastEarnSeries.map(r => `<tr>
        <td>${esc(r.date)}</td>
        <td class="earn-net">${esc(maskSigned(r.net, 4))}${splitKeys.length ? `<div class="earn-sub">${splitKeys.map(k => `<span>${esc(displayCcy(k))} ${r.parts && r.parts[k] ? esc(maskSigned(r.parts[k], 4)) : "–"}</span>`).join("")}</div>` : ""}</td>
        <td>${esc(maskSigned(r.gross, 4))}</td>
        <td>${esc(maskAmt(r.fee, 4))}${r.fee_estimated ? " ·估" : ""}</td>
      </tr>`).join("") + "</tbody>";
  }
  document.getElementById("feeNote").textContent = e.fee_note ||
    (feeEst ? "说明：实领来自 Bitfinex 入账；账面/服务费按 15% 平台费估算。预计明日收益是在贷毛利息合计，实际收益为扣15%后的估算，与已入账的今日实领不是同一口径。" :
      "说明：预计明日收益是在贷毛利息合计，实际收益为扣15%后的估算，与已入账的今日实领不是同一口径。");

  renderChart(d, unit);
}

let ccyChoice = "";
function renderCurrencyControls(currencies, usable, multi, selected) {
  const sel = document.getElementById("ccy");
  const pills = document.getElementById("ccyPills");
  const options = [];
  if (multi) options.push({ value: ALL_KEY, label: `全部 (${usable.map(displayCcy).join("+")})`, short: "全部" });
  for (const c of currencies) options.push({ value: c, label: displayCcy(c), short: displayCcy(c) });

  sel.innerHTML = options.map(o => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join("");
  sel.value = selected;
  sel.onchange = () => { ccyChoice = sel.value; render(true); };

  if (pills && options.length >= 2 && options.length <= 4) {
    sel.classList.remove("visible-select");
    pills.innerHTML = options.map(o =>
      `<button type="button" class="ccy-pill${o.value === selected ? " on" : ""}" role="tab" aria-selected="${o.value === selected}" data-ccy="${esc(o.value)}" title="${esc(o.label)}">${esc(o.short)}</button>`
    ).join("");
    pills.onclick = e => {
      const btn = e.target.closest(".ccy-pill");
      if (!btn || btn.dataset.ccy === sel.value) return;
      ccyChoice = btn.dataset.ccy;
      sel.value = ccyChoice;
      render(true);
    };
  } else {
    if (pills) pills.innerHTML = "";
    sel.classList.add("visible-select");
  }
}

function render(force) {
  if (!payload) return;
  const sel = document.getElementById("ccy");
  const currencies = orderCcys(Object.keys(payload.currencies || {}));
  const usable = usableCcys();
  const multi = usable.length >= 2;
  const prev = ccyChoice || sel.value;
  let ccyKey;
  if (prev === ALL_KEY && multi) ccyKey = ALL_KEY;
  else if (prev && currencies.includes(prev)) ccyKey = prev;
  else if (multi) ccyKey = ALL_KEY;
  else if (currencies.includes("UST")) ccyKey = "UST";
  else ccyKey = currencies[0] || "";

  renderCurrencyControls(currencies, usable, multi, ccyKey);
  lastRenderedMs = payload.generated_ms || 0;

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
  }
  renderDepth(ccyKey);
  renderStatus();
}

function maybeRefresh() {
  if (Date.now() - lastRefreshAt < 2000) return;
  refresh();
}
refresh();
setInterval(refresh, POLL_MS);
if (ageTimer) clearInterval(ageTimer);
ageTimer = setInterval(updateFreshnessOnly, 1000);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") maybeRefresh();
});
window.addEventListener("focus", maybeRefresh);
