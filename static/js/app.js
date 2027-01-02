/**
 * A股一体化选股与盯盘工作台 - 前端核心交互逻辑
 */
const state = {
  page: "dashboard",
  overview: null,
  settings: null,
  strategies: [],
  activeStrategyId: localStorage.getItem("astock_active_strategy_id") || "v2_slowbull",
  scanResult: null,
  batchRiskMap: {},
  watchlist: [],
  watchTab: "focus",
  currentCode: "600872",
  currentDetail: null,
  currentIntraday: null,
  currentOrderbook: null,
  chartPeriod: "day", // intraday | fiveday | day | week | month
  obTab: "five", // five | ticks
  chart: null,
  chartLiveTimer: null,
  lastCalcResult: null,
  journalAccountType: "real",
  journalTrades: [],
  annModalCode: "",
  annModalName: "",
  updatePoller: null,
  discovery: null,
  discoveryConfirmed: false,
};

const PAGE_TITLES = {
  dashboard: "今日作战台",
  screener: "策略选股中心",
  chart: "看图与盘中盯盘",
  journal: "操盘日记（实盘 / 模拟盘）",
  settings: "设置与 AI 引擎",
  research: "量化研究中心",
};

const $ = (id) => document.getElementById(id);

function esc(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function fmtSigned(v, suffix = "") {
  const n = Number(v || 0);
  return `${n >= 0 ? "+" : ""}${n.toFixed(2)}${suffix}`;
}

function fmtTurnover(v) {
  if (v === null || v === undefined || v === "" || Number.isNaN(Number(v)) || Number(v) <= 0) {
    return "--";
  }
  return `${Number(v).toFixed(2)}%`;
}

function chgCls(v) {
  return Number(v || 0) >= 0 ? "up" : "down";
}

function getMinRrThreshold() {
  const v = state.settings?.account?.min_rr ?? state.overview?.account?.min_rr ?? 1.5;
  return Number(v || 1.5);
}

function getCandidateRisk(r) {
  return (state.batchRiskMap && state.batchRiskMap[r.code]) || r.risk || null;
}

const CURRENT_PLAN_SCHEMA = "1.6.2_hard_stop_rr";

function isRiskClean(rk) {
  if (!rk) return false;
  if (rk.complete === false) return false;
  if (rk.status) return rk.status === "clean";
  return !!rk.live && !rk.has_risk;
}

function isLegacyCandidate(r) {
  return !r || r.schema_version !== CURRENT_PLAN_SCHEMA;
}

function isAllGreenCandidate(r) {
  if (isLegacyCandidate(r)) return false;
  const rk = getCandidateRisk(r);
  return r.rr_ok === true && isRiskClean(rk);
}

function renderRiskBadge(code, name, rk) {
  const safeName = esc(name || code).replaceAll("'", "\\'");
  if (!rk) {
    return `<button type="button" class="badge badge-gray badge-btn" title="点击在线拉取近 30 天公告" onclick="openAnnouncementsModal('${code}','${safeName}')">待核查</button>`;
  }
  const status = rk.status || (rk.has_risk ? "risk" : rk.live ? "clean" : "error");
  if (status === "error" || !rk.live) {
    const errTip = rk.error_msg ? `拉取失败：${rk.error_msg}（点击重试）` : "公告拉取失败，点击重试或人工核查";
    return `<button type="button" class="badge badge-yellow badge-btn" title="${esc(errTip)}" onclick="openAnnouncementsModal('${code}','${safeName}')">🟠 拉取失败/待核查</button>`;
  }
  if (status === "risk_incomplete") {
    const hits = [...new Set((rk.risk_items || rk.items || []).flatMap((it) => it.risk_hits || []))].slice(0, 3).join("/");
    const tipTxt = `${rk.incomplete_reason || "分页未拉全，不可视为安全"}（已命中 ${rk.risk_count || 1} 条高危）`;
    return `<button type="button" class="badge badge-red badge-btn" title="${esc(tipTxt)}" onclick="openAnnouncementsModal('${code}','${safeName}')">🔴 ${esc(hits || "高危")}(${rk.risk_count || 1}·未拉全)</button>`;
  }
  if (status === "incomplete" || rk.complete === false) {
    const tipTxt = rk.incomplete_reason || rk.error_msg || "近 30 天公告分页未拉全，严禁判为安全，请重试或去 F10 核查";
    return `<button type="button" class="badge badge-yellow badge-btn" title="${esc(tipTxt)}" onclick="openAnnouncementsModal('${code}','${safeName}')">🟠 未拉全/待核查(${rk.total ?? 0})</button>`;
  }
  if (status === "risk" || rk.has_risk) {
    const hits = [...new Set((rk.risk_items || rk.items || []).flatMap((it) => it.risk_hits || []))].slice(0, 3).join("/");
    const tipTxt = (rk.risk_items || rk.items || []).filter((it) => it.risk_hits?.length).map((it) => `[${it.date}] ${it.title}`).slice(0, 3).join(" | ");
    return `<button type="button" class="badge badge-red badge-btn" title="${esc(tipTxt || "点击查看风险公告明细")}" onclick="openAnnouncementsModal('${code}','${safeName}')">🔴 ${esc(hits || "有风险")}(${rk.risk_count || 1})</button>`;
  }
  return `<button type="button" class="badge badge-green badge-btn" title="点击查看近 30 天全部公告标题与日期（标题关键词初筛，不保证零风险）" onclick="openAnnouncementsModal('${code}','${safeName}')">🟢 无高危(${rk.total ?? 0})</button>`;
}

window.openAnnouncementsModal = async function (code, name, force = false) {
  const c = String(code).padStart(6, "0");
  state.annModalCode = c;
  state.annModalName = name || c;
  $("annModalTitle").textContent = `近 30 天公告明细 · ${state.annModalName}(${c})`;
  $("annModalStatusBadge").className = "badge badge-gray";
  $("annModalStatusBadge").textContent = force ? "正在重新拉取..." : "加载中...";
  $("annModalBody").innerHTML = `<div class="muted" style="text-align:center;padding:24px">正在从东方财富公告接口读取近 30 天全部分页公告列表...</div>`;
  openModal("annModalBackdrop");
  try {
    const ann = await api(`/api/stocks/${c}/announcements?days=30&force=${force ? "true" : "false"}`);
    state.batchRiskMap[c] = ann;
    if (state.scanResult?.results) {
      const hit = state.scanResult.results.find((x) => x.code === c);
      if (hit) hit.risk = ann;
      renderScanResults(state.scanResult);
    }
    if (state.overview?.latest_scan?.results) {
      const hit = state.overview.latest_scan.results.find((x) => x.code === c);
      if (hit) hit.risk = ann;
      renderDashCandidates();
    }

    const status = ann.status || (ann.has_risk ? "risk" : ann.live ? "clean" : "error");
    if (status === "error" || !ann.live) {
      $("annModalStatusBadge").className = "badge badge-yellow";
      $("annModalStatusBadge").textContent = "🟠 拉取失败/待核查";
      $("annModalBody").innerHTML = `
        <div class="guard-banner" style="margin-bottom:10px">
          <span>⚠ 本次在线拉取公告失败（${esc(ann.error_msg || "网络超时或接口限流")}）。系统不会将其误判为安全，请点击右上角「重新拉取」或前往东财 F10 人工核查。</span>
        </div>`;
      return;
    }

    if (status === "risk_incomplete") {
      $("annModalStatusBadge").className = "badge badge-red";
      $("annModalStatusBadge").textContent = `🔴 高危 ${ann.risk_count} 条（分页未拉全，已查 ${ann.total} 条）`;
    } else if (status === "incomplete" || ann.complete === false) {
      $("annModalStatusBadge").className = "badge badge-yellow";
      $("annModalStatusBadge").textContent = `🟠 分页未拉全/待核查（已查 ${ann.total} 条）`;
    } else if (status === "risk") {
      $("annModalStatusBadge").className = "badge badge-red";
      $("annModalStatusBadge").textContent = `🔴 命中高危 ${ann.risk_count} 条 / 共 ${ann.total} 条`;
    } else {
      $("annModalStatusBadge").className = "badge badge-green";
      $("annModalStatusBadge").textContent = `🟢 标题初筛无高危 · 近 30 天共 ${ann.total} 条`;
    }

    const incompleteBanner = (ann.complete === false || status === "incomplete" || status === "risk_incomplete")
      ? `<div class="guard-banner" style="margin-bottom:10px"><span>⚠ ${esc(ann.incomplete_reason || ann.error_msg || "公告分页未拉取完整，缺失页不得视为安全，请重试或前往东财 F10 复核")}</span></div>`
      : "";

    if (!ann.items || !ann.items.length) {
      $("annModalBody").innerHTML = `
        ${incompleteBanner}
        <div style="text-align:center;padding:26px;color:var(--text-sub)">
          <div style="font-size:15px;font-weight:600;color:${ann.complete === false ? "#b45309" : "#166534"};margin-bottom:6px">${ann.complete === false ? "🟠 未拉全，请人工核查" : "🟢 已完成在线核查：近 30 天无新增公告"}</div>
          <div class="muted" style="font-size:12px">数据拉取时间：${esc(ann.fetched_at || "--")} · 仅基于公告标题关键词初筛，重大实盘前仍建议浏览 F10</div>
        </div>`;
      return;
    }

    $("annModalBody").innerHTML = `
      ${incompleteBanner}
      <div class="muted" style="font-size:12px;margin-bottom:10px">拉取时间：${esc(ann.fetched_at || "--")} ｜ 已拉 ${ann.pages_fetched || 1} 页共 ${ann.total} 条（窗口内全部显示，高危命中置顶；标题关键词初筛不能代替正文核查）</div>
      <div class="ann-list">
        ${ann.items
          .map((it) => {
            const isR = it.risk_hits && it.risk_hits.length > 0;
            return `
              <div class="ann-item ${isR ? "risk" : ""}">
                <div class="ann-item-head">
                  <span class="num">${esc(it.date || "--")}</span>
                  ${isR ? `<span class="badge badge-red">命中：${esc(it.risk_hits.join(" / "))}</span>` : `<span class="badge badge-gray">常规公告</span>`}
                </div>
                <div class="ann-item-title">${esc(it.title)}</div>
              </div>`;
          })
          .join("")}
      </div>`;
  } catch (e) {
    $("annModalStatusBadge").className = "badge badge-yellow";
    $("annModalStatusBadge").textContent = "🟠 拉取异常";
    $("annModalBody").innerHTML = `<div class="guard-banner">拉取公告出错：${esc(e.message)}</div>`;
  }
};

function toast(msg) {
  const box = $("toastContainer");
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3200);
}

async function api(url, opts = {}) {
  if (url.startsWith("/api/stocks/"+state.currentCode+"/") || url === "/api/calculator/evaluate")
    opts = {...opts, signal:chartAbort?.signal};
  const init = {
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    ...opts,
  };
  if (init.body && typeof init.body !== "string") {
    init.body = JSON.stringify(init.body);
  }
  let resp;
  try {
    resp = await fetch(url, init);
  } catch (netErr) {
    const e = new Error("无法连接本地后端服务（断网或服务已停止）");
    e.isNetwork = true;
    e.status = 0;
    throw e;
  }
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const err = await resp.json();
      detail = err.detail || detail;
    } catch (_) {}
    const e = new Error(detail);
    e.status = resp.status;
    e.isNetwork = false;
    throw e;
  }
  return resp.json();
}

function openModal(id) {
  $(id).classList.add("open");
}

function closeModal(id) {
  $(id).classList.remove("open");
}

// ---------------- 导航切换 ----------------
function switchPage(page) {
  state.page = page;
  if (page !== "chart") stopChartLiveLoop();
  $("topPageTitle").textContent = PAGE_TITLES[page] || "工作台";
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.page === page);
  });
  document.querySelectorAll(".page-view").forEach((sec) => {
    sec.classList.toggle("active", sec.id === `page-${page}`);
  });
  if (page==="operations") {
    $("topPageTitle").textContent="运行与操作日志";
    workbenchLog.open();
  }
  if (page === "dashboard") loadOverview();
  if (page === "screener") loadScreenerPage();
  if (page === "chart") {
    const next = state.nextTrade;
    state.nextTrade = null;
    loadWatchlist().then(() => openStockChart(state.currentCode,false,next));
  }
  if (page === "journal") loadJournalPage();
  if (page === "settings") loadSettingsPage();
  if (page === "research") quantResearch.open();
  if (page === "eastern" && window.easternLab) window.easternLab.open();
}

window.switchPage = switchPage;
window.closeModal = closeModal;

// ---------------- 1. 今日作战台 ----------------
function renderDashCandidates() {
  const ls = state.overview?.latest_scan;
  const cBody = $("dashCandidatesBody");
  if (!ls || !ls.results?.length) {
    $("dashScanMeta").textContent = "暂无记录";
    cBody.innerHTML = `<tr><td colspan="8" class="muted" style="text-align:center;padding:20px">点击右上角去「策略选股」跑一次即可生成今日精选。</td></tr>`;
    return;
  }
  const greenOnly = $("chkDashGreenOnly")?.checked ?? true;
  const allRows = ls.results;
  const hasLegacy = allRows.some((r) => isLegacyCandidate(r));
  const shown = greenOnly ? allRows.filter((r) => isAllGreenCandidate(r)) : allRows;
  const minRr = getMinRrThreshold();
  const hiddenCnt = allRows.length - shown.length;

  $("dashScanMeta").textContent = greenOnly
    ? `${ls.strategy_name} · ${ls.scan_date} · 盈亏比与公告初筛通过 ${shown.length}/${allRows.length} 只${hasLegacy ? "（含旧口径待重算）" : ""}`
    : `${ls.strategy_name} · ${ls.scan_date} · 共 ${allRows.length} 只${hasLegacy ? "（旧口径·请重新执行选股）" : ""}`;

  if (!shown.length) {
    const legacyHint = hasLegacy ? "检测到上次扫描为旧口径（非 v1.6.2 硬止损盈亏比口径），请重新去「策略选股」执行一次扫描。" : "";
    cBody.innerHTML = `<tr><td colspan="8" class="muted" style="text-align:center;padding:22px">${legacyHint || `当前 ${allRows.length} 只候选中暂无「盈亏比与公告初筛通过（硬止损净比 ≥ ${minRr}:1 且 30天公告完整无高危）」的标的；取消勾选上方开关可查看全部 ${allRows.length} 只。`}</td></tr>`;
    return;
  }

  const rowsHtml = shown
    .slice(0, 10)
    .map((r) => {
      const rk = getCandidateRisk(r);
      const legacy = isLegacyCandidate(r);
      const rrOk = !legacy && r.rr_ok === true;
      const vrTxt = r.v_ratio != null ? r.v_ratio : "--";
      const rrCell = legacy
        ? `<span class="badge badge-yellow">旧口径·待重算</span>`
        : `<b title="精确值 ${r.exact_rr ?? r.net_rr}:1（软止损参考 ${r.soft_net_rr ?? "--"}:1）">${r.net_rr}:1</b>`;
      return `
        <tr>
          <td><span class="stock-link" onclick="jumpToChart('${r.code}')">${esc(r.name)}</span> <span class="num muted">${r.code}</span></td>
          <td><span class="badge badge-gray">${esc(r.sector)}</span></td>
          <td class="num"><b>${Number(r.close).toFixed(2)}</b><div class="muted">${esc(r.saved_at || "保存时间未知")} · ${esc(r.bar_date || "日期未知")} ${r.confirmed_close && r.bar_date === state.overview?.market?.date ? "已确认" : "过期或收盘待核"}</div> <span class="${chgCls(r.chg_pct)}">${fmtSigned(r.chg_pct, "%")}</span></td>
          <td><span class="badge badge-blue">${esc(r.pattern_tag)}</span></td>
          <td class="num">${fmtTurnover(r.turnover)} / ${vrTxt}</td>
          <td class="num ${rrOk ? "down" : "warn-text"}">${rrCell}</td>
          <td>${renderRiskBadge(r.code, r.name, rk)}</td>
          <td>
            <button class="btn btn-sm" onclick="starCandidate('${r.code}','${esc(r.name)}','${esc(r.sector)}',${r.support},${r.resistance ?? 0},${r.close},${r.soft_stop},${r.hard_stop},${r.target_price})">★ 盯盘</button>
            <button class="btn btn-sm btn-primary" onclick="jumpToChart('${r.code}')">看图测算</button>
          </td>
        </tr>`;
    })
    .join("");

  const footNote =
    greenOnly && hiddenCnt > 0
      ? `<tr><td colspan="8" class="muted" style="text-align:center;font-size:12px;background:#f8fafc">已隐藏 ${hiddenCnt} 只未通过初筛（盈亏比不足/旧口径/公告高危或未拉全）；通过初筛仍须进「看图与盯盘」核对大盘灯号、一手预算与仓位终审</td></tr>`
      : "";
  cBody.innerHTML = rowsHtml + footNote;
}

function renderMarketHeader(m) {
  if (!m) return;
  const lightCls = m.level === "green" ? "badge-green" : m.level === "yellow" ? "badge-yellow" : "badge-red";
  const prev = m.prev_close || null;
  const prevTxt = prev ? `昨收${prev.light}(${prev.date})` : "昨收未知";

  if ($("topMarketBadge")) {
    $("topMarketBadge").className = `badge ${m.close_pending ? "badge-gray" : lightCls}`;
    $("topMarketBadge").textContent = `${m.close_pending ? "收盘核对中" : m.date+" "+m.light} · 上证 ${Number(m.close || 0).toFixed(2)} (${fmtSigned(m.chg_pct, "%")})`;
    $("topMarketBadge").title = `${prevTxt} ｜ 今日：${m.light}(${m.ma_relation || ""}) ｜ 源时间：${m.quote_time || m.date || "--"}`;
  }
  if ($("dashMarketLight")) {
    $("dashMarketLight").className = `badge ${m.close_pending ? "badge-gray" : lightCls}`;
    $("dashMarketLight").textContent = `${m.close_pending ? "收盘核对中" : m.date+" "+m.light}${m.is_intraday ? "（盘中未确认收盘）" : ""}`;
  }
  if ($("dashPrevCloseBadge")) {
    const pCls = !prev ? "badge-gray" : prev.level === "green" ? "badge-green" : prev.level === "yellow" ? "badge-yellow" : "badge-red";
    $("dashPrevCloseBadge").className = `badge ${pCls}`;
    $("dashPrevCloseBadge").textContent = prev
      ? `上一交易日收盘(${prev.date}): ${prev.light} ${Number(prev.close || 0).toFixed(2)}`
      : "上一交易日收盘: --";
  }
  if ($("dashMarketSuggest")) $("dashMarketSuggest").textContent = m.mode_suggest || "--";
  if ($("dashShClose")) $("dashShClose").textContent = Number(m.close || 0).toFixed(2);
  if ($("dashShChg")) {
    $("dashShChg").textContent = fmtSigned(m.chg_pct, "%");
    $("dashShChg").className = `num ${chgCls(m.chg_pct)}`;
  }
  if ($("dashShMa20")) $("dashShMa20").textContent = Number(m.ma20 || 0).toFixed(2);
  if ($("dashShMa60")) $("dashShMa60").textContent = Number(m.ma60 || 0).toFixed(2);
  if ($("dashShDate")) $("dashShDate").textContent = m.freshness_label ? `${m.date} · ${m.freshness_label}` : (m.date || "--");
  if ($("dashQuoteTimeInfo")) {
    const qt = m.quote_time || m.date || "--";
    const ft = m.fetched_at ? ` · 核验 ${m.fetched_at}` : "";
    const rel = m.ma_relation ? ` · ${m.ma_relation}` : "";
    $("dashQuoteTimeInfo").textContent = `源时间: ${qt}${ft}${rel}`;
  }
  if ($("dashMarketAdvice")) $("dashMarketAdvice").textContent = m.advice || "--";
  if ($("sideSessionText") && m.session) $("sideSessionText").textContent = m.session.status;
  if ($("morningGuardBanner") && m.session) {
    $("morningGuardBanner").style.display = m.session.morning_guard ? "flex" : "none";
  }
}

function setDiscoveryUnknown(reasonText) {
  state.discoveryConfirmed = false;
  renderWatchCounts();
  if ($("discModeBadge")) {
    $("discModeBadge").className = "badge badge-red";
    $("discModeBadge").textContent = "状态未确认";
  }
  if ($("chkDiscEnabled")) $("chkDiscEnabled").disabled = true;
  if ($("chkDiscPushLive")) $("chkDiscPushLive").disabled = true;
  if ($("btnDiscRunOnce")) $("btnDiscRunOnce").disabled = true;
  if ($("discSubLine")) {
    $("discSubLine").style.color = "#b91c1c";
    $("discSubLine").textContent = reasonText || "未能从后端确认盘中发现状态，开关已暂时禁用以防误判。";
  }
}

let discoveryManualBusy = false;
function dynamicLists(disc = {}) {
  const todayRound = disc.trade_date && disc.last_round_date === disc.trade_date;
  return {events:disc.events || [], s1:todayRound ? (disc.stage1_candidates || []).slice(0,10) : [],
    tail:todayRound ? (disc.tail_v2_previews || []).slice(0,8) : [],
    confirmed:!!(todayRound && (disc.last_auto_success_at || disc.last_manual_success_at))};
}
function dynamicCount(disc) {
  const d = dynamicLists(disc);
  const n = new Set([...d.events,...d.s1,...d.tail].map(x => x.code).filter(Boolean)).size;
  return n || d.confirmed ? n : null;
}
function renderWatchCounts() {
  const dc = state.discoveryConfirmed ? dynamicCount(state.discovery) : null;
  const dyn = dc == null ? "待核" : dc + "只";
  if ($("discCandidateBtn")) $("discCandidateBtn").textContent = "动态候选（" + dyn + "）";
  const list = state.watchlist || [];
  const count = status => new Set(list.filter(w => !status || w.status === status).map(w => w.code)).size;
  for (const b of document.querySelectorAll(".watch-tab")) {
    const k=b.dataset.wtab;
    b.textContent = ({focus:"重点盯盘",dynamic:"动态发现",holding:"持仓中",all:"全部"})[k] + "（" +
      (k==="dynamic" ? dyn : state.watchlistConfirmed ? count(k==="all" ? null : k)+"只" : "待核") + "）";
    if(k==="dynamic") b.title="当日已展示的去重候选数；非全市场命中总数";
  }
}
function renderPlanReminder() {
  const e = $("planReminderState");
  if (!e) return;
  const w = (state.watchlist || []).find(x => x.code===state.currentCode && x.status==="focus");
  if (!w) {e.textContent="临时试算 · 未保存的价格不会触发星标提醒。";return;}
  const keys=[["buy_plan_price","calcBuyPrice"],["soft_stop_price","calcSoftStop"],["hard_stop_price","calcHardStop"],["target_price","calcTargetPrice"]];
  const valid=keys.every(([k])=>Number(w[k])>0);
  const same=valid && keys.every(([k,id])=>Math.abs(Number(w[k])-Number($(id).value))<0.00001);
  const mode=({healthy:"巡检正常",idle_closed:"休市待机",degraded:"行情异常",waiting:"等待巡检",paused:"巡检暂停"})[state.monitorStatus?.patrol_health] || "巡检状态待核";
  e.textContent=valid ? "已保存提醒 · 买入参考 "+Number(w.buy_plan_price).toFixed(2)+" / 硬保护 "+Number(w.hard_stop_price).toFixed(2)+" / 目标 "+Number(w.target_price).toFixed(2)+" · "+mode+(same?"":" · 当前试算未保存，提醒仍用原计划") : "已星标，但未完整保存价格；请核对计划。";
}
function renderDiscoveryStatusBar(disc) {
  if (!disc || typeof disc !== "object") return;
  state.discovery = disc;
  state.discoveryConfirmed = true;

  const enabled = Boolean(disc.enabled);
  const pushLive = Boolean(disc.push_live_enabled);
  const extChs = Array.isArray(disc.external_channels_configured) ? disc.external_channels_configured : [];

  const autoHealth = disc.auto_health || (enabled ? "starting" : "paused");
  const modeBadge = $("discModeBadge");
  if (modeBadge) {
    modeBadge.style.cursor = "";
    modeBadge.onclick = null;
    const labels = {paused:"监控已暂停",error:"自动扫描异常",idle_closed:"休市待机",idle_lunch:"午间休市",healthy:"监控可达池中",starting:"等待首次自动扫描",degraded:"扫描降级"};
    modeBadge.className = "badge badge-" + (autoHealth==="healthy" ? "green" : autoHealth==="error" ? "red" : ["degraded","starting"].includes(autoHealth) ? "yellow" : "gray");
    modeBadge.textContent = (labels[autoHealth] || "状态待核") + (pushLive ? " · 手机推送已启用" : " · 仅本地观察");
    if (pushLive && !extChs.length) {
      modeBadge.textContent += " · 未配置手机通道";
      modeBadge.style.cursor="pointer";
      modeBadge.onclick=()=>switchPage("settings");
    }
  }
  renderWatchCounts();
  if ($("discPoolStats")) {
    const fullN = disc.full_universe_count ?? disc.total_universe ?? 0;
    const kDone = disc.kline_complete_count ?? 0;
    const kPct = disc.kline_complete_pct != null ? `${Number(disc.kline_complete_pct).toFixed(1)}%` : "--";
    const cov = disc.coverage_pct != null ? `${Number(disc.coverage_pct).toFixed(1)}%` : "--";
    const autoOk = disc.last_auto_success_at || "--";
    const manOk = disc.last_manual_success_at ? ` / 手动 ${disc.last_manual_success_at}` : "";
    const backlogTxt = (disc.stage2_backlog_count || 0) > 0 ? ` ｜ 积压轮转 ${disc.stage2_backlog_count}` : "";
    const rp = disc.v1_research_pool || null;
    const rpTxt = rp && (rp.pool_total > 0 || rp.scanned_this_round > 0 || rp.last_error)
      ? ` ｜ 五日低点池 ${rp.scanned_this_round ?? 0}/${rp.pool_total ?? 0}(覆盖 ${rp.cumulative_coverage_pct ?? 0}% · 候选 ${rp.candidate_count ?? 0}${rp.last_error ? " · ⚠异常" : ""})`
      : "";
    const nextTxt = disc.next_scan_at ? ` ｜ 下次 ${disc.next_scan_at}` : "";
    $("discPoolStats").textContent =
      `末轮 ${disc.last_round_date || "--"} ${disc.last_round_at || "--"} ｜ 全池日线 ${kDone}/${fullN}(${kPct}) ｜ 可达池 ${disc.reachable_count ?? 0}：新鲜 ${disc.valid_count ?? 0}/停牌 ${disc.suspended_count ?? 0}/过期 ${disc.stale_count ?? 0}/缺 ${disc.missing_count ?? 0}(覆盖 ${cov}) ｜ 自动成功 ${autoOk}${manOk}${backlogTxt}${rpTxt}${nextTxt}`;
  }
  if ($("discQuotaBadge") && disc.quota) {
    const q = disc.quota;
    const cashTxt = disc.reserved_cash > 0 ? ` ｜ 占位 ${Number(disc.reserved_cash).toFixed(0)}元` : "";
    $("discQuotaBadge").textContent = `额度 上${q.morning_used ?? 0}/${q.morning_max ?? 2} · 下${q.afternoon_used ?? 0}/${q.afternoon_max ?? 2} · 总${q.total_used ?? 0}/${q.daily_max ?? 3}${cashTxt}`;
  }
  if ($("chkDiscEnabled")) {
    $("chkDiscEnabled").checked = enabled;
    $("chkDiscEnabled").disabled = false;
  }
  if ($("chkDiscPushLive")) {
    $("chkDiscPushLive").checked = pushLive;
    $("chkDiscPushLive").disabled = false;
  }
  if ($("btnDiscRunOnce")) {
    $("btnDiscRunOnce").disabled = discoveryManualBusy;
  }
  if ($("discSubLine")) {
    if (autoHealth === "error") {
      $("discSubLine").style.color = "#dc2626";
      $("discSubLine").textContent = `${disc.auto_health_message || "⚠ 自动扫描连续异常"}（手动扫一轮不能替代自动巡检；实盘持仓风控独立运行）`;
    } else if (disc.degrade_reason) {
      $("discSubLine").style.color = "#b45309";
      $("discSubLine").textContent = `⚠ ${disc.degrade_reason}（说明：动态发现开关不影响实盘持仓风控与星标提醒）`;
    } else {
      $("discSubLine").style.color = "var(--text-sub)";
      $("discSubLine").textContent =
        (disc.last_summary || disc.auto_health_message || "09:55–11:30 / 13:00–14:50 严控终审；绝不接入自动下单。") +
        "（说明：动态推手机开关仅针对动态新机会，原有持仓风控与星标提醒独立运行）";
    }
  }
  if (state.page === "chart" && state.watchTab === "dynamic") {
    renderWatchlist();
  }
}

async function loadOverview() {
  try {
    const data = await api("/api/overview");
    state.overview = data;
    const m = data.market;
    renderMarketHeader(m);
    if (data.discovery) renderDiscoveryStatusBar(data.discovery);

    $("topDataBadge").style.display = data.data_info.is_demo ? "inline-flex" : "none";
    $("demoTipBanner").style.display = data.data_info.is_demo ? "flex" : "none";

    // Sidebar monitor state
    updateMonitorUI(data.data_info.monitor_state);

    // Unread alerts badge
    const unread = data.unread_alerts || 0;
    $("alertUnreadDot").style.display = unread > 0 ? "inline-flex" : "none";
    $("alertUnreadDot").textContent = unread;

    // KPI Cards (strictly real ledger)
    const totalAsset = Number(data.account.total_asset || 7700);
    const posPct = data.ledger.net_value > 0 ? ((data.used_mv / data.ledger.net_value) * 100).toFixed(1) : "待核";
    $("kpiAsset").textContent = `${totalAsset.toLocaleString()} 元`;
    const ledger = data.ledger;
    $("kpiPosSub").textContent = (ledger.valuation_ok ? `市值 ${data.used_mv.toFixed(2)}（${posPct}%）` : "估值待核")
      + (ledger.verified ? ` · 估算现金 ${ledger.cash} · 净值 ${ledger.net_value ?? "待核"}` : " · 现金待核，请在设置中核对流水");
    const hasUnr = ledger.valuation_ok;
    const totalUnr = data.holdings.reduce((acc, h) => acc + Number(h.unrealized_pnl || 0), 0);
    $("kpiUnrealized").textContent = (data.holdings.length && !hasUnr) ? "--（待有效行情）" : `${fmtSigned(totalUnr)} 元`;
    $("kpiUnrealized").className = `stat-val num ${hasUnr ? chgCls(totalUnr) : ""}`;
    const ps = data.paper_summary || {};
    $("kpiHoldCount").textContent = `实盘持有 ${data.positions.length} 只 · 模拟盘测试 ${ps.open_count || 0} 持/${ps.closed_count || 0} 平`;

    const js = data.journal_summary;
    $("kpiClosedPnl").textContent = `${fmtSigned(js.total_net_pnl)} 元`;
    $("kpiClosedPnl").className = `stat-val num ${chgCls(js.total_net_pnl)}`;
    $("kpiFeeSub").textContent = `实盘已平 ${js.closed_count} 笔 · 胜率 ${js.win_rate}% · 费用 ${js.total_fees}元`;

    $("kpiFocusCount").textContent = `${data.watchlist_counts.focus} 只星标`;
    $("kpiAlertSub").textContent = `观察池共 ${data.watchlist_counts.total} 只 · 未读预警 ${unread} 条`;

    // Holdings Table (strictly real ledger)
    positionsView.render(data);
    // Latest Scan Preview with 30-day risk badge & preliminary filter
    renderDashCandidates();
    // v1.10.4.7 P2-12: Dashboard A/B dynamic research & forecast brief
    renderDashAbSummary(data.ab_observation_summary, data.forecast_status_brief);
  } catch (e) {
    toast("加载首页失败：" + e.message);
  }
}

function renderDashAbSummary(abSum, fBrief) {
  const row = $("dashAbKpiRow");
  const badge = $("dashAbStatusBadge");
  if (!row) return;
  const c = (abSum && abSum.counts) || {};
  const sc = (abSum && abSum.scanner) || {};
  const fb = fBrief || {};
  const scLabel = ({
    healthy: "轮转正常",
    idle_closed: "休市待机",
    idle_lunch: "午休静默",
    degraded: "行情降级",
    disabled: "已关闭",
    not_started: "未启动",
  })[sc.status] || (sc.status || "待机");
  if (badge) {
    badge.className = `badge ${sc.status === "healthy" ? "badge-green" : (sc.status === "degraded" ? "badge-yellow" : "badge-gray")}`;
    badge.textContent = `${scLabel} · 覆盖 ${sc.cumulative_coverage_pct ?? 0}%`;
  }
  const tile = (title, val, sub, cls = "") =>
    `<div class="stat-card"><div class="stat-label">${esc(title)}</div><div class="stat-val num ${cls}" style="font-size:18px">${val}</div><div class="stat-sub">${esc(sub)}</div></div>`;
  row.innerHTML = [
    tile("A型 · 上涨趋势回踩", `${c.type_a_count ?? 0} 只`, `混合形态 ${c.mixed_count ?? 0} 只 · 严格隔离官方V1`),
    tile("B型 · 调整后企稳修复", `${c.type_b_count ?? 0} 只`, `等待企稳 ${c.waiting_stabilize_count ?? 0} 只 · 结构破位 ${c.trend_broken_count ?? 0} 只`),
    tile("今日企稳 / 失效事件", `${c.stabilized_today_count ?? 0} 企稳 / ${c.voided_today_count ?? 0} 失效`, `当日累计观察池 ${c.total ?? 0} 只（红/黄/绿灯独立观察）`),
    tile("预测模型与分钟采集", `${fb.models_active ?? 0}/${fb.models_total ?? 4} 日线模型`, `${fb.scheduler_thread_alive ? "后台运行中" : "后台未运行"} · 分钟队列 ${fb.minute_active ?? 0}/${fb.minute_capacity ?? 25}${fb.last_forecast_ok_at ? " · 近冻 " + fb.last_forecast_ok_at : ""}`),
  ].join("");
}

let _abPoolFilter = "all";
let _abFilterWired = false;
async function loadAbObservationPool(filterOverride) {
  const body = $("abPoolBody");
  if (!body) return;
  if (filterOverride !== undefined) _abPoolFilter = filterOverride;
  if (!_abFilterWired) {
    _abFilterWired = true;
    const bar = $("abFilterBar");
    if (bar) {
      bar.querySelectorAll("button[data-ab-filter]").forEach((btn) => {
        btn.onclick = () => {
          _abPoolFilter = btn.dataset.abFilter || "all";
          bar.querySelectorAll("button[data-ab-filter]").forEach((b) => b.classList.toggle("btn-primary", b === btn));
          loadAbObservationPool();
        };
      });
    }
    const btnRef = $("btnRefreshAbPool");
    if (btnRef) btnRef.onclick = () => loadAbObservationPool();
  }
  try {
    const res = await api("/api/research/ab-pool?ab_type=" + encodeURIComponent(_abPoolFilter));
    const cnts = res.counts || {};
    const bar = $("abFilterBar");
    if (bar) {
      bar.querySelectorAll("[data-ab-cnt]").forEach((sp) => {
        const k = sp.dataset.abCnt;
        if (k && cnts[k] !== undefined) sp.textContent = cnts[k];
      });
    }
    const sc = res.scanner || {};
    const metaB = $("abPoolMetaBadge");
    if (metaB) {
      metaB.className = `badge ${sc.status === "healthy" ? "badge-green" : (sc.status === "degraded" ? "badge-yellow" : "badge-gray")}`;
      metaB.textContent = `状态 ${sc.status || "待机"} · 今日已查 ${sc.cumulative_scanned_today ?? 0}/${sc.pool_total ?? 0} (${sc.cumulative_coverage_pct ?? 0}%) · 最近 ${sc.last_success_at || "未运行"}`;
    }
    const items = res.items || [];
    if (!items.length) {
      body.innerHTML = `<tr><td colspan="9" class="muted" style="text-align:center;padding:14px">当前筛选（${esc(_abPoolFilter)}）暂无候选；盘中轮转发现会自动归类 A型 / B型 / 混合 / 企稳 / 破位（红黄绿灯均独立观察）。</td></tr>`;
      return;
    }
    const abBadgeCls = (t) => t === "type_a_uptrend_pullback" ? "badge-green" : (t === "type_b_post_correction_repair" ? "badge-blue" : (t === "trend_broken" ? "badge-red" : "badge-gray"));
    const fundBadgeCls = (s) => s === "verified_pass" ? "badge-green" : (s === "verified_fail" ? "badge-red" : "badge-yellow");
    body.innerHTML = items.map((x) => {
      const px = x.price != null ? Number(x.price).toFixed(2) : "--";
      const l5 = x.prior_l5 != null ? `${Number(x.prior_l5).toFixed(2)} (${x.d5_pct != null ? (x.d5_pct >= 0 ? "+" : "") + Number(x.d5_pct).toFixed(2) + "%" : "--"})` : "--";
      const sr = `${x.support_price != null ? Number(x.support_price).toFixed(2) : "--"} / ${x.resistance_price != null ? Number(x.resistance_price).toFixed(2) : "--"}`;
      return `<tr>
        <td><b>${esc(x.name || x.code)}</b><div class="num muted" style="font-size:11px">${esc(x.code)}</div></td>
        <td><span class="badge ${abBadgeCls(x.ab_type)}">${esc(x.ab_short || x.ab_label || x.ab_type)}</span><div class="muted" style="font-size:10.5px;margin-top:2px">${esc(x.stage_label || x.stage)}</div></td>
        <td class="num"><b>${px}</b><div class="muted" style="font-size:10.5px">L5: ${esc(l5)}${x.prior_l5_date ? " · " + esc(x.prior_l5_date.slice(5)) : ""}${x.l5_broken ? ' <span style="color:#dc2626">已破</span>' : ""}</div></td>
        <td style="font-size:11.5px;max-width:190px;word-break:break-word">${esc(x.trend_evidence || "--")}</td>
        <td style="font-size:11.5px;max-width:190px;word-break:break-word">${esc(x.stabilization_evidence || "--")}</td>
        <td class="num" style="font-size:11.5px">${sr}</td>
        <td style="font-size:11px"><span class="badge ${fundBadgeCls(x.fundamentals_status)}">${esc(x.fundamentals_label || "未核验")}</span><div class="muted" style="font-size:10.5px;margin-top:2px">${esc(x.announcements_status || "待公告终审")}</div></td>
        <td style="font-size:11px"><span class="badge ${x.formal_allowed ? "badge-green" : "badge-gray"}">${x.formal_allowed ? "正式放行" : "仅观察"}</span><div class="muted" style="font-size:10.5px;margin-top:2px">${esc(x.formal_gate_summary || "")}</div></td>
        <td style="white-space:nowrap"><div class="num muted" style="font-size:10.5px">${esc((x.updated_at || "").slice(11, 19) || "--")}</div><button class="btn btn-sm" type="button" onclick="openStockFromList('${esc(x.code)}')">看图</button> <button class="btn btn-sm" type="button" onclick="quickStarFromAbPool('${esc(x.code)}','${esc(x.name || x.code)}')">☆星标</button></td>
      </tr>`;
    }).join("");
  } catch (e) {
    body.innerHTML = `<tr><td colspan="9" class="muted">加载 A/B 动态观察池失败：${esc(e.message)}</td></tr>`;
  }
}

async function quickStarFromAbPool(code, name) {
  try {
    await api("/api/watchlist", { method: "POST", body: { code, name, status: "focus", notes: "来自五日低点A/B研究观察池" } });
    toast(`已加入星标观察：${name}(${code})`);
  } catch (e) {
    toast("加星标失败：" + e.message);
  }
}
window.quickStarFromAbPool = quickStarFromAbPool;

async function loadChartAbResearchStrip(code, generation) {
  const box = $("chartAbResearchStrip");
  if (!box || !code) return;
  box.innerHTML = `<span class="muted">正在读取 ${esc(code)} 前五日低点 L5、A/B 研究分类与企稳轨迹…</span>`;
  try {
    const res = await api(`/api/v1-research/signal-state/${encodeURIComponent(code)}`);
    if (generation !== chartGeneration) return;
    const f = res.features || {};
    const s = res.signal_state || {};
    const fund = res.fundamentals_status || {};
    const ps = res.persisted_state || null;
    if (!f.ok) {
      box.innerHTML = `<span class="badge badge-yellow">研究数据不足</span> ${esc(f.reason || "历史日线或行情不足")} · 基本面：<span class="badge badge-yellow">${esc(fund.label || "未核验")}</span>`;
      return;
    }
    const abCls = s.ab_type === "type_a_uptrend_pullback" ? "badge-green" : (s.ab_type === "type_b_post_correction_repair" ? "badge-blue" : (s.ab_type === "trend_broken" ? "badge-red" : "badge-gray"));
    const fundCls = fund.status === "verified_pass" ? "badge-green" : (fund.status === "verified_fail" ? "badge-red" : "badge-yellow");
    const sl = f.ma_slope_3d_pct || {};
    const slopeTxt = ["5", "10", "20", "60"].map((k) => sl[k] != null ? `MA${k}:${sl[k] >= 0 ? "+" : ""}${Number(sl[k]).toFixed(2)}%` : `MA${k}:--`).join(" ");
    const trailTxt = ps
      ? `今日轨迹：当前 <b>${esc(ps.current_stage || s.stage)}</b> · 最高 ${esc(ps.highest_stage || "--")} · 已提醒 ${esc(ps.notified_stage || "无")}${ps.state_changed_at ? "（" + esc(ps.state_changed_at.slice(11, 19)) + "）" : ""}`
      : `当前阶段：<b>${esc(s.stage_label || s.stage)}</b>（今日尚无持久化提醒记录）`;
    const evList = (s.evidence || []).slice(0, 3).join("；");
    const unmetList = (s.unmet_conditions || []).slice(0, 2).join("；");
    box.innerHTML = `
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:3px">
        <b>五日低点研究</b>
        <span class="badge ${abCls}">${esc(s.ab_label || s.ab_type || "证据不足")}</span>
        <span class="badge badge-blue">突破回踩：${esc(s.breakout_retest_label || "证据不足")}</span>
        <span class="badge ${fundCls}" title="${esc((fund.reasons || []).join('；'))}">基本面：${esc(fund.label || "该条件未启用")}${fund.data_date ? " (" + esc(fund.data_date) + ")" : ""}</span>
        <span class="badge ${s.formal_allowed ? "badge-green" : "badge-gray"}">${s.formal_allowed ? "正式终审通过" : "仅研究观察（不替代官方V1）"}</span>
      </div>
      <div class="num">
        前5完整交易日低点 L5 <b>${f.prior_l5 != null ? Number(f.prior_l5).toFixed(2) : "--"}</b>（${esc(f.prior_l5_date || "--")}）· 距L5 <b>${f.d5_pct != null ? (f.d5_pct >= 0 ? "+" : "") + Number(f.d5_pct).toFixed(2) + "%" : "--"}</b>${f.l5_broken ? ' <span style="color:#dc2626">已跌破L5</span>' : ""} · 均线3日斜率 ${esc(slopeTxt)} · 结构 ${esc(f.swing_structure_status || "--")} · 口径 ${esc(f.price_basis_status || "unknown")}
      </div>
      <div style="margin-top:2px">${trailTxt}${evList ? " ｜ 依据：" + esc(evList) : ""}${unmetList ? ' ｜ <span style="color:#b45309">待核/限制：' + esc(unmetList) + "</span>" : ""}</div>
    `;
  } catch (e) {
    if (generation === chartGeneration) {
      box.innerHTML = `<span class="muted">五日低点研究状态暂不可用：${esc(e.message)}</span>`;
    }
  }
}

function updateMonitorUI(ms) {
  if (!ms) return;
  state.monitorStatus=ms;
  const running = !!ms.running && ms.thread_alive !== false;
  const health=ms.patrol_health || (running?"waiting":"paused");
  const label=({healthy:"星标/持仓巡检中",idle_closed:"休市待机 · 线程在线",degraded:"巡检行情异常",waiting:"线程在线 · 等待巡检",paused:"盯盘未启动"})[health] || "状态待核";
  const color=health==="healthy"?"green":health==="degraded"?"red":health==="waiting"?"yellow":"gray";
  $("sideMonitorDot").className = "dot "+color;
  $("sideMonitorText").textContent=label;
  $("sideMonitorText").title="最近巡检 "+(ms.last_check_at||"待核")+" · 手机送达待确认";
  if($("watchMonitorState")) $("watchMonitorState").innerHTML='<span class="dot '+color+'"></span> '+esc(label)+(ms.last_check_at?" · "+esc(ms.last_check_at):"");
  $("btnSideMonitorToggle").textContent=running?"暂停":"开启";
  $("btnToggleMonitorChart").textContent=running?"暂停巡检":"开启巡检";
  renderPlanReminder();
}

// ---------------- 2. 策略选股中心 ----------------
async function loadSectorsDropdown() {
  try {
    const res = await api("/api/sectors");
    const sel = $("p_include_sector");
    const prev = sel.value;
    sel.innerHTML = `<option value="">全部行业</option>` + (res.sectors || []).map((s) => `<option value="${esc(s)}">${esc(s)}</option>`).join("");
    if (prev) sel.value = prev;
  } catch (_) {}
}

async function loadScreenerPage() {
  loadAbObservationPool();
  const res = await api("/api/strategies");
  state.strategies = res.strategies || [];
  if (!state.strategies.some((s) => s.id === state.activeStrategyId) && state.strategies.length) {
    state.activeStrategyId = state.strategies[0].id;
  }
  await loadSectorsDropdown();
  renderStrategyCards();
  fillStrategyParamsForm();
  const latest = await api(`/api/scan/latest?strategy_id=${encodeURIComponent(state.activeStrategyId)}`);
  if (latest.scan) {
    state.scanResult = latest.scan;
    for (const r of latest.scan.results || []) {
      if (r.risk) state.batchRiskMap[r.code] = r.risk;
    }
    renderScanResults(latest.scan);
  } else if (state.scanResult) {
    renderScanResults(state.scanResult);
  }
}

function renderStrategyCards() {
  const box = $("strategyCardList");
  box.innerHTML = state.strategies
    .map(
      (st) => `
      <div class="strategy-card ${st.id === state.activeStrategyId ? "active" : ""}" onclick="selectStrategy('${st.id}')">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
          <h4>${esc(st.name)}</h4>
          <span class="badge ${st.id === state.activeStrategyId ? "badge-blue" : "badge-gray"}">${esc(st.tag)}</span>
        </div>
        <div style="font-size:11px;color:var(--text-muted)">来源：${esc(st.author)}</div>
        <p>${esc(st.summary)}</p>
      </div>`
    )
    .join("");
}

window.selectStrategy = function (id) {
  state.activeStrategyId = id;
  try {
    localStorage.setItem("astock_active_strategy_id", id);
  } catch (_) {}
  renderStrategyCards();
  fillStrategyParamsForm();
};

function fillStrategyParamsForm() {
  const st = state.strategies.find((s) => s.id === state.activeStrategyId);
  if (!st) return;
  const p = st.params || {};
  $("p_min_price").value = p.min_price ?? 5;
  $("p_max_price").value = p.max_price ?? 50;
  $("p_max_day_chg").value = p.max_day_chg ?? 3;
  $("p_min_day_chg").value = p.min_day_chg ?? -4;
  $("p_min_amt20_yi").value = p.min_amt20_yi ?? 1;
  $("p_min_turnover").value = p.min_turnover ?? 1.5;
  $("p_max_turnover").value = p.max_turnover ?? 8;
  $("p_min_deduct_profit_yoy").value = p.min_deduct_profit_yoy ?? 10;
  $("p_require_ocf_pos").checked = !!p.require_ocf_pos;
  $("p_pullback_ma").value = String(p.pullback_ma ?? 10);
  $("p_pullback_band_pct").value = p.pullback_band_pct ?? 2.5;
  $("p_max_vol_ratio").value = p.max_vol_ratio ?? 1.15;
  $("p_min_dist_to_high_pct").value = p.min_dist_to_high_pct ?? 2.0;
  $("p_max_vol20_pct").value = p.max_vol20_pct ?? 4.2;
  $("p_min_rps").value = p.min_rps ?? 0;
  $("p_require_above_ma60").checked = p.require_above_ma60 !== false;
  $("p_include_sector").value = (p.include_sectors && p.include_sectors[0]) || "";
  $("p_exclude_sectors").value = (p.exclude_sectors || []).join(",");
  $("btnResetStrategy").style.display = st.is_builtin ? "inline-flex" : "none";
  $("btnDeleteStrategy").style.display = st.is_builtin ? "none" : "inline-flex";
}

function collectStrategyParamsFromForm() {
  const incSec = $("p_include_sector").value.trim();
  const excRaw = $("p_exclude_sectors").value.trim();
  const numOr = (id, def) => {
    const raw = $(id).value;
    if (raw === "" || raw === null || raw === undefined) return def;
    const n = Number(raw);
    return Number.isNaN(n) ? def : n;
  };
  return {
    min_price: numOr("p_min_price", 0),
    max_price: numOr("p_max_price", 9999),
    max_day_chg: numOr("p_max_day_chg", 10),
    min_day_chg: numOr("p_min_day_chg", -10),
    min_amt20_yi: numOr("p_min_amt20_yi", 0),
    min_turnover: numOr("p_min_turnover", 0),
    max_turnover: numOr("p_max_turnover", 100),
    min_deduct_profit_yoy: numOr("p_min_deduct_profit_yoy", -999),
    require_ocf_pos: $("p_require_ocf_pos").checked,
    pullback_ma: numOr("p_pullback_ma", 10),
    pullback_band_pct: numOr("p_pullback_band_pct", 3),
    max_vol_ratio: numOr("p_max_vol_ratio", 5),
    min_dist_to_high_pct: numOr("p_min_dist_to_high_pct", 0),
    max_vol20_pct: numOr("p_max_vol20_pct", 15),
    min_rps: numOr("p_min_rps", 0),
    require_above_ma60: $("p_require_above_ma60").checked,
    include_sectors: incSec ? [incSec] : [],
    exclude_sectors: excRaw ? excRaw.split(/[,，、\s]+/).filter(Boolean) : [],
    max_results: 25,
  };
}

async function runScanNow() {
  const btn = $("btnRunScan");
  btn.disabled = true;
  btn.textContent = "筛选与排雷中...";
  try {
    const res = await api("/api/scan", {
      method: "POST",
      body: { strategy_id: state.activeStrategyId, params: collectStrategyParamsFromForm() },
    });
    state.scanResult = res;
    for (const r of res.results || []) {
      if (r.risk) state.batchRiskMap[r.code] = r.risk;
    }
    renderScanResults(res);
    toast(`筛选并排雷完成：扫描 ${res.scanned_count} 只，命中 ${res.matched_count} 只`);
  } catch (e) {
    toast("筛选失败：" + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "立即执行筛股";
  }
}

function renderScanResults(res) {
  if (!res) return;
  const allRows = res.results || [];
  const greenOnly = $("chkScanGreenOnly")?.checked ?? true;
  const minRr = getMinRrThreshold();
  const hasLegacy = allRows.some((r) => isLegacyCandidate(r));
  const preliminary = greenOnly ? allRows.filter(r => isAllGreenCandidate(r)) : allRows;
  const overlay = $("chkV1ResearchFilter")?.checked || false;
  const band = Math.max(0, Math.min(10, Number($("v1ResearchBand")?.value||0)));
  const ma = $("v1ResearchMA")?.value || "20";
  const evidence = r => r.pullback_research;
  const matches = r => {
    const f=evidence(r);
    return f && !f.close_below_prior_low && f.distance_pct>=0 && f.distance_pct<=band && f.ma_slope_3d_pct?.[ma]>0;
  };
  const list = overlay ? preliminary.filter(matches) : preliminary;
  const hiddenCnt = allRows.length - preliminary.length;
  if($("v1ResearchSummary")) $("v1ResearchSummary").textContent=
    "初筛视图 "+preliminary.length+" 只 · 已确认特征 "+preliminary.filter(evidence).length+" 只 · 研究条件命中 "+preliminary.filter(matches).length+" 只；未核与破前低不算命中。仅筛选本次返回的候选，不改正式门槛。";

  if ($("scanRejectBox")) {
    const counts = res.reject_counts || {};
    $("scanRejectBox").textContent = Object.keys(counts).length
      ? "逐股过滤：" + Object.entries(counts).map(([k,n]) => k + " " + n + " 只").join(" · ")
      : (res.results?.length ? "本次命中股票均已通过当前策略门槛。" : "");
  }
  $("scanResultBadge").textContent = greenOnly
    ? `${res.strategy_name} · 盈亏比与公告初筛通过 ${preliminary.length}/${allRows.length} 只${res.is_demo ? "（样例池）" : ""}`
    : `${res.strategy_name} · 命中 ${allRows.length} 只${res.is_demo ? "（样例池）" : ""}`;
  const body = $("scanResultsBody");
  const warnRow = res.data_warning
    ? `<tr><td colspan="10" style="background:#fffbeb;color:#92400e;font-size:12px;padding:10px 12px">⚠ ${esc(res.data_warning)}</td></tr>`
    : "";
  if (!allRows.length) {
    const emptyMsg = res.data_warning
      ? `数据条件未就绪或严格筛选后零命中（共扫描 ${res.scanned_count || 0} 只；不自动放宽风控条件）。`
      : `当前严格条件下零命中（共扫描 ${res.scanned_count || 0} 只）；允许连续几天空仓等待，绝不自动放宽风控门槛。`;
    const rejectHint = (res.reject_counts && Object.keys(res.reject_counts).length)
      ? " 过滤原因：" + Object.entries(res.reject_counts).map(([k,n]) => k + " " + n).join("，")
      : "";
    body.innerHTML = warnRow + `<tr><td colspan="10" class="muted" style="text-align:center;padding:24px">${emptyMsg}${esc(rejectHint)}</td></tr>`;
    return;
  }
  if (!list.length) {
    const legacyHint = hasLegacy ? "检测到上次扫描为旧口径，请重新点击「立即执行筛股」按 v1.6.2 硬止损盈亏比口径重算。" : "";
    body.innerHTML = warnRow + `<tr><td colspan="10" class="muted" style="text-align:center;padding:24px">${overlay && preliminary.length ? "本次初筛视图中暂无满足五日低点与均线研究条件的已确认候选。关闭研究筛选可恢复列表。" : legacyHint || `本次共命中 ${allRows.length} 只，但暂无「盈亏比与公告初筛通过（硬止损净比 ≥ ${minRr}:1 且 30天公告完整无高危）」的标的；取消勾选上方开关可查看全部 ${allRows.length} 只。`}</td></tr>`;
    return;
  }

  const rowsHtml = list
    .map((r) => {
      const ocfTxt = r.ocf != null ? (r.ocf > 0 ? `<span class="down">正</span>` : `<span class="up">负</span>`) : `<span class="muted">--</span>`;
      const yoyTxt = r.deduct_yoy != null ? `${r.deduct_yoy >= 0 ? "+" : ""}${Number(r.deduct_yoy).toFixed(0)}%` : "--";
      const rk = getCandidateRisk(r);
      const legacy = isLegacyCandidate(r);
      const rrOk = !legacy && r.rr_ok === true;
      const vrTxt = r.v_ratio != null ? r.v_ratio : "--";
      const rrCell = legacy
        ? `<span class="badge badge-yellow">旧口径·待重算</span>`
        : `<b title="硬止损精确净比 ${r.exact_rr ?? r.net_rr}:1（软止损参考 ${r.soft_net_rr ?? "--"}:1）">${r.net_rr}:1</b>`;
      return `
      <tr>
        <td><span class="stock-link" onclick="jumpToChart('${r.code}')">${esc(r.name)}</span><div class="num muted" style="font-size:11px">${r.code}</div></td>
        <td><span class="badge badge-gray">${esc(r.sector)}</span></td>
        <td class="num"><b>${Number(r.close).toFixed(2)}</b><div class="muted">${esc(r.saved_at || "保存时间未知")} · ${esc(r.bar_date || "日期未知")} ${r.confirmed_close && r.bar_date === state.overview?.market?.date ? "已确认" : "过期或收盘待核"}</div> <div class="${chgCls(r.chg_pct)}">${fmtSigned(r.chg_pct, "%")}</div></td>
        <td><span class="badge badge-blue">${esc(r.pattern_tag)}</span>${r.pullback_research ? '<div class="muted" style="font-size:11px">前5日低 '+Number(r.pullback_research.prior_low5).toFixed(2)+' · 距 '+Number(r.pullback_research.distance_pct).toFixed(2)+'%<br>MA'+ma+' 三日 '+Number(r.pullback_research.ma_slope_3d_pct[ma]).toFixed(2)+'%'+(matches(r)?' · 研究命中':'')+'</div>' : '<div class="muted" style="font-size:11px">回踩特征待确认</div>'}</td>
        <td class="num">${fmtTurnover(r.turnover)} / ${vrTxt}</td>
        <td class="num">${ocfTxt} / ${yoyTxt}</td>
        <td class="num"><b>${r.rps}</b></td>
        <td class="num ${rrOk ? "down" : "warn-text"}">${rrCell}</td>
        <td>${renderRiskBadge(r.code, r.name, rk)}</td>
        <td>
          <button class="btn btn-sm" onclick="starCandidate('${r.code}','${esc(r.name)}','${esc(r.sector)}',${r.support},${r.resistance ?? 0},${r.close},${r.soft_stop},${r.hard_stop},${r.target_price})">★ 盯盘</button>
          <button class="btn btn-sm btn-primary" onclick="jumpToChart('${r.code}')">看图</button>
        </td>
      </tr>`;
    })
    .join("");

  const footNote =
    greenOnly && hiddenCnt > 0
      ? `<tr><td colspan="10" class="muted" style="text-align:center;font-size:12px;background:#f8fafc">已隐藏 ${hiddenCnt} 只未通过初筛（盈亏比不足/旧口径/高危或未拉全）；通过初筛仍须进「看图与盯盘」核对大盘灯号、单笔预算与仓位终审</td></tr>`
      : "";
  body.innerHTML = warnRow + rowsHtml + footNote;
}

window.starCandidate = async function (code, name, sector, sup, res, buyP, softS, hardS, targetP) {
  await api("/api/watchlist", {
    method: "POST",
    body: {
      code,
      name,
      status: "focus",
      strategy_id: state.activeStrategyId,
      sector,
      support_price: sup,
      resistance_price: res,
      buy_plan_price: buyP,
      soft_stop_price: softS,
      hard_stop_price: hardS,
      target_price: targetP,
    },
  });
  toast(`已将 ${name}(${code}) 加入「重点盯盘」`);
  loadWatchlist();
};

// ---------------- 3. 看图与盯盘 + 联动计算器 ----------------
window.jumpToChart = function (code, tradeId = null) {
  state.nextTrade = tradeId;
  state.currentCode = String(code).padStart(6, "0");
  switchPage("chart");
};

async function loadWatchlist() {
  const res = await api("/api/watchlist");
  state.watchlist = res.items || [];
  state.watchlistConfirmed = true;
  renderWatchCounts();
  renderPlanReminder();
  if (state.watchTab === "focus" && !state.watchlist.some((w) => w.status === "focus") && state.watchlist.length > 0) {
    state.watchTab = "all";
    document.querySelectorAll(".watch-tab").forEach((x) => x.classList.toggle("active", x.dataset.wtab === "all"));
  }
  renderWatchlist();
}

window.removeWatchItem = async function (ev, code, name) {
  ev.stopPropagation();
  await api(`/api/watchlist/${code}`, { method: "DELETE" });
  toast(`已从观察池移除 ${name}`);
  loadWatchlist();
};

function renderWatchlist() {
  const box = $("watchListContainer");
  if (state.watchTab === "dynamic") {
    const disc = state.discovery || {};
    const {events,s1,tail:tailV2,confirmed} = dynamicLists(state.discoveryConfirmed ? disc : {});
    if (!events.length && !s1.length && !tailV2.length) {
      box.innerHTML = `<div class="muted" style="padding:18px;text-align:center;font-size:12px">${confirmed?"今日暂无已展示的动态候选。":"尚无可确认的当日扫描结果。"}<br/>自动扫描与星标、持仓巡检独立运行。</div>`;
      return;
    }
    const statusMap = {
      shadow_ready: { cls: "badge-yellow", lbl: "拟推送(观察模式)" },
      sent: { cls: "badge-green", lbl: "平台已接受" },
      local_only: { cls: "badge-blue", lbl: "仅本地(无外发通道)" },
      pending: { cls: "badge-blue", lbl: "待发送" },
      cash_conflict_standby: { cls: "badge-yellow", lbl: "资金互斥备选" },
      observed: { cls: "badge-gray", lbl: "仅本地观察" },
      cancelled: { cls: "badge-gray", lbl: "已取消" },
      failed: { cls: "badge-red", lbl: "发送失败" },
      unknown: { cls: "badge-yellow", lbl: "结果未知" },
    };
    let html = "";
    if (events.length) {
      html += events
        .map((ev) => {
          const st = statusMap[ev.status] || { cls: "badge-gray", lbl: ev.status || "观察" };
          const canDismiss = !ev.cash_released && Number(ev.reserved_cash || 0) > 0 && ["shadow_ready", "sent", "local_only", "pending", "unknown"].includes(ev.status);
          return `
          <div class="watch-item ${ev.code === state.currentCode ? "active" : ""}" style="flex-direction:column;align-items:stretch;gap:4px" onclick="openStockChart('${ev.code}')">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:4px">
              <span style="font-weight:600;font-size:12.5px">${esc(ev.name)} <span class="num muted" style="font-weight:400">${ev.code}</span></span>
              <span class="badge ${st.cls}" style="font-size:10px;padding:1px 5px">${st.lbl}</span>
            </div>
            <div class="num muted" style="font-size:11px">
              买≤${Number(ev.max_buy_price || ev.buy_price || 0).toFixed(2)} ｜ 止损 ${Number(ev.hard_stop || 0).toFixed(2)} ｜ 目标 ${Number(ev.target_price || 0).toFixed(2)} ｜ 净比 ${Number(ev.exact_rr || 0).toFixed(2)}
            </div>
            ${ev.reject_reason ? `<div style="font-size:11px;color:#b45309">${esc(ev.reject_reason)}</div>` : ""}
            ${canDismiss ? `<div style="display:flex;justify-content:flex-end"><button class="btn btn-sm" style="height:22px;font-size:11px" onclick="dismissDiscoverySignal(event,'${esc(ev.signal_id)}')">放弃并释放 ${Number(ev.reserved_cash).toFixed(0)}元占位</button></div>` : ""}
          </div>`;
        })
        .join("");
    }
    if (s1.length) {
      html += `<div class="muted" style="padding:6px 10px;font-size:11px;background:#f8fafc;border-top:1px solid var(--border)">阶段一回踩追踪（${s1.length}只，待3根完整分钟线企稳）</div>`;
      html += s1
        .slice(0, 10)
        .map(
          (c) => `
          <div class="watch-item ${c.code === state.currentCode ? "active" : ""}" onclick="openStockChart('${c.code}')">
            <div>
              <div style="font-weight:600;font-size:12.5px">${esc(c.name)} <span class="num muted">${c.code}</span></div>
              <div class="muted" style="font-size:11px">${esc(c.stage2_reason || "等待1分钟企稳")}</div>
            </div>
            <div style="text-align:right">
              <div class="num" style="font-weight:600">${Number(c.price || 0).toFixed(2)}</div>
              <div class="num ${chgCls(c.chg_pct)}" style="font-size:11px">${fmtSigned(c.chg_pct, "%")}</div>
            </div>
          </div>`
        )
        .join("");
    }
    if (tailV2.length) {
      html += `<div class="muted" style="padding:6px 10px;font-size:11px;background:#eff6ff;border-top:1px solid var(--border)">V2.1 尾盘预览（${tailV2.length}只，须收盘后确认）</div>`;
      html += tailV2
        .slice(0, 8)
        .map(
          (c) => `
          <div class="watch-item ${c.code === state.currentCode ? "active" : ""}" onclick="openStockChart('${c.code}')">
            <div><div style="font-weight:600;font-size:12.5px">${esc(c.name)}</div><div class="num muted" style="font-size:11px">${c.code}</div></div>
            <div class="num" style="font-weight:600">${Number(c.price || 0).toFixed(2)}</div>
          </div>`
        )
        .join("");
    }
    box.innerHTML = html;
    return;
  }

  let list = state.watchlist;
  if (state.watchTab === "focus") list = list.filter((w) => w.status === "focus");
  else if (state.watchTab === "holding") list = list.filter((w) => w.status === "holding");

  if (!list.length) {
    box.innerHTML = `<div class="muted" style="padding:20px;text-align:center;font-size:12px">当前分组为空。<br/>可在「策略选股」点 ★ 加入重点盯盘，或顶部直接搜代码看图。</div>`;
    return;
  }
  box.innerHTML = list
    .map((w) => {
      const openP = Number(w.open || 0);
      const prevC = Number(w.prev_close || 0);
      const openPct = openP > 0 && prevC > 0 ? ((openP / prevC - 1) * 100) : 0;
      const highOpenVoid = w.status === "focus" && openPct > 3.0;
      return `
      <div class="watch-item ${w.code === state.currentCode ? "active" : ""}" style="${highOpenVoid ? "opacity:0.65" : ""}" onclick="openStockChart('${w.code}',false,${w.trade_id || (w.status==='focus' ? -1 : 'null')})">
        <div>
          <div style="font-weight:600;font-size:13px">${esc(w.name)} ${w.status === "focus" ? "★" : ""} ${highOpenVoid ? `<span class="badge badge-red" style="font-size:10px;padding:1px 5px">高开+${openPct.toFixed(1)}%弃</span>` : ""}</div>
          <div class="num muted" style="font-size:11px">${w.code} · ${w.trade_id ? "#"+w.trade_id+" 硬止损 "+w.hard_stop_price : esc(w.sector || "主板")}</div>
        </div>
        <div style="display:flex;align-items:center;gap:6px">
          <div style="text-align:right">
            <div class="num" style="font-weight:600">${Number(w.price || 0).toFixed(2)}</div>
            <div class="num ${chgCls(w.chg_pct)}" style="font-size:11px">${fmtSigned(w.chg_pct, "%")}</div>
          </div>
          ${w.status !== "holding" ? `<button class="btn btn-sm" style="height:22px;padding:0 5px;border:none;color:var(--text-muted)" title="移出观察池" onclick="removeWatchItem(event,'${w.code}','${esc(w.name)}')">×</button>` : ""}
        </div>
      </div>`;
    })
    .join("");
}

function stopChartLiveLoop() {
  if (state.chartLiveTimer) {
    clearInterval(state.chartLiveTimer);
    state.chartLiveTimer = null;
  }
}

function startChartLiveLoop() {
  stopChartLiveLoop();
  state.chartLiveTimer = setInterval(() => {
    if (state.page !== "chart" || document.hidden) return;
    const isOpen = !!state.overview?.market?.session?.is_open;
    if (isOpen) {
      refreshCurrentChartLive(true);
    }
  }, 5000);
}

function renderQuoteHeaderAndOrderbook(ob) {
  if (!ob || !ob.quote) return;
  state.currentOrderbook = ob;
  const q = ob.quote;
  const prevC = Number(q.prev_close || q.price || 0);
  const priceCls = q.chg_pct >= 0 ? "up" : "down";

  if (q.price > 0) {
    $("cStockPrice").textContent = Number(q.price).toFixed(2);
    $("cStockPrice").className = `num ${priceCls}`;
    const chgYuan = q.chg != null ? `${Number(q.chg) >= 0 ? "+" : ""}${Number(q.chg).toFixed(2)}` : "";
    $("cStockChg").textContent = `${chgYuan} (${fmtSigned(q.chg_pct, "%")})`;
    $("cStockChg").className = `num ${priceCls}`;
  }

  // Broker header stats bar
  const pCls = (v) => (v > prevC + 0.001 ? "up" : v < prevC - 0.001 ? "down" : "");
  $("qsHigh").textContent = q.high > 0 ? q.high.toFixed(2) : "--";
  $("qsHigh").className = pCls(q.high);
  $("qsLow").textContent = q.low > 0 ? q.low.toFixed(2) : "--";
  $("qsLow").className = pCls(q.low);
  $("qsOpen").textContent = q.open > 0 ? q.open.toFixed(2) : "--";
  $("qsOpen").className = pCls(q.open);
  $("qsTurnover").textContent = fmtTurnover(q.turnover);
  $("qsVratio").textContent = q.v_ratio != null ? Number(q.v_ratio).toFixed(2) : "--";
  $("qsAmount").textContent = q.amount_yi > 0 ? `${Number(q.amount_yi).toFixed(2)}亿` : "--";
  $("qsFloatCap").textContent = q.float_cap_yi != null ? `${Number(q.float_cap_yi).toFixed(1)}亿` : "--";
  $("qsPe").textContent = q.pe_ttm != null ? Number(q.pe_ttm).toFixed(2) : "--";

  // 统一顶部栏与右下角卡片的真实换手率 / 量比口径
  if (state.currentDetail?.indicators && state.currentDetail.code === ob.code) {
    if (q.turnover != null && q.turnover > 0) state.currentDetail.indicators.turnover = Number(q.turnover);
    if (q.v_ratio != null && q.v_ratio > 0) state.currentDetail.indicators.v_ratio = Number(q.v_ratio);
    if ($("mRealTurnover")) {
      const ind = state.currentDetail.indicators;
      const vrText = ind.v_ratio != null ? Number(ind.v_ratio).toFixed(2) : "--";
      $("mRealTurnover").textContent = `${fmtTurnover(ind.turnover)} / ${vrText}`;
    }
  }

  // Live refresh badge
  const isOpen = !!state.overview?.market?.session?.is_open;
  const liveBadge = $("cLiveBadge");
  if (liveBadge) {
    if (isOpen && ob.is_live) {
      liveBadge.className = "badge badge-green";
      liveBadge.textContent = `● 盘中5s实时刷新 (${ob.fetched_at || q.time || ""})`;
    } else if (ob.is_live) {
      liveBadge.className = "badge badge-blue";
      liveBadge.textContent = `已收盘 · 历史收盘盘口 (${q.date || ""} ${q.time || ""})`;
    } else {
      liveBadge.className = "badge badge-gray";
      liveBadge.textContent = "离线/演示数据";
    }
  }

  // 5-Level Order Book (卖5~卖1 / 买1~买5 + latest 4 ticks)
  const asks = ob.asks || [];
  const bids = ob.bids || [];
  const ticks = ob.ticks || [];
  const maxLot = Math.max(1, ...asks.map((x) => x.lots || 0), ...bids.map((x) => x.lots || 0));
  const askSum = asks.reduce((a, b) => a + (b.lots || 0), 0);
  const bidSum = bids.reduce((a, b) => a + (b.lots || 0), 0);
  const bidPct = askSum + bidSum > 0 ? Math.round((bidSum / (askSum + bidSum)) * 100) : 50;

  const obFiveEl = $("obBodyFive");
  if (!asks.length && !bids.length) {
    obFiveEl.innerHTML = `<div class="muted" style="text-align:center;padding:24px 0">暂无五档盘口数据</div>`;
  } else {
    const renderLevelRow = (item, kind) => {
      const w = Math.min(100, Math.round(((item.lots || 0) / maxLot) * 100));
      const c = item.price > prevC + 0.001 ? "up" : item.price < prevC - 0.001 ? "down" : "muted";
      return `
        <div class="ob-row num">
          <div class="ob-bar ${kind}" style="width:${w}%"></div>
          <span class="muted">${item.level}</span>
          <span class="${c}" style="font-weight:600">${item.price > 0 ? item.price.toFixed(2) : "--"}</span>
          <span style="text-align:right;color:var(--text-main)">${item.lots || 0}</span>
        </div>`;
    };
    const miniTicks = ticks.slice(0, 5).map((tk) => {
      const sCls = tk.side === "B" ? "up" : tk.side === "S" ? "down" : "muted";
      const pc = tk.price > prevC + 0.001 ? "up" : tk.price < prevC - 0.001 ? "down" : "";
      return `
        <div class="tick-row num">
          <span class="muted">${esc(tk.time)}</span>
          <span class="${pc}" style="font-weight:600">${tk.price.toFixed(2)}</span>
          <span class="${sCls}" style="text-align:right">${tk.lots}</span>
          <span class="${sCls}" style="font-weight:700">${tk.side === "B" ? "B" : tk.side === "S" ? "S" : ""}</span>
        </div>`;
    }).join("");

    obFiveEl.innerHTML = `
      ${asks.map((a) => renderLevelRow(a, "ask")).join("")}
      <div class="ob-ratio-bar" title="委买占比 ${bidPct}% / 委卖占比 ${100 - bidPct}%">
        <div style="width:${bidPct}%;background:#dc2626"></div>
        <div style="width:${100 - bidPct}%;background:#16a34a"></div>
      </div>
      ${bids.map((b) => renderLevelRow(b, "bid")).join("")}
      <div class="ob-divider">
        <div class="muted" style="font-size:11px;margin-bottom:2px;display:flex;justify-content:space-between">
          <span>最新成交</span><span>委买 ${bidPct}%</span>
        </div>
        ${miniTicks || `<div class="muted" style="text-align:center;font-size:11px;padding:6px 0">暂无成交明细</div>`}
      </div>
    `;
  }

  // Full Tick Trades Tab (最新 20 笔逐笔成交明细)
  const obTicksEl = $("obBodyTicks");
  if (!ticks.length) {
    obTicksEl.innerHTML = `<div class="muted" style="text-align:center;padding:24px 0">暂无当日成交明细</div>`;
  } else {
    obTicksEl.innerHTML = `
      <div class="tick-row muted" style="font-size:11px;border-bottom:1px solid var(--border);padding-bottom:4px;margin-bottom:3px">
        <span>时间</span><span>成交价</span><span style="text-align:right">手数</span><span>向</span>
      </div>
      ${ticks
        .map((tk) => {
          const sCls = tk.side === "B" ? "up" : tk.side === "S" ? "down" : "muted";
          const pc = tk.price > prevC + 0.001 ? "up" : tk.price < prevC - 0.001 ? "down" : "";
          return `
            <div class="tick-row num">
              <span class="muted">${esc(tk.time)}</span>
              <span class="${pc}" style="font-weight:600">${tk.price.toFixed(2)}</span>
              <span class="${sCls}" style="text-align:right">${tk.lots}</span>
              <span class="${sCls}" style="font-weight:700">${tk.side === "B" ? "B" : tk.side === "S" ? "S" : "-"}</span>
            </div>`;
        })
        .join("")}
    `;
  }
}

async function refreshCurrentChartLive(silent = false) {
  const code = state.currentCode, generation=chartGeneration;
  if (!code) return;
  try {
    const ob = await api(`/api/stocks/${code}/orderbook`);
    if (code !== state.currentCode || generation!==chartGeneration) return;
    chartCoach.refresh(code,generation);
    renderQuoteHeaderAndOrderbook(ob);

    // Live-update current chart canvas according to active period
    if (state.chartPeriod === "intraday") {
      await loadIntradayForCurrent();
      if (state.chart) state.chart.setMode("intraday");
    } else if (state.chartPeriod === "fiveday") {
      await loadFiveDayForCurrent();
      if (state.chart) state.chart.setMode("intraday");
    } else if (/^(1|3|5|15|30|60)m$/.test(state.chartPeriod)) {
      const period = state.chartPeriod;
      const response = await api(`/api/stocks/${code}/minute-bars?period=${period}`);
      if (generation !== chartGeneration || state.currentCode !== code || state.chartPeriod !== period) return;
      if (response.bars?.length && state.chart) state.chart.setKlineData(response.bars, null, null, true);
    } else if (state.chartPeriod === "day" && ob.is_live && ob.quote?.price > 0 && state.currentDetail?.bars?.length) {
      // Seamlessly patch today's candle on the daily K-line canvas (real-time live candle!)
      const q = ob.quote;
      const bars = state.currentDetail.bars;
      const last = bars[bars.length - 1];
      if (q.date && last && last.date === q.date) {
        last.open = q.open || last.open;
        last.high = Math.max(last.high, q.high || q.price);
        last.low = Math.min(last.low, q.low || q.price);
        last.close = q.price;
        if (q.volume > 0) last.volume = q.volume;
        if (state.chart) state.chart.render();
      }
    }
    if (!silent) toast(`已刷新 ${ob.quote?.name || code} 最新盘口与行情`);
  } catch (e) {
    if (!silent) toast("刷新行情失败：" + e.message);
  }
}

async function switchChartPeriod(period) {
  state.chartPeriod = period;
  document.querySelectorAll("#chartPeriodGroup .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.period === period);
  });
  const isKline = period === "day" || period === "week" || period === "month";
  $("subChartToggleGroup").style.display = isKline ? "inline-flex" : "none";

  if (!state.chart) {
    state.chart = new AStockChart($("mainChartCanvas"), $("chartHud"));
  }
  const _minPeriods = new Set(["1m", "3m", "5m", "15m", "30m", "60m"]);
  if (period === "intraday") {
    await loadIntradayForCurrent();
    state.chart.setMode("intraday");
    await recalculateAndDrawLines();
  } else if (period === "fiveday") {
    await loadFiveDayForCurrent();
    state.chart.setMode("intraday");
    await recalculateAndDrawLines();
  } else if (_minPeriods.has(period)) {
    const mRes = await api(`/api/stocks/${state.currentCode}/minute-bars?period=${period}`);
    if (mRes.code !== state.currentCode || state.chartPeriod !== period) return;
    if (mRes.unavailable_reason) toast(mRes.unavailable_reason);
    const maEmpty = { ma5: [], ma10: [], ma20: [], ma30: [], ma60: [], vma5: [], vma10: [] };
    state.chart.setKlineData(mRes.bars || [], maEmpty, { dif: [], dea: [], hist: [] }, false);
    state.chart.setMode("kline");
    await recalculateAndDrawLines();
  } else {
    const detail = await api(`/api/stocks/${state.currentCode}/detail?period=${period}`);
    if (detail.code !== state.currentCode) return;
    state.currentDetail = detail;
    if ($("holdingPreview").dataset.code !== detail.code) {
      $("holdingPreview").dataset.code=detail.code;
      $("addPrice").value=Number(detail.indicators.close).toFixed(2);
      $("addHard").value="";
      $("addPreviewResult").textContent="填写新增批次参数后试算。";
    }
    chartCoach.refresh(detail.code,chartGeneration);
    state.chart.setKlineData(detail.bars, detail.ma, detail.macd, false);
    state.chart.setMode("kline");
    await recalculateAndDrawLines();
  }
}

window.switchChartBottomTab = function (tab) {
  const valid = ["forecast", "daily4", "coach", "verify"].includes(tab) ? tab : "forecast";
  window._chartBottomTab = valid;
  try { localStorage.setItem("chartBottomTab", valid); } catch (_) {}
  document.querySelectorAll("#chartBottomDock .dock-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.dockTab === valid);
  });
  const map = { forecast: "dockPaneForecast", daily4: "dockPaneDaily4", coach: "dockPaneCoach", verify: "dockPaneVerify" };
  Object.entries(map).forEach(([k, id]) => {
    const p = $(id);
    if (p) p.classList.toggle("active", k === valid);
  });
  if (valid === "forecast" && window.trajectoryView && typeof trajectoryView.redraw === "function") {
    setTimeout(() => trajectoryView.redraw(), 30);
  } else if (valid === "daily4" && window.dailyForecastView && typeof dailyForecastView.drawChart === "function") {
    setTimeout(() => dailyForecastView.drawChart(), 30);
  }
};

let chartGeneration = 0, _calcDebounceTimer = null;
let chartAbort;
window.openStockChart = async function (code, forceResetPlan = false, tradeId = null) {
  const prevCode = state.currentCode;
  const generation = ++chartGeneration;
  stopChartLiveLoop();
  chartAbort?.abort();
  chartAbort = new AbortController();
  clearTimeout(_calcDebounceTimer);
  ++_calcReqSeq;
  state.currentDetail = state.lastCalcResult = state.selectedTrade = null;
  chartCoach.clear();
  state.currentCode = String(code).padStart(6, "0");
  const isSameStock = prevCode === state.currentCode;
  renderWatchlist();
  try {
    const kPeriod = state.chartPeriod === "week" || state.chartPeriod === "month" ? state.chartPeriod : "day";
    const [detail, ob] = await Promise.all([
      api(`/api/stocks/${state.currentCode}/detail?period=${kPeriod}`),
      api(`/api/stocks/${state.currentCode}/orderbook`),
    ]);
    if (generation !== chartGeneration) return;
    state.currentDetail = detail;
    chartCoach.refresh(detail.code,chartGeneration);
    if (window.trajectoryView) trajectoryView.load(detail.code);
    if (window.dailyForecastView) dailyForecastView.load(detail.code);
    loadChartAbResearchStrip(detail.code, generation);

    $("cStockName").textContent = detail.name;
    $("cStockCode").textContent = detail.code;
    $("cStockSector").textContent = detail.sector;
    $("cStockPrice").textContent = detail.indicators.close.toFixed(2);
    $("cStockPrice").className = `num ${chgCls(detail.indicators.chg_pct)}`;
    $("cStockChg").textContent = fmtSigned(detail.indicators.chg_pct, "%");
    $("cStockChg").className = `num ${chgCls(detail.indicators.chg_pct)}`;

    renderQuoteHeaderAndOrderbook(ob);

    const emPrefix = detail.code.startsWith("6") ? "SH" : "SZ";
    $("btnOpenF10").href = `https://emweb.securities.eastmoney.com/pc_hsf10/pages/index.html?type=web&code=${emPrefix}${detail.code}`;

    const watch = state.watchlist.find(w => w.code === detail.code && w.status === "focus");
    const batches = detail.holdings || [];
    const trade = !forceResetPlan && (tradeId ? batches.find(t => t.id === tradeId) : batches[0]);
    const existing = trade ? {...trade,status:"holding",buy_plan_price:trade.buy_price,
      soft_stop_price:trade.soft_stop,hard_stop_price:trade.hard_stop} : watch;
    state.selectedTrade = trade || null;
    $("btnStarStock").textContent = watch ? "★ 取消星标" : "☆ 加入重点盯盘";
    $("updatePosition").hidden = !trade;
    const origin = trade ? "实际持仓 #" + trade.id + " · " + trade.shares + " 股，修改仅作试算"
      : !forceResetPlan && watch ? "星标计划 · 修改仅作试算" : "临时试算";
    $("planOrigin").textContent = origin + " ｜ 行情 " + (detail.quote_time || "日线 " + detail.indicators.date)
      + " ｜ 收盘确认 " + (detail.confirmed_close_date || "待核")
      + (watch ? " ｜ 星标保存 " + watch.updated_at : "");
    for (const t of batches) {
      const b = document.createElement("button");
      b.className = "btn btn-sm";
      b.textContent = "#" + t.id + " 硬止损 " + t.hard_stop;
      b.onclick = () => openStockChart(detail.code,false,t.id);
      $("planOrigin").append(b);
    }
    if (watch && trade) {
      const b = document.createElement("button");
      b.className = "btn btn-sm";
      b.textContent = "查看星标计划";
      b.onclick = () => openStockChart(detail.code,false,-1);
      $("planOrigin").append(b);
    }


    renderHealthLights(detail.lights);

    const acct = state.settings?.account || state.overview?.account || { max_risk_yuan: 80 };
    const useSavedPlan = !forceResetPlan
      && existing
      && ["focus", "holding"].includes(existing.status)
      && Number(existing.buy_plan_price || 0) > 0;
    const initBuy = useSavedPlan ? Number(existing.buy_plan_price) : detail.plan.buy_price;
    const initSoft = (useSavedPlan && Number(existing.soft_stop_price || 0) > 0) ? Number(existing.soft_stop_price) : detail.plan.soft_stop;
    const initHard = (useSavedPlan && Number(existing.hard_stop_price || 0) > 0) ? Number(existing.hard_stop_price) : detail.plan.hard_stop;
    const initTarget = (useSavedPlan && Number(existing.target_price || 0) > 0) ? Number(existing.target_price) : detail.plan.target_price;

    $("calcMaxRisk").value = acct.max_risk_yuan ?? 80;
    $("calcBuyPrice").value = initBuy.toFixed(2);
    $("calcSoftStop").value = initSoft.toFixed(2);
    $("calcHardStop").value = initHard.toFixed(2);
    $("calcTargetPrice").value = initTarget.toFixed(2);
    const initShares = trade ? trade.shares : detail.plan.rec_shares;
    $("calcShares").value = initShares > 0 ? initShares : "";
    $("calcShares").placeholder = initShares > 0 ? "100" : "0（无可行手数，按1手试算）";

    if (!state.chart) {
      state.chart = new AStockChart($("mainChartCanvas"), $("chartHud"));
    }
    const _minPeriodsOpen = new Set(["1m", "3m", "5m", "15m", "30m", "60m"]);
    if (state.chartPeriod === "intraday") {
      await loadIntradayForCurrent();
      state.chart.setMode("intraday");
    } else if (state.chartPeriod === "fiveday") {
      await loadFiveDayForCurrent();
      state.chart.setMode("intraday");
    } else if (_minPeriodsOpen.has(state.chartPeriod)) {
      const mRes = await api(`/api/stocks/${state.currentCode}/minute-bars?period=${state.chartPeriod}`);
      const maEmpty = { ma5: [], ma10: [], ma20: [], ma30: [], ma60: [], vma5: [], vma10: [] };
      state.chart.setKlineData(mRes.bars || [], maEmpty, { dif: [], dea: [], hist: [] }, isSameStock);
      state.chart.setMode("kline");
    } else {
      state.chart.setKlineData(detail.bars, detail.ma, detail.macd, isSameStock);
      state.chart.setMode("kline");
    }
    if (generation !== chartGeneration) return;
    await recalculateAndDrawLines({ autoApplyShares: useSavedPlan && !trade });
    if (generation !== chartGeneration) return;
    refreshCalcActiveMonitorBar(state.currentCode);
    startChartLiveLoop();
  } catch (e) {
    if (generation === chartGeneration) toast("加载股票详情失败：" + e.message);
  }
};

function renderHealthLights(lights) {
  $("healthLightsStrip").innerHTML = (lights || [])
    .map(
      (l) => `
      <div class="light-pill">
        <div class="light-pill-head"><span class="dot ${l.color}"></span>${esc(l.label)}</div>
        <div class="light-pill-desc">${esc(l.desc)}</div>
      </div>`
    )
    .join("");
}

async function loadIntradayForCurrent() {
  const intra = await api(`/api/stocks/${state.currentCode}/intraday`);
  state.currentIntraday = intra;
  if (state.chart) {
    state.chart.setIntradayData(intra);
  }
}

async function loadFiveDayForCurrent() {
  const fd = await api(`/api/stocks/${state.currentCode}/fiveday`);
  state.currentIntraday = fd;
  if (state.chart) {
    state.chart.setIntradayData(fd);
  }
}

let _calcReqSeq = 0;

async function recalculateAndDrawLines(opts = {}) {
  renderPlanReminder();
  const autoApplyShares = !!opts.autoApplyShares;
  const buyRaw = $("calcBuyPrice").value.trim();
  const softRaw = $("calcSoftStop").value.trim();
  const hardRaw = $("calcHardStop").value.trim();
  const targetRaw = $("calcTargetPrice").value.trim();
  const sharesRaw = $("calcShares").value.trim();
  const riskRaw = $("calcMaxRisk").value.trim();

  const buyPrice = buyRaw === "" ? 0 : Number(buyRaw);
  const softStop = softRaw === "" ? 0 : Number(softRaw);
  const hardStop = hardRaw === "" ? 0 : Number(hardRaw);
  const targetPrice = targetRaw === "" ? 0 : Number(targetRaw);
  const rawShares = sharesRaw === "" ? null : Number(sharesRaw);
  const maxRisk = riskRaw === "" ? 80 : Number(riskRaw);

  const seq = ++_calcReqSeq;
  try {
    const res = await api("/api/calculator/evaluate", {
      method: "POST",
      body: {
        code: state.currentCode,
        buy_price: buyPrice,
        soft_stop: softStop,
        hard_stop: hardStop,
        target_price: targetPrice,
        shares: autoApplyShares ? null : rawShares,
        used_mv: state.overview ? (state.overview.used_mv || 0) : null,
        used_mv_loaded: !!state.overview,
        is_demo_data: !!state.currentDetail?.is_demo,
        account_override: { max_risk_yuan: maxRisk },
      },
    });
    if (seq !== _calcReqSeq) return; // 丢弃过期的旧请求结果，防止快打数字乱序覆盖

    if (autoApplyShares && res.rec_shares != null) {
      $("calcShares").value = res.rec_shares > 0 ? res.rec_shares : "";
      $("calcShares").placeholder = res.rec_shares > 0 ? "100" : "0（无可行手数，按1手试算）";
    }
    state.lastCalcResult = res;

    const blocked = !!res.market_blocked;
    const ok = !!res.executable;
    $("calcVerdictBox").className = `verdict-box ${ok ? "ok" : "bad"}`;
    $("calcVerdictText").textContent = "试算 · " + res.verdict;
    $("calcVerdictText").style.color = blocked ? "#991b1b" : "";
    const exactSuffix = (res.exact_rr != null && !res.rr_ok && Number(res.net_rr).toFixed(2) === Number(res.min_rr || 1.5).toFixed(2))
      ? ` (精确 ${res.exact_rr})`
      : "";
    $("calcRrText").textContent = `${Number(res.net_rr || 0).toFixed(2)}:1${exactSuffix}`;
    $("calcRrText").title = `硬止损精确净比 ${res.exact_rr ?? res.net_rr}:1 ｜ 软止损净比参考 ${res.soft_net_rr ?? "--"}:1`;
    $("calcRrText").className = `num ${ok ? "down" : "up"}`;

    const warnBox = $("calcWarningsBox");
    if (warnBox) {
      const warns = res.warnings || [];
      if (warns.length) {
        warnBox.style.display = "block";
        warnBox.innerHTML = warns.map((w) => `<div>⚠ ${esc(w)}</div>`).join("");
      } else {
        warnBox.style.display = "none";
        warnBox.innerHTML = "";
      }
    }

    // 显示或隐藏「固定止损/目标反推达标埋伏买价」一键建议条
    const idealBox = $("calcIdealBuyBox");
    if (idealBox) {
      if (res.prices_valid && !(res.risk_ok && res.rr_ok) && res.ideal_buy_price && res.ideal_buy_price < buyPrice) {
        const diffPct = ((1 - res.ideal_buy_price / buyPrice) * 100).toFixed(1);
        const shTxt = res.ideal_buy_shares ? ` · ${res.ideal_buy_shares}股` : "";
        $("calcIdealBuyText").textContent = `💡 固定止损/目标反推埋伏买价 ≤ ${Number(res.ideal_buy_price).toFixed(2)} 元（低 ${diffPct}%${shTxt}）`;
        idealBox.style.display = "flex";
      } else {
        idealBox.style.display = "none";
      }
    }

    const realBtn = $("btnBoughtRealFromCalc");
    if (realBtn) {
      realBtn.textContent = blocked ? "大盘受限（慎点）" : "记入实盘日记";
      realBtn.style.opacity = blocked ? "0.62" : "1";
    }

    const totPct = res.total_pos_pct != null ? res.total_pos_pct : res.pos_pct;
    const trialTag = res.is_trial_one_lot ? " (1手试算)" : "";
    $("mBuyAmt").textContent = `${Number(res.buy_amt || 0).toFixed(0)}元 (${res.pos_pct}% / 总${totPct}%)${trialTag}`;
    $("mTotalFee").textContent = `${Number(res.total_fee || 0).toFixed(1)}元 (${res.fee_pct}%)`;
    $("mSoftLoss").textContent = `硬 -${Number(res.hard_net_loss || 0).toFixed(2)} / 软 -${Number(res.soft_net_loss || 0).toFixed(2)}元`;
    $("mTargetProfit").textContent = `+${Number(res.target_net_profit || 0).toFixed(2)}元 (保本${res.breakeven})`;

    const discBox = $("calcDisclaimerBox");
    if (discBox) {
      const notes = [res.budget_disclaimer, res.cash_note].filter(Boolean);
      discBox.textContent = notes.join(" ");
    }

    const trailStart = Number(res.trail_start || (buyPrice * 1.06));
    if ($("mTrailStart")) {
      $("mTrailStart").textContent = `${trailStart.toFixed(2)} 元 (+6%)`;
    }
    const ind = state.currentDetail?.indicators || {};
    if ($("mRealTurnover")) {
      const vrText = ind.v_ratio != null ? Number(ind.v_ratio).toFixed(2) : "--";
      $("mRealTurnover").textContent = `${fmtTurnover(ind.turnover)} / ${vrText}`;
    }

    // 同步更新图表上方第 4 盏「扣费盈亏比与预算」体检灯，让全局视图实时一致
    if (state.currentDetail?.lights) {
      const rrLight = state.currentDetail.lights.find((l) => l.key === "rr");
      if (rrLight) {
        if (!res.prices_valid) {
          rrLight.color = "red";
          rrLight.desc = res.verdict;
        } else if (blocked) {
          rrLight.color = "red";
          rrLight.desc = `大盘限制实盘新仓（硬止损净比 ${res.net_rr}:1）`;
        } else if (ok) {
          rrLight.color = "green";
          rrLight.desc = `硬止损净比 ${res.net_rr}:1，硬止损净亏 ${res.hard_net_loss}元，推荐 ${res.rec_shares} 股`;
        } else if (!res.risk_ok) {
          rrLight.color = "red";
          rrLight.desc = `硬止损净亏 ${res.hard_net_loss}元超预算（推荐 ${res.rec_shares} 股）`;
        } else if (!res.pos_ok || !res.cash_ok) {
          rrLight.color = "red";
          rrLight.desc = res.verdict;
        } else {
          rrLight.color = "yellow";
          rrLight.desc = `硬止损精确净比 ${res.exact_rr ?? res.net_rr}:1，低于目标门槛 ${res.min_rr}:1`;
        }
        renderHealthLights(state.currentDetail.lights);
      }
    }

    // Sync horizontal reference lines directly onto K-line AND Intraday / 5-Day chart!
    if (state.chart) {
      if ($("chkShowLines").checked && buyPrice > 0) {
        const lines = [
          { label: "目标止盈", price: targetPrice, color: "#16a34a", bold: true },
          { label: "+6%移盈", price: trailStart, color: "#7c3aed", dashed: true },
          { label: "计划买价", price: buyPrice, color: "#2563eb", bold: true },
          { label: "尾盘软止损", price: softStop, color: "#d97706", bold: true },
          { label: "盘中硬止损", price: hardStop, color: "#dc2626", bold: true },
        ];
        if (ind.resistance && ind.resistance > 0) {
          lines.push({ label: "前60日高点", price: ind.resistance, color: "#94a3b8", dashed: true });
        }
        state.chart.setPriceLines(chartCoach.lines(lines));
      } else {
        state.chart.setPriceLines([]);
      }
    }
  } catch (_) {}
}

// ---------------- 4. 操盘日记（实盘 / 模拟盘双账本隔离） ----------------
async function refreshCalcActiveMonitorBar(code) {
  const bar = $("calcActiveMonitorBar");
  if (!bar || !code) return;
  try {
    const info = await api("/api/plan/active-monitor/" + encodeURIComponent(code));
    if (code !== state.currentCode) return;
    const p = info.prices || {};
    const pTxt = p.buy_price ? ` · 监控价位 买${Number(p.buy_price).toFixed(2)} / 软${Number(p.soft_stop || 0).toFixed(2)} / 硬${Number(p.hard_stop || 0).toFixed(2)} / 目${Number(p.target_price || 0).toFixed(2)}` : "";
    const upd = info.updated_at ? ` · 更新 ${esc(info.updated_at)}` : "";
    const badgeColor = info.active_source === "holding_risk" ? "#dc2626" : (info.active_source === "saved_watchlist" ? "#2563eb" : "#64748b");
    bar.innerHTML = `<span style="color:${badgeColor};font-weight:700">${esc(info.active_label)}</span>（版本 ${esc(info.plan_version || "unsaved")}${upd}）${pTxt}<br><span class="muted">${esc(info.note || "")}</span>`;
  } catch (_) {}
}

let replayRequest = 0;
async function loadTradeReplay() {
  const request = ++replayRequest;
  const acct = state.journalAccountType || "real";
  const summary = $("tradeReplaySummary"), body = $("tradeReplayBody");
  const kpiBox = $("tradeReplayKpis"), evBox = $("tradeReplayEvidenceBanner");
  summary.textContent = "正在读取当前账本及本地分钟归档…";
  body.replaceChildren();
  if (kpiBox) { kpiBox.style.display = "none"; kpiBox.innerHTML = ""; }
  if (evBox) { evBox.style.display = "none"; evBox.innerHTML = ""; }
  try {
    const data = await api("/api/portfolio/trade-replay?account_type=" + acct);
    if (request !== replayRequest || acct !== (state.journalAccountType || "real")) return;
    const ps = data.personal_summary || {};
    const rows = Array.isArray(data.rows) ? data.rows : [];

    // Compute exact realized KPIs from actual FIFO fills (gross, net, fee drag, win rate, realized R:R)
    const realizedNets = rows.map((r) => Number(r.realized_net)).filter(Number.isFinite);
    const grossSum = rows.reduce((acc, r) => acc + (Number.isFinite(Number(r.realized_gross)) ? Number(r.realized_gross) : (Number.isFinite(Number(r.realized_net)) ? Number(r.realized_net) + Number(r.total_fee || 0) : 0)), 0);
    const netSum = realizedNets.reduce((a, b) => a + b, 0);
    const feeSum = rows.reduce((acc, r) => acc + (Number.isFinite(Number(r.total_fee)) ? Number(r.total_fee) : 0), 0);
    const wins = realizedNets.filter((x) => x > 0);
    const losses = realizedNets.filter((x) => x < 0);
    const winRate = realizedNets.length ? (wins.length / realizedNets.length) * 100 : null;
    const avgWin = wins.length ? wins.reduce((a, b) => a + b, 0) / wins.length : null;
    const avgLoss = losses.length ? Math.abs(losses.reduce((a, b) => a + b, 0) / losses.length) : null;
    const realizedRR = (avgWin != null && avgLoss != null && avgLoss > 1e-6) ? (avgWin / avgLoss) : null;
    const feeDragPct = ps.fee_to_gross_profit_pct != null ? `${ps.fee_to_gross_profit_pct}%` : (grossSum > 0 ? `${((feeSum / grossSum) * 100).toFixed(1)}%` : "—");

    if (kpiBox) {
      const kpiCard = (lbl, val, sub = "") => `<div style="border:1px solid #e2e8f0;border-radius:8px;padding:7px 9px;background:#ffffff"><div class="muted" style="font-size:11px">${lbl}</div><div class="num" style="font-size:14px;font-weight:700;margin-top:2px">${val}</div>${sub ? `<div class="muted" style="font-size:10.5px;margin-top:1px">${sub}</div>` : ""}</div>`;
      kpiBox.innerHTML = [
        kpiCard("已平仓 FIFO 分配", `${data.allocation_count} 笔`, `完整三日 ${data.complete_count} / 待核 ${data.incomplete_count}`),
        kpiCard("真实胜率 / 盈亏比", `${winRate != null ? winRate.toFixed(1) + "%" : "—"} / ${realizedRR != null ? realizedRR.toFixed(2) : "—"}`, `盈 ${wins.length} 笔 / 亏 ${losses.length} 笔`),
        kpiCard("毛盈利 / 净盈利", `${grossSum.toFixed(2)} / ${netSum.toFixed(2)} 元`, `手续费 ${feeSum.toFixed(2)} 元（占毛利 ${feeDragPct}）`),
        kpiCard("早卖避跌 vs 卖出后反弹", `${ps.early_sell_avoided_drop_count ?? 0} 避跌 / ${ps.early_sell_missed_opportunity_count ?? 0} 错失`, `过早卖出 ${ps.premature_exit_count ?? 0} 笔`),
        kpiCard("原冻结硬止损执行", `触发 ${ps.frozen_stop_triggered_count ?? 0} 笔`, ps.rule_comparison_net_sum?.stop_or_breakeven_limit_t3 != null ? `反事实规则 ${Number(ps.rule_comparison_net_sum.stop_or_breakeven_limit_t3).toFixed(2)} 元` : "需完整分钟数据"),
      ].join("");
      kpiBox.style.display = "grid";
    }

    if (evBox) {
      const smallSampleWarn = (data.complete_count || 0) < 20
        ? `<span style="color:#b45309;font-weight:600"> ⚠️ 小样本提示：当前完整可复盘样本仅 ${data.complete_count || 0} 笔（不足 20 笔），个人复盘仅作行为反思参考，不可当作已验证稳定策略优势。</span><br>`
        : "";
      const attrMap = ps.personal_attribution_by_type || {};
      const attrRows = Object.entries(attrMap)
        .filter(([, v]) => v && Number(v.count || 0) > 0)
        .map(([, v]) => `<tr>
          <td><b>${esc(v.label || v.type)}</b></td>
          <td class="num">${v.count} 笔</td>
          <td class="num">${v.win_rate_pct != null ? Number(v.win_rate_pct).toFixed(1) + "%" : "--"}</td>
          <td class="num ${Number(v.net_pnl_sum || 0) >= 0 ? "up" : "down"}">${Number(v.net_pnl_sum || 0).toFixed(2)} 元</td>
          <td class="num">${Number(v.fee_sum || 0).toFixed(2)} 元</td>
          <td class="num">${v.avg_net_pct != null ? Number(v.avg_net_pct).toFixed(2) + "%" : "--"}</td>
        </tr>`).join("");
      const attrHtml = attrRows
        ? `<div style="margin-top:8px"><b>个人交易六类归因对照（仅基于本机真实账本，样本不足时不可推论为规律）</b><div class="table-wrap" style="margin-top:4px"><table><thead><tr><th>交易类型</th><th>笔数</th><th>胜率</th><th>合计净盈亏</th><th>手续费</th><th>均值收益率</th></tr></thead><tbody>${attrRows}</tbody></table></div></div>`
        : "";
      evBox.innerHTML = `${smallSampleWarn}<b>四类证据严格分离</b>：① <b>真实成交结果</b>（毛/净盈亏、实际费用与已冻结硬止损）；② <b>反事实规则研究</b>（保本/止损、利润保护及补仓前后费用/亏损/尾部风险对照，含 T+1 与跌停限制）；③ <b>日线触价统计</b>（仅表示行情到价，不等于必然成交）；④ <b>真实分钟先触顺序</b>（缺少完整 1 分钟数据时如实标为缺失，绝不伪造买入日浮盈亏或先触顺序）。${attrHtml}`;
      evBox.style.display = "block";
    }

    const feePctTxt = ps.fee_to_gross_profit_pct != null ? ` · 手续费/毛利 ${ps.fee_to_gross_profit_pct}%` : "";
    const earlyTxt = ps.status === "ok"
      ? ` · 早卖避跌 ${ps.early_sell_avoided_drop_count ?? 0} / 错失 ${ps.early_sell_missed_opportunity_count ?? 0} · 触发冻结止损 ${ps.frozen_stop_triggered_count ?? 0} 笔`
      : "";
    const diagTxt = ps.status === "ok"
      ? ` 【个人交易规律(自${ps.since_date || "2026-12-15"})】完整 ${ps.complete_allocations} 笔 · 实际净盈亏 ${Number(ps.actual_realized_net_sum).toFixed(2)} 元 · 胜率 ${(ps.actual_win_rate * 100).toFixed(1)}%${feePctTxt} · 过早卖出 ${ps.premature_exit_count} 笔${earlyTxt} · 因果保本/止损规则 ${Number(ps.rule_comparison_net_sum?.stop_or_breakeven_limit_t3 || 0).toFixed(2)} 元 · 建议：${(ps.improvement_directions || []).join(" ")}`
      : (ps.note ? ` 【个人复盘】${ps.note}` : "");
    summary.textContent = `FIFO 分配 ${data.allocation_count} 条，完整三日 ${data.complete_count} 条（${data.distinct_buys} 次买入 / ${data.independent_buy_dates} 个买入日），完整样本触价 ${data.touch_count} 条；待核 ${data.incomplete_count} 条。${diagTxt} ${data.note}`;
    const px = (v) => (Number.isFinite(v) ? v.toFixed(2) : "—");
    const dayCell = (d) => {
      if (d?.status !== "complete") return "分钟数据缺失（未伪造）";
      const gp = d.gap_vs_prev_close_pct != null ? `${d.gap_vs_prev_close_pct >= 0 ? "+" : ""}${d.gap_vs_prev_close_pct.toFixed(2)}%` : "未知";
      const gb = d.gap_vs_breakeven_pct != null ? `${d.gap_vs_breakeven_pct >= 0 ? "+" : ""}${d.gap_vs_breakeven_pct.toFixed(2)}%` : "未知";
      const ld = d.limit_down_locked_bars > 0 ? `<br><span style="color:#dc2626">跌停锁仓 ${d.limit_down_locked_bars}m</span>` : "";
      return esc(d.day) + `<br>开vs昨收 ${gp} / vs保本 ${gb}<br>高 ` + px(d.high) + " (" + esc(d.high_time) + ") / 低 " + px(d.low) + "<br>" +
        (d.touch ? "触价 " + esc(d.first_touch_time) : "未触及") + "<br>高点净益估算 " + px(d.high_net_estimate) + " / 低点 " + px(d.low_net_estimate) + ld;
    };
    const bLbl = { hit_breakeven_first: "先触保本", hit_stop_first: "先触硬止损", both_same_bar_unknown: "同根未知", neither: "均未触及", data_insufficient: "分钟缺失" };
    const simCell = (r) => {
      const s = r.rule_simulations || {};
      const lines = [];
      const ca = r.case_analysis || null;
      if (ca) {
        const abTag = ca.personal_trade_type_label || ca.pre_buy_ab_label || "";
        const l5Txt = ca.pre_buy_l5 != null ? ` · 买前L5 ${px(ca.pre_buy_l5)} (${ca.buy_dist_to_l5_pct != null ? (ca.buy_dist_to_l5_pct >= 0 ? "+" : "") + Number(ca.buy_dist_to_l5_pct).toFixed(1) + "%" : "--"})` : "";
        lines.push(`<b>[归因]</b> ${esc(abTag)}${l5Txt}`);
        if (ca.pre_buy_stabilization_note) lines.push(`<span class="muted">${esc(ca.pre_buy_stabilization_note)}</span>`);
        if (Array.isArray(ca.plan_execution_notes) && ca.plan_execution_notes.length) {
          lines.push(`<span class="muted">${esc(ca.plan_execution_notes.slice(0, 2).join("；"))}</span>`);
        }
      }
      const bd = r.buy_day_intraday || {};
      if (bd.status === "complete") {
        lines.push(`买入日浮盈 ${bd.max_float_gain_pct >= 0 ? "+" : ""}${Number(bd.max_float_gain_pct).toFixed(2)}% / 浮亏 ${Number(bd.max_float_loss_pct).toFixed(2)}%`);
      } else {
        lines.push(`买入日分钟缺失（未伪造浮盈亏）`);
      }
      if (r.mfe_pct != null && r.mae_pct != null) lines.push(`MFE ${r.mfe_pct >= 0 ? "+" : ""}${r.mfe_pct.toFixed(2)}% / MAE ${r.mae_pct.toFixed(2)}%`);
      if (r.first_barrier_outcome && r.first_barrier_outcome !== "data_insufficient") lines.push(`分钟先碰：${bLbl[r.first_barrier_outcome] || r.first_barrier_outcome}`);
      else lines.push(`分钟先碰：无完整分钟数据（未伪造）`);
      if (s.hold_t1_close && s.hold_t1_close.net_pnl != null) lines.push(`[反事实]T+1收：${px(s.hold_t1_close.net_pnl)}元${s.hold_t1_close.limit_down_blocked ? "(跌停未成)" : ""}`);
      if (s.stop_or_breakeven_limit_t3 && s.stop_or_breakeven_limit_t3.net_pnl != null) {
        const stTag = s.stop_or_breakeven_limit_t3.exit_status === "unfillable_limit_down" ? " [跌停未成]" : (s.stop_or_breakeven_limit_t3.gap_through_stop ? " [跳空破止损]" : "");
        lines.push(`[反事实]保本/止损：${px(s.stop_or_breakeven_limit_t3.net_pnl)}元${stTag}`);
      }
      if (s.causal_profit_protection_t3 && s.causal_profit_protection_t3.net_pnl != null) lines.push(`[反事实]利润保护：${px(s.causal_profit_protection_t3.net_pnl)}元`);
      return lines.join("<br>");
    };
    body.innerHTML = rows.map((r) => {
      const feeStr = Number.isFinite(Number(r.total_fee)) ? `费 ${px(Number(r.total_fee))}` : "";
      const stopTxt = r.hard_stop_assumed
        ? `<br><span style="color:#b45309;font-size:11px">⚠ 原保护缺失(假设 ${px(r.hard_stop_ref)})</span>`
        : (r.hard_stop_ref ? `<br><span class="muted" style="font-size:11px">冻结硬止损 ${px(r.hard_stop_ref)}${r.frozen_stop_triggered ? " [已触发]" : ""}</span>` : "");
      return `<tr><td>${esc(r.code)}<br>${r.shares} 股</td><td>${esc(r.buy_date)} @ ${px(r.buy_price)}<br>${esc(r.sell_date)} @ ${px(r.sell_price)}</td><td class="num">净 ${px(r.realized_net)} 元${feeStr ? `<br><span class="muted" style="font-size:11px">${feeStr}</span>` : ""}</td><td class="num">${px(r.breakeven_estimate)}${stopTxt}</td>${r.status === "ledger_review_required" ? '<td colspan="3">成交或公司行动待核</td>' : [0, 1, 2].map((i) => "<td>" + dayCell(r.days[i]) + "</td>").join("")}<td>当日：${esc(r.same_day_after_sell_status === "verified" ? (r.same_day_after_sell_touch || "未观察到") : "待核")}<br>后续：${esc(r.after_sell_touch || (r.status === "complete" ? "未观察到" : "待核"))}${simCell(r) ? "<br><span class='muted' style='font-size:11px'>" + simCell(r) + "</span>" : ""}</td></tr>`;
    }).join("");
  } catch (error) {
    if (request === replayRequest) summary.textContent = "读取失败：" + (error.message || "请核对本地数据");
  }
}

function switchJournalLedger(acctType) {
  ++replayRequest;
  $("tradeReplayBody").replaceChildren();
  if ($("tradeReplayKpis")) $("tradeReplayKpis").style.display = "none";
  if ($("tradeReplayEvidenceBanner")) $("tradeReplayEvidenceBanner").style.display = "none";
  $("tradeReplaySummary").textContent = "已切换账本，点击计算本地复盘。";
  state.journalAccountType = acctType === "paper" ? "paper" : "real";
  const isPaper = state.journalAccountType === "paper";
  $("btnLedgerReal").classList.toggle("active", !isPaper);
  $("btnLedgerPaper").classList.toggle("active", isPaper);
  $("paperProgressBadge").style.display = isPaper ? "inline-flex" : "none";
  $("journalLedgerHint").style.display = isPaper ? "none" : "inline";
  $("btnAddJournalTrade").textContent = isPaper ? "+ 记录一笔模拟盘买入" : "+ 记录一笔实盘买入";
  $("btnAddJournalTrade").className = isPaper ? "btn btn-amber" : "btn btn-primary";
  $("btnExportJournalCsv").href = `/api/trades/export-csv?account_type=${state.journalAccountType}`;
  $("jLabelTotalPnl").textContent = isPaper ? "累计平仓净盈亏（模拟盘）" : "累计平仓净盈亏（实盘）";
  $("jLabelWinRate").textContent = isPaper ? "模拟盘胜率" : "实盘胜率";
  $("jLabelRR").textContent = isPaper ? "模拟盘真实盈亏比" : "实盘真实盈亏比";
  $("jAttrTitle").textContent = isPaper
    ? "按打法归因统计（模拟盘账本 · V1 / V2.1 策略验证）"
    : "按打法归因统计（实盘账本 · 哪种策略最适合你）";
  $("jTableTitle").textContent = isPaper ? "全部模拟盘测试记录（独立账本）" : "全部实盘交割记录";
  loadJournalPage();
}

async function loadJournalPage() {
  const acct = state.journalAccountType || "real";
  const isPaper = acct === "paper";
  const res = await api(`/api/trades?account_type=${acct}`);
  state.journalTrades = res.trades || [];
  const st = res.stats;
  const cnts = res.counts || {};

  if ($("badgeRealCount")) $("badgeRealCount").textContent = cnts.real_total ?? 0;
  if ($("badgePaperCount")) $("badgePaperCount").textContent = cnts.paper_total ?? 0;
  if ($("paperProgressBadge")) {
    const v1v = res.v1_validation || {};
    const validN = v1v.valid_closed ?? 0;
    const redN = v1v.red_light_closed ?? 0;
    const otherN = v1v.other_strategy_closed ?? 0;
    const anomN = v1v.anomalous_closed ?? 0;
    const openN = cnts.paper_open ?? st.open_count ?? 0;
    const extras = [];
    if (redN) extras.push(`红灯样本${redN}`);
    if (otherN) extras.push(`非V1=${otherN}`);
    if (anomN) extras.push(`异常${anomN}`);
    const extraTxt = extras.length ? ` · 另计 ${extras.join("/")}` : "";
    $("paperProgressBadge").textContent = `V1 有效验证进度：${validN} / 100 笔（模拟持仓 ${openN} 笔${extraTxt} · 不混实盘）`;
  }

  $("jTotalPnl").textContent = `${fmtSigned(st.total_net_pnl)} 元`;
  $("jTotalPnl").className = `stat-val num ${chgCls(st.total_net_pnl)}`;
  $("jClosedCount").textContent = `已平仓 ${st.closed_count} 笔 · 持仓中 ${st.open_count} 笔`;
  $("jWinRate").textContent = `${st.win_rate}%`;
  $("jAvgWinLoss").textContent = `均盈 +${st.avg_win}元 / 均亏 -${st.avg_loss}元`;
  $("jRealizedRR").textContent = `${st.realized_rr}:1`;
  $("jTotalFees").textContent = `${st.total_fees.toFixed(1)} 元`;

  const attrBody = $("jStrategyAttrBody");
  if (!st.by_strategy.length) {
    attrBody.innerHTML = `<tr><td colspan="5" class="muted" style="text-align:center;padding:16px">在当前【${isPaper ? "模拟盘" : "实盘"}】账本完成至少 1 笔卖出平仓后，这里会自动统计各套打法的独立胜率与盈亏。</td></tr>`;
  } else {
    attrBody.innerHTML = st.by_strategy
      .map(
        (b) => `
        <tr>
          <td><b>${esc(b.name)}</b></td>
          <td class="num">${b.count} 笔</td>
          <td class="num">${b.win_rate}%</td>
          <td class="num ${chgCls(b.net_pnl)}"><b>${fmtSigned(b.net_pnl)} 元</b></td>
          <td class="num warn-text">${b.fees.toFixed(1)} 元</td>
        </tr>`
      )
      .join("");
  }

  const tBody = $("jTradesBody");
  if (!res.trades.length) {
    tBody.innerHTML = `<tr><td colspan="9" class="muted" style="text-align:center;padding:24px">当前【${isPaper ? "模拟盘" : "实盘"}】账本还没有记录，点上方按钮或在「看图与盯盘」计算器底部一键记入。</td></tr>`;
  } else {
    tBody.innerHTML = res.trades
      .map((t) => {
        const isOpen = t.status === "open";
        const pnl = isOpen ? t.unrealized_pnl : t.net_pnl;
        const pct = isOpen ? t.unrealized_pct : t.net_pnl_pct;
        const feeTotal = Number(t.buy_fee || 0) + Number(t.sell_fee || 0);
        return `
          <tr>
            <td><span class="badge ${isOpen ? (isPaper ? "badge-yellow" : "badge-blue") : "badge-gray"}">${isOpen ? (isPaper ? "模拟持仓" : "实盘持仓") : "已平仓"}</span></td>
            <td><span class="stock-link" onclick="jumpToChart('${t.code}',${isOpen && !isPaper ? t.id : 'null'})">${esc(t.name)}</span><div class="num muted" style="font-size:11px">${t.code}</div></td>
            <td>${esc(t.strategy_name || "-")}</td>
            <td class="num">${t.buy_date}<br/><b>${Number(t.buy_price).toFixed(2)}</b> × ${t.shares}股</td>
            <td class="num">${isOpen ? `<span class="muted">${t.quote_valid ? "现价 "+Number(t.current_price).toFixed(2) : "估值待核"}<br>硬止损 ${t.hard_stop}</span>` : `${t.sell_date}<br/><b>${Number(t.sell_price).toFixed(2)}</b>`}</td>
            <td class="num">${feeTotal.toFixed(1)}元</td>
            <td class="num ${chgCls(pnl)}">${pnl == null ? "待核" : fmtSigned(pnl)+"元 / "+fmtSigned(pct,"%")}</td>
            <td style="max-width:240px;font-size:12px">
              <div><b>买：</b>${esc(t.buy_reason || "-")}</div>
              ${t.review_note ? `<div class="muted"><b>评：</b>${esc(t.review_note)}</div>` : ""}
            </td>
            <td>
              ${isOpen ? `<button class="btn btn-sm" onclick="openEditTradeModal(${t.id})">调止损</button>` : ""}
              ${isOpen ? `<button class="btn btn-sm btn-danger" onclick="openSellModal(${t.id},'${esc(t.name)}',${Number(t.current_price || t.buy_price)})">卖出</button>` : ""}
              <button class="btn btn-sm" onclick="removeTrade(${t.id})">删</button>
            </td>
          </tr>`;
      })
      .join("");
  }
}

window.openEditTradeModal = async function (id) {
  let t = (state.journalTrades || []).find((x) => Number(x.id) === Number(id))
    || (state.overview?.holdings || []).find((x) => Number(x.id) === Number(id));
  if (!t) {
    const res = await api(`/api/trades?account_type=${state.journalAccountType || "real"}`);
    t = (res.trades || []).find((x) => Number(x.id) === Number(id));
  }
  if (!t) return;
  $("et_trade_id").value = t.id;
  $("editTradeModalTitle").textContent = `调整止损/移动止盈 · ${t.name}(${t.code})`;
  $("et_soft_stop").value = Number(t.soft_stop || 0).toFixed(2);
  $("et_hard_stop").value = Number(t.hard_stop || 0).toFixed(2);
  $("et_target").value = Number(t.target_price || 0).toFixed(2);
  $("et_hold_days").value = Number(t.planned_hold_days || 5);
  $("et_reason").value = t.buy_reason || "";
  $("et_review").value = t.review_note || "";
  openModal("editTradeModalBackdrop");
};

window.openBuyModal = async function (prefill = null) {
  $("btnConfirmBuy").dataset.request = crypto.randomUUID();
  if (!state.strategies.length) {
    const r = await api("/api/strategies");
    state.strategies = r.strategies || [];
  }
  const acctType = (prefill && prefill.account_type === "paper") ? "paper" : "real";
  const isPaper = acctType === "paper";
  $("b_account_type").value = acctType;
  $("buyModalTitle").textContent = isPaper ? "记录一笔模拟盘买入（支持补录历史单）" : "记录一笔实盘买入";
  $("buyModalLedgerBadge").className = `badge ${isPaper ? "badge-yellow" : "badge-blue"}`;
  $("buyModalLedgerBadge").textContent = isPaper ? "模拟盘账本（独立统计）" : "实盘账本";
  if ($("buyModalPaperHint")) $("buyModalPaperHint").style.display = isPaper ? "block" : "none";
  $("btnConfirmBuy").textContent = isPaper ? "确认记入模拟盘" : "确认记入实盘日记";
  $("btnConfirmBuy").className = isPaper ? "btn btn-amber" : "btn btn-primary";

  const hasCustomShort = state.strategies.some((s) => s.id === "custom_ultrashort");
  const extraOpts = hasCustomShort ? "" : `<option value="custom_ultrashort">自定义超短</option>`;
  $("b_strategy").innerHTML = state.strategies.map((s) => `<option value="${s.id}">${esc(s.name)}</option>`).join("") + extraOpts;
  const todayIso = new Date().toISOString().slice(0, 10);
  $("b_time").value = $("b_fee").value = "";
  $("b_alias").value = prefill?.account_id || "default";
  $("b_origin").selectedIndex=0;
  $("b_date").max = todayIso;
  $("b_date").value = (prefill && prefill.buy_date) || todayIso;
  if (prefill) {
    $("b_code").value = prefill.code || "";
    $("b_name").value = prefill.name || "";
    $("b_price").value = prefill.buy_price || "";
    $("b_shares").value = prefill.shares != null ? prefill.shares : 100;
    $("b_soft_stop").value = prefill.soft_stop || "";
    $("b_hard_stop").value = prefill.hard_stop || "";
    $("b_target").value = prefill.target_price || "";
    $("b_strategy").value = prefill.strategy_id || state.activeStrategyId;
  } else {
    $("b_code").value = "";
    $("b_name").value = "";
    $("b_price").value = "";
    $("b_shares").value = 100;
    $("b_soft_stop").value = "";
    $("b_hard_stop").value = "";
    $("b_target").value = "";
    $("b_strategy").value = state.activeStrategyId;
  }
  const defHoldDays = state.settings?.account?.default_hold_days ?? 20;
  if ($("b_hold_days")) $("b_hold_days").value = (prefill && prefill.planned_hold_days) || defHoldDays;
  $("b_reason").value = "";
  openModal("buyModalBackdrop");
};

window.openSellModal = id => positionsView.open(id);

window.removeTrade = async function (id) {
  if (!confirm("确定删除这条交易记录吗？")) return;
  await api(`/api/trades/${id}`, { method: "DELETE" });
  toast("已删除交易记录");
  loadJournalPage();
  loadOverview();
};

// ---------------- 5. 设置与 AI ----------------
async function loadSettingsPage() {
  const res = await api("/api/settings");
  state.settings = res.settings;
  const a = state.settings.account;
  $("s_total_asset").value = a.total_asset;
  $("s_net_transfers").value = a.net_transfers || 0;
  $("s_complete").checked = !!a.ledger_complete;
  $("s_max_risk_yuan").value = a.max_risk_yuan;
  $("s_min_rr").value = a.min_rr;
  $("s_commission_wan").value = a.commission_wan;
  $("s_min_commission_5").checked = !!a.min_commission_5;
  $("s_soft_stop_pct").value = a.soft_stop_pct;
  $("s_hard_stop_pct").value = a.hard_stop_pct;
  $("s_target_pct").value = a.target_pct;
  $("s_default_hold_days").value = a.default_hold_days;

  const ai = state.settings.ai;
  $("s_ai_provider").value = ai.provider || "openai_compat";
  $("s_ai_base_url").value = ai.base_url || "";
  $("s_ai_api_key").value = ai.api_key || "";
  $("s_ai_model").value = ai.model || "";
  $("s_gemini_api_key").value = ai.gemini_api_key || "";
  $("s_gemini_model").value = ai.gemini_model || "gemini-2.5-flash";
  toggleAiProviderUI();

  const n = state.settings.notify || {};
  if ($("s_desktop_popup")) $("s_desktop_popup").checked = n.desktop_popup !== false;
  if ($("s_voice_tts")) $("s_voice_tts").checked = n.voice_tts !== false;
  if ($("s_cooldown_mode")) $("s_cooldown_mode").value = n.cooldown_mode || "30m";
  $("s_feishu_enabled").checked = !!n.feishu_enabled;
  $("s_feishu_webhook").value = n.feishu_webhook || "";
  $("s_feishu_secret").value = n.feishu_secret || "";
  $("s_feishu_keyword").value = n.feishu_keyword || "";
  $("s_dingtalk_enabled").checked = !!n.dingtalk_enabled;
  $("s_dingtalk_webhook").value = n.dingtalk_webhook || "";
  $("s_dingtalk_secret").value = n.dingtalk_secret || "";
  $("s_dingtalk_keyword").value = n.dingtalk_keyword || "";
  $("s_email_enabled").checked = !!n.email?.enabled;
  $("s_email_sender").value = n.email?.sender || "";
  $("s_email_auth_code").value = n.email?.auth_code || "";
  $("s_email_receiver").value = n.email?.receiver || "";

  const sch = state.settings.schedule || {};
  $("s_near_alert_pct").value = sch.near_alert_pct ?? 0.5;
  $("s_holding_exit_observation").checked = sch.holding_exit_observation === true;
  $("s_holding_add_observation").checked = sch.holding_add_observation === true;
  if ($("s_v1_research_signal_watch")) $("s_v1_research_signal_watch").checked = sch.v1_research_signal_watch === true;
  $("s_poll_seconds").value = sch.intraday_poll_seconds ?? 30;
  $("s_auto_start_monitor").checked = sch.auto_start_monitor !== false;
  $("s_auto_scan_enabled").checked = !!sch.auto_scan_enabled;
  $("s_auto_scan_time").value = sch.auto_scan_time || "16:30";
  const disc = state.settings.discovery || {};
  if ($("s_v1_research_enabled")) $("s_v1_research_enabled").checked = disc.v1_research_enabled !== false;
  if ($("s_v1_research_external_push")) $("s_v1_research_external_push").checked = disc.v1_research_external_push === true;
  const obsMax = Math.max(0, Number(disc.obs_daily_max_alerts ?? 0));
  if ($("s_obs_daily_max_alerts")) $("s_obs_daily_max_alerts").value = obsMax;
  if ($("s_obs_daily_max_preset")) {
    $("s_obs_daily_max_preset").value = ["0", "6", "10", "20"].includes(String(obsMax)) ? String(obsMax) : "custom";
  }
  renderResearchSwitchSummary();
  syncNotifyQuickPanel();
  loadDataInventory();
}

function renderResearchSwitchSummary() {
  const box = $("researchSwitchSummaryBox");
  if (!box) return;
  const n = state.settings?.notify || {};
  const disc = state.settings?.discovery || {};
  const pushLive = disc.push_live_enabled === true;
  const channels = [];
  if ($("s_desktop_popup")?.checked ?? (n.desktop_popup !== false)) channels.push("桌面弹窗");
  if ($("s_voice_tts")?.checked ?? (n.voice_tts !== false)) channels.push("中文语音");
  if ($("s_dingtalk_enabled")?.checked ?? !!n.dingtalk_enabled) channels.push("钉钉");
  if ($("s_feishu_enabled")?.checked ?? !!n.feishu_enabled) channels.push("飞书");
  if ($("s_email_enabled")?.checked ?? !!n.email?.enabled) channels.push("邮箱");
  const chText = channels.length ? channels.join(" / ") : "无已启用通道（仅工作台日志）";

  const v1Dyn = $("s_v1_research_enabled")?.checked ?? (disc.v1_research_enabled !== false);
  const v1Star = $("s_v1_research_signal_watch")?.checked ?? false;
  const v1Push = $("s_v1_research_external_push")?.checked ?? false;
  const hExit = $("s_holding_exit_observation")?.checked ?? false;
  const hAdd = $("s_holding_add_observation")?.checked ?? false;

  const pushConstraint = !v1Push
    ? "未勾选独立手机推送（仅页面与日志）"
    : (!pushLive ? "受动态推送总开关关闭限制（仅观察，不会外发手机）" : "受动态总开关放行 · 外部通道(" + chText + ") · 平台接受≠手机实收");

  box.innerHTML = [
    `<b>当前研究与持仓观察开关生效摘要</b>：`,
    `① 五日低点动态研究：<b>${v1Dyn ? "已启用" : "已关闭"}</b>（大盘红/黄/绿灯均独立观察，不占正式额度）`,
    `② 五日低点重点星标研究：<b>${v1Star ? "已启用" : "已关闭"}</b>（不因旧买价/高开/正式时间锁而静默）`,
    `③ 五日低点研究手机提醒：<b>${v1Push ? "已勾选" : "已关闭"}</b>（${esc(pushConstraint)}）`,
    `④ 持仓回本/冲高回落观察：<b>${hExit ? "已启用" : "已关闭"}</b> · ⑤ 持仓企稳/补仓复核：<b>${hAdd ? "已启用" : "已关闭"}</b>（通道：${esc(chText)}）`,
    `<span style="color:#0369a1">风控隔离：持仓硬止损与关键风险提醒独立运行，完全不受上述 5 项研究观察开关影响。</span>`,
  ].join("<br>");
}

// ---------------- 提醒渠道快捷面板 + 桌面弹窗 + 中文语音播报(TTS) ----------------
function syncNotifyQuickPanel() {
  const n = state.settings?.notify || {};
  const desk = n.desktop_popup !== false;
  const tts = n.voice_tts !== false;
  const ding = !!n.dingtalk_enabled;
  const feishu = !!n.feishu_enabled;
  const email = !!n.email?.enabled;
  const cd = n.cooldown_mode || "30m";

  if ($("q_desktop_popup")) $("q_desktop_popup").checked = desk;
  if ($("q_voice_tts")) $("q_voice_tts").checked = tts;
  if ($("q_dingtalk_enabled")) $("q_dingtalk_enabled").checked = ding;
  if ($("q_feishu_enabled")) $("q_feishu_enabled").checked = feishu;
  if ($("q_email_enabled")) $("q_email_enabled").checked = email;
  if ($("q_cooldown_mode")) $("q_cooldown_mode").value = cd;

  // 同步回设置页的对应复选框（保持双向一致）
  if ($("s_desktop_popup")) $("s_desktop_popup").checked = desk;
  if ($("s_voice_tts")) $("s_voice_tts").checked = tts;
  if ($("s_cooldown_mode")) $("s_cooldown_mode").value = cd;
  if ($("s_dingtalk_enabled")) $("s_dingtalk_enabled").checked = ding;
  if ($("s_feishu_enabled")) $("s_feishu_enabled").checked = feishu;
  if ($("s_email_enabled")) $("s_email_enabled").checked = email;

  // 高亮匹配的一键场景按钮
  let activeScene = "";
  if (desk && tts && !ding && !feishu && !email) {
    activeScene = "home";
  } else if (!desk && !tts && ding && !feishu && !email) {
    activeScene = "away";
  } else if (!desk && !tts && (ding || feishu || email)) {
    activeScene = "work";
  }
  document.querySelectorAll(".aq-scene-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.scene === activeScene);
  });

  const hoEl = $("aqHoldingObsStatus");
  if (hoEl) {
    const sch = state.settings?.schedule || {};
    const exitOn = sch.holding_exit_observation === true;
    const addOn = sch.holding_add_observation === true;
    const tags = [];
    if (exitOn) tags.push("回本/回落已开");
    if (addOn) tags.push("企稳复核已开");
    hoEl.innerHTML = tags.length
      ? `持仓观察：<b style="color:#065f46">${tags.join(" · ")}</b>（仅观察）`
      : `持仓回本/企稳观察：<b>默认关闭</b> <a href="javascript:void(0)" onclick="switchPage('settings')" style="color:var(--primary)">去设置开启</a>`;
  }
}

function requestDesktopNotifPermissionIfNeeded() {
  try {
    if ("Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().catch(() => {});
    }
  } catch (_) {}
}

function speakChineseAlert(text) {
  try {
    if (!("speechSynthesis" in window) || !text) return;
    const u = new SpeechSynthesisUtterance(String(text));
    u.lang = "zh-CN";
    u.rate = 1.05;
    u.volume = 1.0;
    const voices = window.speechSynthesis.getVoices ? window.speechSynthesis.getVoices() : [];
    const zh = voices.find((v) => /zh|cmn|chinese/i.test(v.lang || ""));
    if (zh) u.voice = zh;
    window.speechSynthesis.speak(u);
  } catch (_) {}
}

function showDesktopAlert(title, body) {
  toast(`🔔 ${title}：${body}`);
  try {
    if ("Notification" in window && Notification.permission === "granted") {
      new Notification(`【A股工作台】${title}`, { body, silent: true });
    }
  } catch (_) {}
}

function deliverLocalAlert(al) {
  if (!al) return;
  const n = state.settings?.notify || {};
  const desk = n.desktop_popup !== false;
  const tts = n.voice_tts !== false;
  const title = al.title || "关键价位提醒";
  const body = al.message || `${al.name || ""}(${al.code || ""})`;
  if (desk) {
    showDesktopAlert(title, body);
  }
  if (tts) {
    playAlertChime();
    speakChineseAlert(body);
  }
}

async function saveQuickNotifyFromPanel(customPatch = null, feedbackMsg = "") {
  const n = state.settings?.notify || {};
  const patch = customPatch || {
    desktop_popup: $("q_desktop_popup").checked,
    voice_tts: $("q_voice_tts").checked,
    dingtalk_enabled: $("q_dingtalk_enabled").checked,
    feishu_enabled: $("q_feishu_enabled").checked,
    cooldown_mode: $("q_cooldown_mode").value || "30m",
    email: {
      ...(n.email || {}),
      enabled: $("q_email_enabled").checked,
    },
  };
  if (patch.desktop_popup) requestDesktopNotifPermissionIfNeeded();
  const res = await api("/api/settings", {
    method: "PUT",
    body: { notify: patch },
  });
  state.settings = res.settings;
  syncNotifyQuickPanel();
  if (feedbackMsg) toast(feedbackMsg);
}

async function applyAlertScene(scene) {
  const n = state.settings?.notify || {};
  const hasDing = !!(n.dingtalk_webhook || "").trim();
  const hasFeishu = !!(n.feishu_webhook || "").trim();
  const hasEmail = !!((n.email?.sender || "").trim() && (n.email?.auth_code || "").trim() && (n.email?.receiver || "").trim());
  const hasAnyMobile = hasDing || hasFeishu || hasEmail;

  let patch;
  let msg = "";
  if (scene === "work") {
    // 上班摸鱼：关闭电脑弹窗与语音；优先开启已配置的单个手机通道
    const useDing = hasDing || !hasAnyMobile;
    const useFeishu = !hasDing && hasFeishu;
    const useEmail = !hasDing && !hasFeishu && hasEmail;
    patch = {
      desktop_popup: false,
      voice_tts: false,
      dingtalk_enabled: useDing,
      feishu_enabled: useFeishu,
      email: { ...(n.email || {}), enabled: useEmail },
    };
    const chLabel = useDing ? "钉钉" : useFeishu ? "飞书" : "QQ邮箱";
    msg = hasAnyMobile
      ? `已切至【上班摸鱼】：仅开 ${chLabel} 手机静默推送，已关闭电脑弹窗与语音`
      : "已切至【上班摸鱼】，但你尚未配置钉钉/飞书/QQ邮箱密钥，请先去「设置与 AI」填写并测试";
  } else if (scene === "home") {
    // 在家盯盘：开启桌面弹窗 + 语音播报(TTS)，关闭手机推送免打扰
    patch = {
      desktop_popup: true,
      voice_tts: true,
      dingtalk_enabled: false,
      feishu_enabled: false,
      email: { ...(n.email || {}), enabled: false },
    };
    msg = "已切至【在家盯盘】：已开启电脑桌面弹窗 + 中文语音播报(TTS)";
  } else {
    // 外出模式：关闭电脑弹窗与语音，自动开启所有已配置好的手机通道（避免误勾空通道收不到提醒）
    const useDing = hasDing || !hasAnyMobile;
    const useFeishu = hasFeishu;
    const useEmail = hasEmail;
    patch = {
      desktop_popup: false,
      voice_tts: false,
      dingtalk_enabled: useDing,
      feishu_enabled: useFeishu,
      email: { ...(n.email || {}), enabled: useEmail },
    };
    const activeNames = [useDing && hasDing ? "钉钉" : "", useFeishu ? "飞书" : "", useEmail ? "QQ邮箱" : ""].filter(Boolean);
    msg = hasAnyMobile
      ? `已切至【外出模式】：已开启 ${activeNames.join("+")} 手机推送，已关闭电脑弹窗与语音`
      : "已切至【外出模式】，但尚未填写任何手机推送地址，请先去「设置与 AI」填入 QQ 邮箱或钉钉 Webhook 并测试";
  }
  await saveQuickNotifyFromPanel(patch, msg);
  // 保持场景按钮视觉准确
  document.querySelectorAll(".aq-scene-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.scene === scene);
  });
}

function toggleAiProviderUI() {
  const isGem = $("s_ai_provider").value === "gemini";
  $("aiOpenaiBox").style.display = isGem ? "none" : "block";
  $("aiGeminiBox").style.display = isGem ? "block" : "none";
}

window.fillAiPreset = function (kind) {
  if (kind === "openai") {
    $("s_ai_base_url").value = "https://api.openai.com/v1";
    $("s_ai_model").value = "gpt-4o-mini";
  } else if (kind === "deepseek") {
    $("s_ai_base_url").value = "https://api.deepseek.com/v1";
    $("s_ai_model").value = "deepseek-chat";
  } else if (kind === "qwen") {
    $("s_ai_base_url").value = "https://dashscope.aliyuncs.com/compatible-mode/v1";
    $("s_ai_model").value = "qwen-plus";
  }
  toast("已填入接口地址与推荐模型名，填上你的 Key 保存即可");
};

// ---------------- AI 弹窗统一封装 ----------------
async function showAiModal(title, fetchFn) {
  $("aiModalTitle").textContent = title;
  $("aiModalAnswer").textContent = "正在分析整理数据，请稍候...";
  $("aiPromptWrap").style.display = "none";
  openModal("aiModalBackdrop");
  try {
    const res = await fetchFn();
    $("aiModalAnswer").textContent = res.answer || "未返回内容";
    if (res.prompt) {
      $("aiModalPrompt").textContent = res.prompt;
      $("aiPromptWrap").style.display = "block";
    }
    if (res.announcements && state.currentDetail) {
      const det = await api(`/api/stocks/${state.currentCode}/detail?announcements=true`);
      renderHealthLights(det.lights);
    }
  } catch (e) {
    $("aiModalAnswer").textContent = "调用出错：" + e.message;
  }
}

// ---------------- 行情、季报缓存与批量排雷 ----------------
async function loadDataInventory() {
  try {
    const inv = await api("/api/data/inventory");
    const box = $("dataInventoryBox");
    if (!box) return;
    const target = Number(inv.universe_count || 0);
    const fmtTag = (cnt, label) => {
      if (target < 100) return `${label} <b class="num">${cnt}</b> 只`;
      const ratio = cnt / target;
      const missing = Math.max(0, target - cnt);
      if (ratio >= 0.98) {
        return `${label} <b class="num">${cnt}</b>/${target} <span style="color:#16a34a;font-weight:600">完整</span>`;
      }
      return `${label} <b class="num">${cnt}</b>/${target} <span style="color:#d97706;font-weight:600">缺 ${missing} 只</span>`;
    };
    const tipLine = target >= 100
      ? `纯沪深主板 A 股共 ${target} 只（已按有效股票池校验，剔除 ST/退市与 B 股）`
      : "尚未同步全沪深主板名单，点右侧「更新全市场季报与行业缓存」即可拉取";
    const extraParts = [];
    if (inv.stale_kline_count > 0) extraParts.push(`日线过期 ${inv.stale_kline_count} 只`);
    if (inv.invalid_kline_count > 0) extraParts.push(`空/异常文件 ${inv.invalid_kline_count} 只`);
    if (inv.residual_kline_count > 0) extraParts.push(`池外残留 ${inv.residual_kline_count} 只`);
    if (inv.deduct_verified_count != null) extraParts.push(`已验扣非同比 ${inv.deduct_verified_count} 只`);
    const extraLine = extraParts.length ? ` ｜ ${extraParts.join(" · ")}` : "";
    box.innerHTML = `
      <div>${fmtTag(inv.kline_count || 0, "有效日线")} ｜ ${fmtTag(inv.fund_count || 0, "季报与行业")} ｜ ${fmtTag(inv.float_count || 0, "真实流通股本")}</div>
      <div class="muted" style="font-size:11.5px;margin-top:3px">${tipLine}${extraLine} ｜ 日线最近更新：${inv.last_update_date || "尚未记录"} ｜ 季报最近更新：${inv.last_fundamentals_date || "尚未同步"}</div>
    `;
  } catch (_) {}
}

function showInlineProgress(msg, pct) {
  const box = $("inlineProgressBox");
  if (box) {
    box.style.display = "block";
    $("inlineProgressText").textContent = msg;
    const p = Math.max(0, Math.min(100, Math.round(pct)));
    $("inlineProgressPct").textContent = `${p}%`;
    $("inlineProgressBar").style.width = `${Math.max(5, p)}%`;
  }
  $("updateBanner").style.display = "flex";
  $("updateBannerText").textContent = msg;
}

async function triggerDataUpdate(scope = "watchlist") {
  toast(scope === "all" ? "已开始更新全沪深主板日线，请看下方进度条..." : "已开始极速更新自选/盯盘池行情...");
  showInlineProgress(scope === "all" ? "正在启动全沪深主板日线更新..." : "正在启动自选/盯盘池行情更新...", 5);
  const st = await api("/api/data/update", { method: "POST", body: { scope } });
  showInlineProgress(st.message || "正在更新行情...", 8);
  if (state.updatePoller) clearInterval(state.updatePoller);
  state.updatePoller = setInterval(async () => {
    const cur = await api("/api/data/update-status");
    const pct = cur.total > 0 ? (cur.done / cur.total) * 100 : (cur.running ? 15 : 100);
    showInlineProgress(cur.message, pct);
    if (!cur.running) {
      clearInterval(state.updatePoller);
      state.updatePoller = null;
      toast(cur.message);
      loadOverview();
      loadDataInventory();
      if (state.page === "chart") openStockChart(state.currentCode);
    }
  }, 1000);
}

async function triggerFundamentalsUpdate() {
  toast("已开始同步全市场季报、行业与真实流通股本（约 8 秒）...");
  showInlineProgress("正在连接东方财富季报数据中心...", 8);
  const st = await api("/api/data/fundamentals-update", { method: "POST" });
  showInlineProgress(st.message || "正在更新全市场季报与行业缓存...", st.done || 10);
  if (state.fundPoller) clearInterval(state.fundPoller);
  state.fundPoller = setInterval(async () => {
    const cur = await api("/api/data/fundamentals-status");
    showInlineProgress(cur.message, cur.done || (cur.running ? 30 : 100));
    if (!cur.running) {
      clearInterval(state.fundPoller);
      state.fundPoller = null;
      toast(cur.message);
      loadSectorsDropdown();
      loadDataInventory();
    }
  }, 1000);
}

async function runBatchRiskScan() {
  const list = state.scanResult?.results || [];
  if (!list.length) {
    toast("请先执行筛股，再刷新 30 天公告排雷");
    return;
  }
  const btn = $("btnBatchRiskScan");
  btn.disabled = true;
  btn.textContent = "刷新公告中...";
  try {
    const res = await api("/api/scan/batch-risk", {
      method: "POST",
      body: {
        codes: list.map((r) => r.code),
        days: 30,
        force: true,
        strategy_id: state.activeStrategyId,
      },
    });
    const map = res.results || {};
    state.batchRiskMap = { ...state.batchRiskMap, ...map };
    for (const r of list) {
      if (map[r.code]) r.risk = map[r.code];
    }
    renderScanResults(state.scanResult);
    const vals = Object.values(map);
    const risky = vals.filter((x) => x.status === "risk" || x.has_risk).length;
    const failed = vals.filter((x) => x.status === "error" || !x.live).length;
    toast(`30天公告排雷已刷新：共 ${list.length} 只（高危 ${risky} 只${failed > 0 ? `，拉取失败 ${failed} 只` : ""}）`);
  } catch (e) {
    toast("批量排雷失败：" + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "刷新 30 天公告排雷";
  }
}

function playAlertChime() {
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    const ctx = new AC();
    const now = ctx.currentTime;
    [880, 1175].forEach((freq, i) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + i * 0.14);
      gain.gain.setValueAtTime(0.08, now + i * 0.14);
      gain.gain.exponentialRampToValueAtTime(0.001, now + i * 0.14 + 0.25);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + i * 0.14);
      osc.stop(now + i * 0.14 + 0.26);
    });
  } catch (_) {}
}

// ---------------- 事件绑定初始化 ----------------
function bindEvents() {
  // Navigation
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.addEventListener("click", () => switchPage(b.dataset.page));
  });

  // Global search
  let searchTimer = null;
  $("globalSearchInput").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    const val = e.target.value.trim();
    const dd = $("globalSearchDropdown");
    if (!val) {
      dd.classList.remove("open");
      return;
    }
    searchTimer = setTimeout(async () => {
      const res = await api(`/api/stocks/search?q=${encodeURIComponent(val)}`);
      if (!res.items.length) {
        dd.innerHTML = `<div class="search-row muted">未找到匹配股票</div>`;
      } else {
        dd.innerHTML = res.items
          .map(
            (it) => `<div class="search-row" onclick="pickSearchStock('${it.code}')"><span><b>${esc(it.name)}</b> <span class="num muted">${it.code}</span></span><span class="badge badge-gray">${esc(it.sector || "")}</span></div>`
          )
          .join("");
      }
      dd.classList.add("open");
    }, 200);
  });

  window.pickSearchStock = function (code) {
    $("globalSearchDropdown").classList.remove("open");
    $("globalSearchInput").value = "";
    jumpToChart(code);
  };

  document.addEventListener("click", (e) => {
    if (!e.target.closest(".search-wrap")) {
      $("globalSearchDropdown").classList.remove("open");
    }
  });

  // Top bar buttons
  $("btnTopUpdate").addEventListener("click", () => triggerDataUpdate("watchlist"));
  $("btnDemoFetchReal").addEventListener("click", () => triggerDataUpdate("all"));
  $("btnHideUpdateBanner").addEventListener("click", () => ($("updateBanner").style.display = "none"));

  // All-Green default filter toggles (Dashboard & Screener)
  if ($("chkDashGreenOnly")) {
    $("chkDashGreenOnly").addEventListener("change", renderDashCandidates);
  }
  if ($("chkScanGreenOnly")) {
    $("chkScanGreenOnly").addEventListener("change", () => {
      if (state.scanResult) renderScanResults(state.scanResult);
    });
  }

  ["chkV1ResearchFilter","v1ResearchBand","v1ResearchMA"].forEach(id=>{
    $(id)?.addEventListener("change",()=>{if(state.scanResult)renderScanResults(state.scanResult);});
  });
  // Announcements detail modal refresh button
  if ($("btnAnnModalRefresh")) {
    $("btnAnnModalRefresh").addEventListener("click", () => {
      if (state.annModalCode) {
        openAnnouncementsModal(state.annModalCode, state.annModalName, true);
      }
    });
  }

  // Dual-ledger tabs on Journal page
  $("btnTradeReplay")?.addEventListener("click", loadTradeReplay);
  if ($("btnLedgerReal")) {
    $("btnLedgerReal").addEventListener("click", () => switchJournalLedger("real"));
  }
  if ($("btnLedgerPaper")) {
    $("btnLedgerPaper").addEventListener("click", () => switchJournalLedger("paper"));
  }
  if ($("btnAddJournalTrade")) {
    $("btnAddJournalTrade").addEventListener("click", () => {
      openBuyModal({ account_type: state.journalAccountType || "real" });
    });
  }

  // Alert bell
  $("btnAlertBell").addEventListener("click", async () => {
    const res = await api("/api/alerts?history=true");
    $("alertUnreadDot").style.display = "none";
    const body = $("alertsModalBody");
    if (!res.alerts.length) {
      body.innerHTML = `<div class="muted" style="text-align:center;padding:24px">暂无盘中预警记录。开启「盯盘」后，触发分时企稳或止损提醒会自动保存在这里方便复盘。</div>`;
    } else {
      const pCls = (p) => p === "P0" ? "badge-red" : p === "P1" ? "badge-yellow" : p === "P2" ? "badge-blue" : "badge-gray";
      const markLbl = { viewed: "已查看", ignore: "暂不关注", watch: "继续观察" };
      body.innerHTML = res.alerts
        .map(
          (a) => `
          <div style="padding:10px 12px;border:1px solid var(--border);border-radius:9px;margin-bottom:8px">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap">
              <div>
                <span class="badge ${pCls(a.priority || "P2")}" style="margin-right:4px">${esc(a.priority || "P2")}</span>
                <b>${esc(a.title)} · ${esc(a.name)}(${a.code})</b>
                ${a.user_mark ? `<span class="badge badge-gray" style="margin-left:4px">${esc(markLbl[a.user_mark] || a.user_mark)}</span>` : ""}
              </div>
              <span class="muted" style="font-size:11px">${a.created_at}</span>
            </div>
            <div style="font-size:13px;color:var(--text-sub);margin-top:4px">${esc(a.message)}</div>
            <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:6px">
              <button class="btn btn-sm btn-primary" data-calc-code="${esc(a.code)}" data-calc-id="${Number(a.id)}" data-calc-at="${esc(a.created_at || "")}" data-calc-price="${Number(a.price || 0)}">一键填入计算器</button>
              <button class="btn btn-sm" data-mark-id="${Number(a.id)}" data-mark="viewed">已查看</button>
              <button class="btn btn-sm" data-mark-id="${Number(a.id)}" data-mark="watch">继续观察</button>
              <button class="btn btn-sm" data-mark-id="${Number(a.id)}" data-mark="ignore">暂不关注</button>
            </div>
            <small style="display:block;margin-top:4px">本地已生成 · ${Object.entries(a.delivery || {}).map(([ch,status]) =>
              esc(ch)+" "+({platform_accepted:"平台已接受，手机待确认",unknown:"结果未知",failed:"失败"}[status] || "待核")).join(" / ")} · ${a.confirmed ? "用户确认收到 "+esc(a.confirmed) :
                `<button class="btn btn-sm" data-receipt="${Number(a.id)}">我已在手机收到</button>`}</small>
          </div>`
        )
        .join("");
    }
    for (const button of body.querySelectorAll("[data-receipt]")) {
      button.onclick = async () => {
        try {
          await api("/api/alerts/"+button.dataset.receipt+"/received",{method:"POST"});
          button.replaceWith("用户确认收到");
        } catch(e) { toast(e.message); }
      };
    }
    for (const btn of body.querySelectorAll("[data-mark-id]")) {
      btn.onclick = async () => {
        try {
          await api("/api/alerts/"+btn.dataset.markId+"/mark",{method:"POST",body:{mark:btn.dataset.mark}});
          toast("已标记：" + btn.textContent);
        } catch(e) { toast(e.message); }
      };
    }
    for (const btn of body.querySelectorAll("[data-calc-code]")) {
      btn.onclick = async () => {
        closeModal("alertsModalBackdrop");
        if (window.v1105FillCalculator) {
          await window.v1105FillCalculator(btn.dataset.calcCode, {
            entry_source: "alert",
            alert_id: Number(btn.dataset.calcId || 0),
            expected_code: btn.dataset.calcCode,
            alert_created_at: btn.dataset.calcAt || "",
          });
        } else {
          await openStockChart(btn.dataset.calcCode);
        }
      };
    }
    openModal("alertsModalBackdrop");
    await api("/api/alerts/read-all", {method:"POST",body:{ids:res.alerts.map(a=>a.id)}});
    await pollAlertsQuietly();
  });

  // Screener controls
  $("btnUpdateFundamentalsTop").addEventListener("click", triggerFundamentalsUpdate);
  $("btnBatchRiskScan").addEventListener("click", runBatchRiskScan);
  $("btnToggleAdvanced").addEventListener("click", () => {
    const box = $("advancedParamsBox");
    const open = box.style.display === "none";
    box.style.display = open ? "block" : "none";
    $("btnToggleAdvanced").textContent = open ? "收起高级参数 ▴" : "展开高级参数 ▾";
  });
  $("btnRunScan").addEventListener("click", runScanNow);
  $("btnSaveStrategyParams").addEventListener("click", async () => {
    const st = state.strategies.find((s) => s.id === state.activeStrategyId);
    if (!st) return;
    const btn = $("btnSaveStrategyParams");
    const prevTxt = btn.textContent;
    btn.disabled = true;
    btn.textContent = "保存中...";
    try {
      const payloadParams = collectStrategyParamsFromForm();
      const saved = await api("/api/strategies", {
        method: "POST",
        body: { ...st, params: payloadParams },
      });
      // 二次从本地 SQLite 回读确认已真正持久化
      const fresh = await api("/api/strategies");
      state.strategies = fresh.strategies || state.strategies;
      if (saved?.strategy && !state.strategies.some((s) => s.id === saved.strategy.id)) {
        state.strategies.push(saved.strategy);
      }
      try {
        localStorage.setItem("astock_active_strategy_id", state.activeStrategyId);
      } catch (_) {}
      renderStrategyCards();
      fillStrategyParamsForm();
      btn.textContent = "已保存 ✓";
      setTimeout(() => { btn.textContent = prevTxt; }, 1600);
      toast(`已保存参数到「${st.name}」（切换页面或重启均永久生效）`);
    } catch (e) {
      btn.textContent = prevTxt;
      toast("保存策略参数失败：" + e.message);
    } finally {
      btn.disabled = false;
    }
  });
  $("btnSaveAsStrategy").addEventListener("click", async () => {
    const name = prompt("给你的新策略模板起个名字（例如：2026震荡短线v1.3）：");
    if (!name || !name.trim()) return;
    const activeSt = state.strategies.find((s) => s.id === state.activeStrategyId);
    const engineType = activeSt?.engine_type || state.activeStrategyId || "custom";
    const res = await api("/api/strategies", {
      method: "POST",
      body: {
        name: name.trim(),
        tag: "我的自定义",
        author: "我",
        summary: `基于「${activeSt?.name || engineType}」另存的个人策略模板（继承原打法引擎）`,
        engine_type: engineType,
        source_strategy_id: state.activeStrategyId,
        params: collectStrategyParamsFromForm(),
      },
    });
    state.activeStrategyId = res.strategy.id;
    try {
      localStorage.setItem("astock_active_strategy_id", state.activeStrategyId);
    } catch (_) {}
    toast(`已另存为新模板「${name.trim()}」（继承原策略逻辑）`);
    await loadScreenerPage();
  });
  $("btnResetStrategy").addEventListener("click", async () => {
    await api(`/api/strategies/${state.activeStrategyId}/reset`, { method: "POST" });
    toast("已恢复该内置策略的默认参数");
    await loadScreenerPage();
  });
  $("btnDeleteStrategy").addEventListener("click", async () => {
    const st = state.strategies.find((s) => s.id === state.activeStrategyId);
    if (!st || st.is_builtin) return;
    if (!confirm(`确定删除自定义模板「${st.name}」吗？`)) return;
    await api(`/api/strategies/${st.id}`, { method: "DELETE" });
    state.activeStrategyId = "v1_ultrashort";
    try {
      localStorage.setItem("astock_active_strategy_id", state.activeStrategyId);
    } catch (_) {}
    toast(`已删除模板「${st.name}」`);
    await loadScreenerPage();
  });

  // Watchlist tabs
  document.querySelectorAll(".watch-tab").forEach((t) => {
    t.addEventListener("click", () => {
      state.watchTab = t.dataset.wtab;
      document.querySelectorAll(".watch-tab").forEach((x) => x.classList.toggle("active", x === t));
      renderWatchlist();
    });
  });

  // Alert Quick Panel (左侧空白区快捷渠道面板：即时生效、与设置页双向同步)
  document.querySelectorAll(".aq-scene-btn").forEach((btn) => {
    btn.addEventListener("click", () => applyAlertScene(btn.dataset.scene));
  });
  ["q_desktop_popup", "q_voice_tts", "q_dingtalk_enabled", "q_feishu_enabled", "q_email_enabled", "q_cooldown_mode"].forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener("change", () => {
      saveQuickNotifyFromPanel(null, "提醒渠道设置已即时生效");
    });
  });
  if ($("btnQuickAlertTest")) {
    $("btnQuickAlertTest").addEventListener("click", () => {
      const n = state.settings?.notify || {};
      const desk = n.desktop_popup !== false;
      const tts = n.voice_tts !== false;
      if (!desk && !tts) {
        toast("当前模式已关闭电脑弹窗与语音（仅静默推手机），可点「在家盯盘」试听");
        return;
      }
      if (desk) requestDesktopNotifPermissionIfNeeded();
      deliverLocalAlert({
        title: "到达计划买点（试听）",
        message: "注意，中炬高新已到达计划买价 19.40 元。",
        name: "中炬高新",
        code: "600872",
      });
    });
  }

  // Buy modal 6-digit code auto-lookup stock name
  if ($("b_code")) {
    let bCodeTimer = null;
    $("b_code").addEventListener("input", () => {
      clearTimeout(bCodeTimer);
      const raw = $("b_code").value.trim();
      if (!/^\d{6}$/.test(raw)) return;
      bCodeTimer = setTimeout(async () => {
        try {
          const r = await api(`/api/stocks/search?q=${encodeURIComponent(raw)}`);
          const hit = (r.items || []).find((x) => x.code === raw);
          if (hit && hit.name && !$("b_name").value.trim()) {
            $("b_name").value = hit.name;
          }
        } catch (_) {}
      }, 220);
    });
  }

  // Monitor toggles
  async function toggleMonitor() {
    const cur = await api("/api/monitor/status");
    const next = await api(cur.running ? "/api/monitor/stop" : "/api/monitor/start", { method: "POST" });
    updateMonitorUI(next);
    toast(next.running ? "已开启盘中自动盯盘巡检（锁屏后台照常运行）" : "已暂停盘中自动巡检");
  }
  $("btnSideMonitorToggle").addEventListener("click", toggleMonitor);
  $("btnToggleMonitorChart").addEventListener("click", toggleMonitor);
  $("btnCheckIntradayNow").addEventListener("click", async () => {
    const btn = $("btnCheckIntradayNow");
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const res = await api("/api/monitor/check-now", { method: "POST" });
      if (res.new_alerts?.length) await pollAlertsQuietly();
      else toast(res.last_summary || "巡检完成");
      await loadOverview();
    } catch (e) { toast("巡检失败："+e.message); }
    finally { btn.disabled = false; }
  });

  // Chart multi-period (分时/5日/日K/周K/月K), sub-chart (VOL/MACD), orderbook & live refresh events
  document.querySelectorAll("#chartPeriodGroup .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchChartPeriod(btn.dataset.period));
  });
  if ($("btnRefreshChartNow")) {
    $("btnRefreshChartNow").addEventListener("click", () => refreshCurrentChartLive(false));
  }
  if ($("chkShowOrderbook")) {
    $("chkShowOrderbook").addEventListener("change", () => {
      const show = $("chkShowOrderbook").checked;
      $("orderbookPanel").style.display = show ? "flex" : "none";
      if (state.chart) {
        setTimeout(() => state.chart._resize(), 30);
      }
    });
  }
  if ($("btnObTabFive")) {
    $("btnObTabFive").addEventListener("click", () => {
      state.obTab = "five";
      $("btnObTabFive").classList.add("active");
      $("btnObTabTicks").classList.remove("active");
      $("obBodyFive").style.display = "flex";
      $("obBodyTicks").style.display = "none";
    });
  }
  if ($("btnObTabTicks")) {
    $("btnObTabTicks").addEventListener("click", () => {
      state.obTab = "ticks";
      $("btnObTabTicks").classList.add("active");
      $("btnObTabFive").classList.remove("active");
      $("obBodyTicks").style.display = "flex";
      $("obBodyFive").style.display = "none";
    });
  }
  $("btnSubVol").addEventListener("click", () => {
    $("btnSubVol").classList.add("active");
    $("btnSubMacd").classList.remove("active");
    if (state.chart) state.chart.setSubMode("vol");
  });
  $("btnSubMacd").addEventListener("click", () => {
    $("btnSubMacd").classList.add("active");
    $("btnSubVol").classList.remove("active");
    if (state.chart) state.chart.setSubMode("macd");
  });
  $("chkShowLines").addEventListener("change", () => recalculateAndDrawLines());

  function trialChanged() {
    if (!$("planOrigin").textContent.includes("临时试算")) $("planOrigin").prepend("临时试算，未保存 ｜ ");
    $("calcVerdictText").textContent = "临时试算，未保存";
    renderPlanReminder();
  }

  function scheduleRecalc(opts = {}) {
    clearTimeout(_calcDebounceTimer);
    _calcDebounceTimer = setTimeout(() => {
      recalculateAndDrawLines(opts);
    }, 110);
  }

  function applyLinkedStopsFromBuyPrice() {
    if (!$("chkCalcAutoLink")?.checked) return;
    const buyP = Number($("calcBuyPrice").value || 0);
    if (buyP <= 0) return;
    const acct = state.settings?.account || state.overview?.account || {};
    const softPct = Number(acct.soft_stop_pct ?? 4.5);
    const hardPct = Number(acct.hard_stop_pct ?? 7.5);
    const targetPct = Number(acct.target_pct ?? 10.0);
    $("calcSoftStop").value = (buyP * (1 - softPct / 100)).toFixed(2);
    $("calcHardStop").value = (buyP * (1 - hardPct / 100)).toFixed(2);
    $("calcTargetPrice").value = (buyP * (1 + targetPct / 100)).toFixed(2);
  }

  $("calcBuyPrice").addEventListener("input", () => {
    applyLinkedStopsFromBuyPrice();
    scheduleRecalc({ autoApplyShares: true });
    trialChanged();
  });

  $("calcMaxRisk").addEventListener("input", () => {
    scheduleRecalc({ autoApplyShares: true });
  });

  ["calcSoftStop", "calcHardStop", "calcTargetPrice"].forEach((id) => {
    $(id).addEventListener("input", () => {
      scheduleRecalc({ autoApplyShares: false });
      trialChanged();
    });
  });

  $("calcShares").addEventListener("input", () => {
    scheduleRecalc({ autoApplyShares: false });
  });

  if ($("btnApplyIdealBuy")) {
    $("btnApplyIdealBuy").addEventListener("click", () => {
      const last = state.lastCalcResult;
      const ideal = last?.ideal_buy_price;
      if (!ideal || ideal <= 0) return;
      // 固定止损/目标价格反推模式：只填入反推买价与对应推荐股数，不按比例联动覆盖止损与目标价
      $("calcBuyPrice").value = Number(ideal).toFixed(2);
      if (last.ideal_buy_shares != null) {
        $("calcShares").value = last.ideal_buy_shares;
      }
      recalculateAndDrawLines({ autoApplyShares: true });
      trialChanged();
      toast(`已填入固定止损/目标反推买价 ${Number(ideal).toFixed(2)} 元，正在按最终价格重新校验`);
    });
  }

  $("btnCalcAutoFill").addEventListener("click", () => {
    openStockChart(state.currentCode, true);
    toast("已按最新现价重置计算器与默认止损/止盈线");
  });
  if ($("btnApplyResistanceTarget")) {
    $("btnApplyResistanceTarget").addEventListener("click", () => {
      const ind = state.currentDetail?.indicators || {};
      const res = Number(ind.resistance || 0);
      const buyP = Number($("calcBuyPrice").value || ind.close || 0);
      if (ind.has_overhead_resistance && res > buyP && res > 0) {
        const target = Math.max(buyP + 0.01, Number((res * 0.99).toFixed(2)));
        $("calcTargetPrice").value = target.toFixed(2);
        recalculateAndDrawLines({ autoApplyShares: false });
        trialChanged();
        toast(`已按前60日真实前高(${res.toFixed(2)}) × 0.99 填入目标止盈价`);
      } else if (res > 0) {
        toast(`当前已接近或突破前60日高点(${res.toFixed(2)})，上方无明确历史前高，请手动设定目标价`);
      } else {
        toast("当前标的暂无足够前60日历史前高数据");
      }
    });
  }
  $("btnApplyRecShares").addEventListener("click", () => {
    if (state.lastCalcResult && state.lastCalcResult.rec_shares != null) {
      $("calcShares").value = state.lastCalcResult.rec_shares;
      recalculateAndDrawLines({ autoApplyShares: false });
      if (state.lastCalcResult.rec_shares === 0) {
        toast("当前计划无可行手数（推荐 0 股）：请核对硬止损预算、仓位上限或可用资金");
      }
    }
  });

  async function saveWatch(toggle) {
    const d = state.currentDetail;
    if (!d || d.code !== state.currentCode) return;
    const watched = state.watchlist.some(w => w.code === d.code && w.status === "focus");
    const remove = toggle && watched;
    const plan = {
      buy_plan_price:Number($("calcBuyPrice").value),
      soft_stop_price:Number($("calcSoftStop").value),
      hard_stop_price:Number($("calcHardStop").value),
      target_price:Number($("calcTargetPrice").value)
    };
    if (!remove && !Object.values(plan).every(x => Number.isFinite(x) && x > 0)) {
      return toast("请先补全有效的计划价格");
    }
    if (!remove && !(plan.hard_stop_price <= plan.soft_stop_price && plan.soft_stop_price < plan.buy_plan_price && plan.buy_plan_price < plan.target_price)) {
      return toast("请核对价格顺序：硬保护 ≤ 软保护 < 买入参考 < 目标价");
    }
    try {
      await api("/api/watchlist", {method:"POST",body:{code:d.code,name:d.name,
        sector:d.sector,status:remove ? "watch":"focus",...(remove ? {} : plan)}});
      await loadWatchlist();
      if (state.currentCode === d.code) {
        $("btnStarStock").textContent = remove ? "☆ 加入重点盯盘" : "★ 取消星标";
        refreshCalcActiveMonitorBar(d.code);
      }
      toast(remove ? "已取消星标，持仓不变" : "星标提醒价格已保存；后台按已启用监控和风险规则判断，持仓不变");
    } catch(e) { toast("保存失败 " + e.message); }
  }
  $("btnStarStock").onclick = () => saveWatch(true);
  $("saveStarPlan").onclick = () => saveWatch(false);
  function selectRightTab(tab) {
    // Default remains calculator visible, with compact decision above; explicit tabs hide the other panel.
    $("planCard").hidden = tab==="holding";
    $("manualCalcDetails").hidden = tab!=="calc";
    $("holdingPreview").hidden = tab!=="holding";
    document.querySelectorAll("[data-right-tab]").forEach(b=>b.classList.toggle("btn-primary", b.dataset.rightTab===tab));
    try { localStorage.setItem("astock.rightTab",tab); } catch (_) {}
  }
  document.querySelectorAll("[data-right-tab]").forEach(b=>b.onclick=()=>selectRightTab(b.dataset.rightTab));
  let savedTab="calc";
  try {savedTab=localStorage.getItem("astock.rightTab")||"calc";} catch (_) {}
  selectRightTab(["plan","calc","holding"].includes(savedTab)?savedTab:"calc");
  $("btnAddPreview").onclick=async()=>{
    const code=state.currentCode, out=$("addPreviewResult"), button=$("btnAddPreview");
    if(!code) return;
    button.disabled=true;
    out.textContent="正在计算…";
    try {
      const result=await api("/api/portfolio/add-preview",{method:"POST",body:{code,shares:Number($("addQty").value),price:Number($("addPrice").value),hard_stop:Number($("addHard").value)}});
      if(code!==state.currentCode)return;
      const f=x=>x==null?"待核":Number(x).toFixed(2);
      out.innerHTML='<table><thead><tr><th>指标</th><th>当前</th><th>模拟后</th></tr></thead><tbody>'+
        [["总股数",result.before.total,result.after.total],["摊薄成本",f(result.before.diluted),f(result.after.diluted)],["整仓保本",f(result.before.breakeven),f(result.after.breakeven)],["可卖股数",result.before.sellable,result.after.sellable],["锁定股数",result.before.locked,result.after.locked],["分批保护净亏",f(result.before.risk),f(result.after.risk)]].map(row=>"<tr>"+row.map(x=>"<td>"+esc(x)+"</td>").join("")+"</tr>").join("")+
        "</tbody></table><p>模拟占款 "+f(result.spent)+" 元；新批次当日锁定 "+result.after.locked_new+" 股。</p><p>"+esc(result.reasons.join("；"))+"</p><p>"+esc(result.note)+"</p>";
    } catch(e) {if(code===state.currentCode)out.textContent="无法计算："+e.message;}
    finally {button.disabled=false;}
  };
  if ($("btnAddScenarios")) {
    $("btnAddScenarios").onclick = async () => {
      const code = state.currentCode, out = $("addPreviewResult"), button = $("btnAddScenarios");
      if (!code) return;
      button.disabled = true;
      out.textContent = "正在对比 0 / +100 / +200 / +300 股情景…";
      try {
        const r = await api("/api/portfolio/add-scenarios", {
          method: "POST",
          body: { code, price: Number($("addPrice").value), hard_stop: Number($("addHard").value), quantities: [100, 200, 300] },
        });
        if (code !== state.currentCode) return;
        const f = x => (x == null ? "待核" : Number(x).toFixed(2));
        const base = r.baseline_no_add;
        const rows = [];
        if (base) {
          rows.push(`<tr><td>0股(基线)</td><td>${base.total}</td><td>${f(base.breakeven)}</td><td>${f(base.risk)}</td><td>原仓不变</td></tr>`);
        }
        for (const s of r.scenarios || []) {
          rows.push(s.ok
            ? `<tr><td>+${s.add_shares}股</td><td>${s.after_total}</td><td>${f(s.after_breakeven)}</td><td>${f(s.after_risk)}</td><td>${s.constraints_passed ? "约束通过(仅试算)" : esc((s.reasons || [])[0] || "受限")}</td></tr>`
            : `<tr><td>+${s.add_shares}股</td><td colspan="4">${esc((s.reasons || [])[0] || "无法试算")}</td></tr>`);
        }
        out.innerHTML = `<div class="table-wrap"><table><thead><tr><th>情景</th><th>总股</th><th>保本</th><th>总硬亏</th><th>风控对照</th></tr></thead><tbody>${rows.join("")}</tbody></table></div><p class="muted" style="font-size:11px;margin-top:6px">${esc(r.note || "")}</p>`;
      } catch (e) {
        if (code === state.currentCode) out.textContent = "无法对比：" + e.message;
      } finally {
        button.disabled = false;
      }
    };
  }
  if ($("btnHoldingOutlook")) {
    $("btnHoldingOutlook").onclick = async () => {
      const code = state.currentCode, out = $("holdingOutlookResult"), button = $("btnHoldingOutlook");
      if (!code) return;
      button.disabled = true;
      out.textContent = "正在汇总持仓 5/15/30/60分与1–3日条件风险观察…";
      try {
        const d = await api("/api/portfolio/holding-outlook/" + code);
        if (code !== state.currentCode) return;
        if (!d.has_position) {
          out.textContent = d.note || "当前账本无该股持仓。";
          return;
        }
        const f = x => (x == null ? "待核" : Number(x).toFixed(2));
        const a = d.aggregate || {};
        const st = d.structure || {};
        const shortMap = d.short_horizon_5_15_30_60m || d.short_horizon_5_15_30m || {};
        const hLines = ["5", "15", "30", "60"].map(h => {
          const item = shortMap[h] || {};
          if (item.status === "active_research" && item.pred_price != null) {
            return `${h}分：中位 <b>${f(item.pred_price)}</b>（${f(item.pred_low)}~${f(item.pred_high)}）· 发出 ${esc(item.generated_at || "--")} · 截止 ${esc(item.data_cutoff_time || "--")} → 目标 ${esc(item.target_time || "--")} · ${esc(item.model_status || "--")} · 可信度 ${esc(item.credibility || "--")}`;
          }
          return `${h}分：<span class="muted">失效/不可用</span>（${esc(item.invalidation_reason || item.reason || "待真实1m数据")}）`;
        }).join("<br>");
        const f3 = d.future_t1_t3_distribution || {};
        const bEmp = f3.barrier_empirical || {};
        const bEmpTxt = bEmp.be_touch_3d_freq != null
          ? `<br><span class="muted">经验触达频次（未校准）：3日触保本 ${(bEmp.be_touch_3d_freq * 100).toFixed(1)}%${bEmp.target_touch_3d_freq != null ? ` · 触目标 ${(bEmp.target_touch_3d_freq * 100).toFixed(1)}%` : ""} · 先碰目标 ${bEmp.first_hit_counts?.target_first ?? 0} / 先碰止损 ${bEmp.first_hit_counts?.stop_first ?? 0} / 同日未知 ${bEmp.first_hit_counts?.same_day_unknown ?? 0}</span>`
          : "";
        const f3Lines = f3.status === "ok"
          ? ["T+1", "T+2", "T+3"].map(k => {
              const x = (f3.horizons || {})[k];
              return x ? `${k}(${esc(x.target_date || "--")})：中位 ${f(x.p50)}(${x.median_chg_pct >= 0 ? "+" : ""}${x.median_chg_pct}%) · P10~P90 ${f(x.p10)}~${f(x.p90)}` : `${k}：未知`;
            }).join("<br>") + bEmpTxt + `<br><span class="muted">样本 ${f3.sample_count} / ESS ${f3.ess} · 截至 ${esc(f3.data_as_of || "--")} · 锚点 ${esc(f3.anchor_trading_day || "--")}</span>`
          : `<span class="muted">未知（${esc(f3.reason || "样本不足")}）</span>`;
        const trs = d.today_remaining_session || {};
        const tmp = d.trained_model_parallel || {};
        const mLines = window.dailyForecastView
          ? dailyForecastView.renderCompactHoldingGrid(tmp)
          : (tmp.reason ? `<br><span class="muted" style="color:#b45309">在线并行日线模型未激活：${esc(tmp.reason)}</span>` : "");
        const staleWarn = d.quote && d.quote.fresh === false ? `<span style="color:#b91c1c;font-weight:600"> ⚠️ 实时报价已过期或非交易时段（${esc(d.quote.source_time || "未知")}）</span>` : "";
        const trendColor = st.trend_status === "improving" ? "#15803d" : (st.trend_status === "weakening" ? "#b91c1c" : "#475569");
        const bp = d.current_price_band_position || {};
        const bpLines = Object.entries(bp).map(([hk, info]) =>
          `${esc(hk)}：现价位于 <b>${esc(info.position_label || info.position || "--")}</b>（参考80%带 ${f(info.band80_low)}~${f(info.band80_high)} · 模型价差 ${info.model_spread_yuan != null ? Number(info.model_spread_yuan).toFixed(3) + "元" : "--"}）`
        ).join(" ｜ ");
        const abLine = st.ab_label
          ? `A/B研究归类：<b>${esc(st.ab_label)}</b>${st.prior_l5_date ? `（前5日低 ${f(st.prior_l5)} @ ${esc(st.prior_l5_date)}，距L5 ${st.d5_pct != null ? (st.d5_pct >= 0 ? "+" : "") + Number(st.d5_pct).toFixed(2) + "%" : "--"}）` : ""}${st.swing_structure_status ? ` · 波段结构 ${esc(st.swing_structure_status)}` : ""}<br>`
          : "";
        out.innerHTML = `<div style="border:1px solid var(--border);border-radius:8px;padding:8px;background:#fafcff;font-size:12px;line-height:1.5">
          <b>持仓条件风险观察 · ${esc(d.code)}（${d.account_type === "paper" ? "模拟盘" : "实盘"}）</b>（仅观察，不放宽硬保护）${staleWarn}<br>
          持仓成本 ${f(a.diluted_cost)} · 真实扣费保本 ${f(a.breakeven)} · 总股 ${a.total_shares}（可卖 ${a.sellable_shares} / T+1锁定 ${a.locked_shares}）<br>
          已存保护价：硬止损 ${f(a.strictest_hard_stop)} · 软止损 ${f(a.strictest_soft_stop)} · 当前形态：<b style="color:${trendColor}">${esc(st.trend_status_label || "待核")}</b><br>
          ${abLine}
          参考价：最新 ${f(d.quote?.last_price)} / 买一 ${f(d.quote?.bid1)} / 卖一 ${f(d.quote?.ask1)} · 今日(${esc(trs.trade_date || "--")})高 ${f(trs.day_high)} / 低 ${f(trs.day_low)}<br>
          结构与失效：支撑 ${f(st.support_ref)} / 压力 ${f(st.resistance_ref)} · 前5日低 ${f(st.prior_l5)} · MA20 ${f(st.daily_ma20)} · VWAP ${st.intraday_vwap != null ? f(st.intraday_vwap) : "待核"}<br>
          ${bpLines ? `<b>现价相对预测区间位置</b>：${bpLines}<br>` : ""}
          <span class="muted">结构失效条件：${esc(st.invalidation_condition || "--")}</span><br>
          <b>短周期 5/15/30/60 分条件观察（今日剩余时段）</b>：<br>${hLines}<br>
          <b>未来 T+1 / T+2 / T+3 交易日条件分布（严格自下一交易日起算）</b>：<br>${f3Lines}${mLines}<br>
          <span class="muted" style="font-size:11px">${esc((d.audit_notes || []).join("；"))} ${esc(d.disclaimer || "")}</span>
        </div>`;
      } catch (e) {
        if (code === state.currentCode) out.textContent = "加载失败：" + e.message;
      } finally {
        button.disabled = false;
      }
    };
  }
  $("updatePosition").onclick = async () => {
    const t = state.selectedTrade;
    if (!t || t.code !== state.currentCode) return;
    const values = {soft_stop:Number($("calcSoftStop").value),hard_stop:Number($("calcHardStop").value),
                    target_price:Number($("calcTargetPrice").value)};
    if (!confirm("仅更新实际持仓 #" + t.id + " " + t.code + "，软止损 / 硬止损 / 目标 " +
      Object.values(values).join(" / ") + "？成交价、股数及星标保持不变。")) return;
    try {
      await api("/api/trades/"+t.id, {method:"PUT",body:values});
      await Promise.all([loadOverview(),loadWatchlist()]);
      if (state.selectedTrade?.id === t.id) await openStockChart(t.code,false,t.id);
      toast("该笔持仓风控已更新");
    } catch(e) { toast("更新失败 " + e.message); }
  };


  function _openCalcBuyModal(acctType) {
    const d = state.currentDetail;
    if (!d) return;
    const last = state.lastCalcResult || {};
    if (acctType === "real") {
      const isBlocked = last.market_blocked || ["red", "unconfirmed"].includes(state.overview?.market?.level);
      if (isBlocked) {
        const ok = confirm(
          "⚠️ 大盘风控拦截提醒！\n\n当前上证指数处于【红灯防守期】或【未确认状态】，纪律禁止实盘开新仓（建议点击右侧「记入模拟盘测试」来验证打法，不冒真金白银风险）。\n\n若你是如实补录历史实盘交割，请点确定继续："
        );
        if (!ok) return;
      } else if (last.rec_shares === 0 || last.executable === false) {
        const ok = confirm(
          `⚠️ 当前计划未通过风控校验：${last.verdict || "无可行仓位"}。\n\n软件不执行下单；若你是如实补录已成交的历史交割单，请点确定继续：`
        );
        if (!ok) return;
      }
    }
    const sharesVal = $("calcShares").value.trim() === "" ? 0 : Number($("calcShares").value);
    openBuyModal({
      account_type: acctType,
      strategy_id: state.activeStrategyId,
      code: d.code,
      name: d.name,
      buy_price: Number($("calcBuyPrice").value || d.indicators.close),
      shares: sharesVal,
      soft_stop: Number($("calcSoftStop").value || 0),
      hard_stop: Number($("calcHardStop").value || 0),
      target_price: Number($("calcTargetPrice").value || 0),
    });
  }

  $("btnBoughtRealFromCalc").addEventListener("click", () => _openCalcBuyModal("real"));
  $("btnBoughtPaperFromCalc").addEventListener("click", () => _openCalcBuyModal("paper"));

  // AI Actions
  $("btnAiRiskCheck").addEventListener("click", () => {
    const d = state.currentDetail;
    if (!d) return;
    showAiModal(`AI 排雷 · ${d.name}(${d.code})`, () => api(`/api/ai/risk-check/${d.code}`, { method: "POST" }));
  });
  $("btnAiCritiquePlan").addEventListener("click", () => {
    const d = state.currentDetail;
    const c = state.lastCalcResult;
    if (!d || !c) return;
    const maxRiskVal = $("calcMaxRisk").value.trim() === "" ? c.max_risk_yuan : Number($("calcMaxRisk").value);
    showAiModal(`AI 交易计划挑刺 · ${d.name}(${d.code})`, () =>
      api("/api/ai/critique-plan", {
        method: "POST",
        body: {
          code: d.code,
          ...c,
          max_risk_yuan: maxRiskVal,
          buy_reason: "图表联动测算入场计划",
        },
      })
    );
  });
  $("btnAiJournalReview").addEventListener("click", () => {
    const acct = state.journalAccountType || "real";
    const label = acct === "paper" ? "模拟盘账本" : "实盘账本";
    showAiModal(`AI 复盘教练诊断 · ${label}`, () =>
      api("/api/ai/journal-review", { method: "POST", body: { account_type: acct } })
    );
  });
  $("btnCopyAiPrompt").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("aiModalPrompt").textContent);
      toast("提示词已复制，可直接粘贴到 ChatGPT / Gemini");
    } catch (_) {
      toast("请手动选中上方黄色框内容复制");
    }
  });

  // Buy / Sell / Edit trade modal confirmations
  $("btnConfirmBuy").addEventListener("click", async () => {
    const code = $("b_code").value.trim();
    const buyPrice = Number($("b_price").value || 0);
    if (!/^[0-9]{1,6}$/.test(code) || !Number(code) || buyPrice <= 0) {
      toast("请填好股票代码和买入价格");
      return;
    }
    const sel = $("b_strategy");
    const stName = sel.options[sel.selectedIndex]?.text || "";
    const acctType = $("b_account_type").value === "paper" ? "paper" : "real";
    const button = $("btnConfirmBuy");
    if (button.disabled) return;
    button.disabled = true;
    const key = button.dataset.request;
    let recorded;
    try {
      recorded = await api("/api/trades", {
      method: "POST",
      body: {
        request_id: key,
        account_type: acctType,
        code,
        name: $("b_name").value.trim() || code,
        buy_date: $("b_date").value,
        account_id: $("b_alias").value.trim(), origin: $("b_origin").value,
        execution_time: positionsView.time("b_time"), buy_fee: positionsView.fee("b_fee"),
        strategy_id: sel.value,
        strategy_name: stName,
        buy_price: buyPrice,
        shares: Number($("b_shares").value),
        soft_stop: Number($("b_soft_stop").value || 0) || undefined,
        hard_stop: Number($("b_hard_stop").value || 0) || undefined,
        target_price: Number($("b_target").value || 0) || undefined,
        planned_hold_days: Number($("b_hold_days").value || 5),
        buy_reason: $("b_reason").value.trim(),
      },
    });
    } catch(e) {
      if (e.status === 400) return toast(e.message);
      try { recorded = await api("/api/trade-requests/"+key); } catch (_) {}
      if (!recorded?.trade) return toast("提交结果待核，请先核对日记。当前窗口重试沿用原请求号。");
    } finally { button.disabled = false; }
    if (recorded.trade?.budget_warning) alert(recorded.trade.budget_warning);
    closeModal("buyModalBackdrop");
    if (acctType === "paper") {
      toast("已记入【模拟盘测试账本】（独立统计，不污染实盘资金）");
    } else {
      toast("已记入【实盘操盘日记】，并同步开启卖出四问盯盘");
    }
    loadOverview();
    if (state.page === "journal") loadJournalPage();
    loadWatchlist();
  });

  $("btnConfirmSell").addEventListener("click", () => positionsView.sell());

  $("btnConfirmEditTrade").addEventListener("click", async () => {
    const id = $("et_trade_id").value;
    try { await api(`/api/trades/${id}`, {
      method: "PUT",
      body: {
        soft_stop: Number($("et_soft_stop").value || 0),
        hard_stop: Number($("et_hard_stop").value || 0),
        target_price: Number($("et_target").value || 0),
        planned_hold_days: Number($("et_hold_days").value || 5),
        buy_reason: $("et_reason").value.trim(),
        review_note: $("et_review").value.trim(),
      },
    });
    } catch(e) { return toast("更新失败 " + e.message); }
    await loadWatchlist();
    if (state.selectedTrade?.id === Number(id)) await openStockChart(state.currentCode,false,Number(id));
    closeModal("editTradeModalBackdrop");
    toast("已更新止损/移动止盈价位，盘中盯盘将立刻按新价位预警");
    loadOverview();
    if (state.page === "journal") loadJournalPage();
  });

  // Settings actions
  $("s_ai_provider").addEventListener("change", toggleAiProviderUI);
  $("btnSaveAccountSettings").addEventListener("click", async () => {
    const res = await api("/api/settings", {
      method: "PUT",
      body: {
        account: {
          total_asset: Number($("s_total_asset").value),
          ledger_complete: $("s_complete").checked,
          net_transfers: Number($("s_net_transfers").value),
          max_risk_yuan: Number($("s_max_risk_yuan").value || 80),
          min_rr: Number($("s_min_rr").value || 1.5),
          commission_wan: Number($("s_commission_wan").value || 2.5),
          min_commission_5: $("s_min_commission_5").checked,
          soft_stop_pct: Number($("s_soft_stop_pct").value || 4.5),
          hard_stop_pct: Number($("s_hard_stop_pct").value || 7.5),
          target_pct: Number($("s_target_pct").value || 10.0),
          default_hold_days: Number($("s_default_hold_days").value || 20),
        },
      },
    });
    state.settings = res.settings;
    toast("账户与风控默认参数已保存");
  });

  $("btnSaveAiSettings").addEventListener("click", async () => {
    const res = await api("/api/settings", {
      method: "PUT",
      body: {
        ai: {
          provider: $("s_ai_provider").value,
          base_url: $("s_ai_base_url").value.trim(),
          api_key: $("s_ai_api_key").value.trim(),
          model: $("s_ai_model").value.trim(),
          gemini_api_key: $("s_gemini_api_key").value.trim(),
          gemini_model: $("s_gemini_model").value.trim(),
        },
      },
    });
    state.settings = res.settings;
    toast("AI 接口配置已保存到本地");
  });

  $("btnTestAi").addEventListener("click", () => {
    showAiModal("AI 接口连通性测试", () => api("/api/ai/test", { method: "POST" }));
  });

  function notifyForm() {
    const deskPopup = $("s_desktop_popup") ? $("s_desktop_popup").checked : (state.settings?.notify?.desktop_popup !== false);
    const voiceTts = $("s_voice_tts") ? $("s_voice_tts").checked : (state.settings?.notify?.voice_tts !== false);
    const cooldownMode = $("s_cooldown_mode") ? $("s_cooldown_mode").value : (state.settings?.notify?.cooldown_mode || "30m");
    return {
          desktop_popup: deskPopup,
          voice_tts: voiceTts,
          cooldown_mode: cooldownMode,
          feishu_enabled: $("s_feishu_enabled").checked,
          feishu_webhook: $("s_feishu_webhook").value.trim(),
          feishu_secret: $("s_feishu_secret").value.trim(),
          feishu_keyword: $("s_feishu_keyword").value.trim(),
          dingtalk_enabled: $("s_dingtalk_enabled").checked,
          dingtalk_webhook: $("s_dingtalk_webhook").value.trim(),
          dingtalk_secret: $("s_dingtalk_secret").value.trim(),
          dingtalk_keyword: $("s_dingtalk_keyword").value.trim(),
          email: {
            enabled: $("s_email_enabled").checked,
            sender: $("s_email_sender").value.trim(),
            auth_code: $("s_email_auth_code").value.replace(/\s+/g, "").trim(),
            receiver: $("s_email_receiver").value.trim(),
          },
        };
  }

  async function saveNotifySettings(silent = false) {
    const notify = notifyForm();
    if (notify.desktop_popup) requestDesktopNotifPermissionIfNeeded();
    const obsMaxRaw = $("s_obs_daily_max_alerts") ? Number($("s_obs_daily_max_alerts").value || 0) : 0;
    const obsDailyMax = Number.isFinite(obsMaxRaw) ? Math.max(0, Math.round(obsMaxRaw)) : 0;
    const res = await api("/api/settings", {
      method: "PUT",
      body: {
        notify,
        schedule: {
          near_alert_pct: $("s_near_alert_pct").value.trim() === "" ? 0.5 : Math.max(0, Number($("s_near_alert_pct").value)),
          intraday_poll_seconds: Math.max(15, Number($("s_poll_seconds").value || 30)),
          auto_start_monitor: $("s_auto_start_monitor").checked,
          holding_exit_observation: $("s_holding_exit_observation").checked,
          holding_add_observation: $("s_holding_add_observation").checked,
          v1_research_signal_watch: $("s_v1_research_signal_watch") ? $("s_v1_research_signal_watch").checked : false,
        },
        discovery: {
          obs_daily_max_alerts: obsDailyMax,
          v1_research_enabled: $("s_v1_research_enabled") ? $("s_v1_research_enabled").checked : true,
          v1_research_external_push: $("s_v1_research_external_push") ? $("s_v1_research_external_push").checked : false,
        },
      },
    });
    state.settings = res.settings;
    syncNotifyQuickPanel();
    await loadSettingsPage();
    if (!silent) toast("推送通道与盘中盯盘预警配置已保存");
  }

  ["s_v1_research_enabled", "s_v1_research_signal_watch", "s_v1_research_external_push",
    "s_holding_exit_observation", "s_holding_add_observation",
    "s_desktop_popup", "s_voice_tts", "s_dingtalk_enabled", "s_feishu_enabled", "s_email_enabled"
  ].forEach((id) => {
    const el = $(id);
    if (el) el.addEventListener("change", () => renderResearchSwitchSummary());
  });

  function showNotifyTestBox(isOk, lines) {
    const box = $("notifyTestResultBox");
    if (!box) return;
    box.style.display = "block";
    box.style.background = isOk ? "#f0fdf4" : "#fef2f2";
    box.style.border = `1px solid ${isOk ? "#86efac" : "#fecaca"}`;
    box.style.color = isOk ? "#166534" : "#991b1b";
    box.innerHTML = lines.map((l) => `<div>${esc(l)}</div>`).join("");
  }

  window.setNotifyPreset = async function (mode) {
    $("s_feishu_enabled").checked = mode === "feishu" || mode === "all";
    $("s_dingtalk_enabled").checked = mode === "dingtalk" || mode === "all";
    $("s_email_enabled").checked = mode === "email" || mode === "all";
    toast("已调整勾选，点击保存后生效");
  };

  async function runNotifyTest(channel = "all") {
    const btn = $("btnTestNotify");
    btn.disabled = true;
    btn.textContent = "发送中...";
    try {
      const notify = Object.fromEntries(Object.entries(notifyForm()).filter(([key]) =>
        channel === "all" || key === channel || key.startsWith(channel+"_")));
      const res = await api("/api/notify/test", { method: "POST", body: { channel,notify } });
      const lines = [];
      if (res.channels?.length) {
        lines.push(`平台接受（手机请自行确认）：${res.channels.join("、")}`);
      }
      if (res.errors?.length) {
        for (const err of res.errors) lines.push(`❌ ${err}`);
      }
      if (!lines.length) {
        lines.push("⚠ 当前没有勾选任何推送通道！请先勾选飞书、钉钉或 QQ 邮箱（或点上方快捷模式按钮）。");
      }
      showNotifyTestBox(res.ok && !res.errors?.length, lines);
      toast(lines[0]);
    } catch (e) {
      showNotifyTestBox(false, [`❌ 测试发送异常：${e.message}`]);
      toast("测试发送异常：" + e.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "测试已勾选通道";
    }
  }

  window.testSingleNotify = (ch) => runNotifyTest(ch);

  $("clearSecrets").onclick = async () => {
    const choice = prompt("输入要清除的通道 feishu / dingtalk / email / ai");
    const fields = {
      feishu:["notify.feishu_webhook","notify.feishu_secret"],
      dingtalk:["notify.dingtalk_webhook","notify.dingtalk_secret"],
      email:["notify.email.auth_code","notify.email.sender","notify.email.receiver"],
      ai:["ai.api_key","ai.gemini_api_key"]
    };
    if (!Object.hasOwn(fields,choice) || !confirm("确认清除 " + choice + " 的本机凭据？")) return;
    const body = {clear_fields:fields[choice]};
    if (choice !== "ai") body.notify = choice === "email" ? {email:{enabled:false}} : {[choice+"_enabled"]:false};
    try {
      await api("/api/settings",{method:"PUT",body});
      await loadSettingsPage();
    } catch(e) { toast(e.message); }
  };
  $("btnSaveNotifySettings").addEventListener("click", () => saveNotifySettings(false).catch(e => toast(e.message)));
  $("btnTestNotify").addEventListener("click", () => runNotifyTest("all"));

  $("btnApplySchedule").addEventListener("click", async () => {
    const res = await api("/api/schedule/windows", {
      method: "POST",
      body: { enabled: $("s_auto_scan_enabled").checked, time: $("s_auto_scan_time").value },
    });
    toast(res.message);
  });

  $("btnUpdateWatchlistData").addEventListener("click", () => triggerDataUpdate("watchlist"));
  $("btnUpdateAllData").addEventListener("click", () => triggerDataUpdate("all"));
  $("btnUpdateFundamentalsSettings").addEventListener("click", triggerFundamentalsUpdate);

  $("inputRestoreBackup").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const json = JSON.parse(await file.text());
      const hasTrades = Object.prototype.hasOwnProperty.call(json, "trades");
      const tradeCount = Array.isArray(json.trades) ? json.trades.length : 0;
      if (hasTrades && tradeCount===0) {
        if (!confirm("危险：空 trades 将清空实盘和模拟盘全部交易。确定清空？")) return;
        json._confirm_empty=true;
      }
      const warnMsg = hasTrades
        ? `即将导入备份，其中包含 trades 字段（共 ${tradeCount} 笔），这会用备份内容覆盖当前【实盘账本】与【模拟盘账本】的全部交易记录（脱敏备份不会清空你本机已保存的密钥/授权码）。\n\n确认继续恢复吗？`
        : "即将导入备份（未包含 trades 字段，将保留当前实盘与模拟盘交易记录；脱敏备份不会清空本机密钥/授权码）。\n\n确认继续恢复吗？";
      if (!confirm(warnMsg)) {
        e.target.value = "";
        return;
      }
      try {
        await api("/api/backup/import", { method: "POST", body: json });
      } catch (firstErr) {
        if (String(firstErr.message || "").includes("account_type")) {
          const choice = prompt(
            "检测到旧版备份中的交易记录缺少账户类型（account_type），系统拒绝静默归入实盘。\n请输入要归入的账本类型：paper（模拟盘）或 real（实盘）：",
            "paper"
          );
          if (!choice || !["paper", "real"].includes(choice.trim().toLowerCase())) {
            throw new Error("已取消导入（未指定旧记录账户类型）");
          }
          await api("/api/backup/import", {
            method: "POST",
            body: { ...json, _legacy_account_type: choice.trim().toLowerCase() },
          });
        } else {
          throw firstErr;
        }
      }
      toast("备份恢复成功！");
      loadOverview();
      loadSettingsPage();
    } catch (err) {
      toast("恢复备份失败：" + err.message);
    }
    e.target.value = "";
  });

  // v1.7.1 全市场盘中动态发现开关（严格按服务端回读同步，绝不因前端渲染异常反写开关）
  async function resyncDiscoveryFromServer(errHint) {
    try {
      const latest = await api("/api/discovery/status");
      renderDiscoveryStatusBar(latest);
    } catch (_) {
      setDiscoveryUnknown(errHint || "未能从后端回读开关状态，请刷新核对");
    }
  }

  if ($("chkDiscEnabled")) {
    $("chkDiscEnabled").addEventListener("change", async (e) => {
      const targetVal = e.target.checked;
      e.target.disabled = true;
      let res = null;
      try {
        res = await api("/api/discovery/toggle", { method: "POST", body: { enabled: targetVal } });
      } catch (err) {
        toast("切换失败：" + err.message);
        await resyncDiscoveryFromServer("切换请求失败：" + err.message);
        return;
      }
      // API succeeded: sync UI from server response; isolate any render exception from API success!
      try {
        e.target.checked = Boolean(res.enabled);
        renderDiscoveryStatusBar(res);
        toast(res.enabled ? "已开启全市场盘中动态发现" : "已暂停全市场盘中动态发现（实盘持仓风控与当日作废/额度照常有效）");
      } catch (renderErr) {
        e.target.checked = Boolean(res.enabled);
        e.target.disabled = false;
        toast("服务端已切换成功，但页面状态渲染异常：" + renderErr.message);
      }
    });
  }

  if ($("chkDiscPushLive")) {
    $("chkDiscPushLive").addEventListener("change", async (e) => {
      const targetVal = e.target.checked;
      if (targetVal) {
        const ok = confirm(
          "确认要手动开启【动态发现正式推手机】吗？\n\n" +
            "• 范围说明：本开关仅控制盘中全市场动态新机会的手机推送；原有实盘持仓止损/止盈与手动星标提醒独立运行。\n" +
            "• 验收要求：建议先在工程观察模式下完整运行至少 1 个交易日（09:20–15:10），核对覆盖率、时效与拟推送记录无误后再开启。\n" +
            "• 前置条件：须已在「设置与 AI」开启至少一个手机通知通道（钉钉/飞书/QQ邮箱）。"
        );
        if (!ok) {
          e.target.checked = Boolean(state.discovery?.push_live_enabled);
          return;
        }
      }
      e.target.disabled = true;
      let res = null;
      try {
        res = await api("/api/discovery/toggle", { method: "POST", body: { push_live_enabled: targetVal } });
      } catch (err) {
        toast("切换失败：" + err.message);
        await resyncDiscoveryFromServer("切换请求失败：" + err.message);
        return;
      }
      try {
        e.target.checked = Boolean(res.push_live_enabled);
        renderDiscoveryStatusBar(res);
        toast(res.push_live_enabled ? "已手动开启【动态发现正式推手机】" : "已切回工程观察模式（动态机会仅本地记录拟推送，不推手机）");
      } catch (renderErr) {
        e.target.checked = Boolean(res.push_live_enabled);
        e.target.disabled = false;
        toast("服务端已更新开关，但页面状态渲染异常：" + renderErr.message);
      }
    });
  }

  if ($("btnDiscRunOnce")) {
    $("btnDiscRunOnce").addEventListener("click", async () => {
      const btn = $("btnDiscRunOnce");
      discoveryManualBusy = true;
      btn.disabled = true;
      btn.textContent = "扫描中...";
      try {
        const res = await api("/api/discovery/run-once", { method: "POST" });
        renderDiscoveryStatusBar(res);
        toast(res.last_summary || "已完成一轮可达池扫描");
      } catch (err) {
        toast("扫描失败：" + err.message);
      } finally {
        discoveryManualBusy = false;
        btn.disabled = !state.discoveryConfirmed;
        btn.textContent = "立即扫描可达池";
      }
    });
  }
}

window.openDynamicCandidatesTab = function () {
  state.watchTab = "dynamic";
  document.querySelectorAll(".watch-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.wtab === "dynamic");
  });
  switchPage("chart");
  setTimeout(renderWatchlist, 60);
};

window.dismissDiscoverySignal = async function (ev, signalId) {
  ev.stopPropagation();
  try {
    const res = await api(`/api/discovery/dismiss/${encodeURIComponent(signalId)}`, { method: "POST" });
    if (res.discovery) renderDiscoveryStatusBar(res.discovery);
    renderWatchlist();
    toast("已标记放弃该计划，对应资金占位已释放");
  } catch (err) {
    toast("释放失败：" + err.message);
  }
};

// ---------------- 启动 + 后台预警弹窗/TTS 语音与 15s 只读共享状态同步 ----------------
let _lastKnownAlertId = null;
let _alertFeedKey = null;
let _liveFailCount = 0;
let pollInProgress = false;

async function collectAlerts() {
  let initial = _lastKnownAlertId === null;
  let after = _lastKnownAlertId;
  const rows = [];
  let page;
  do {
    page = await api("/api/alerts" + (after == null ? "" : "?after=" + after));
    const feedKey = page.ledger + ":" + (page.instance || "");
    if (_alertFeedKey !== null && feedKey !== _alertFeedKey) {
      // A restored snapshot can reuse row IDs. Read its current tail before playing new alerts.
      _lastKnownAlertId = null;
      _alertFeedKey = null;
      initial = true;
      after = null;
      rows.length = 0;
      continue;
    }
    const list = page.alerts || [];
    rows.push(...list);
    if (initial || list.length < 100) break;
    const next = Math.max(...list.map(a => a.id));
    if (next <= after) break;
    after = next;
  } while (true);
  const unread = page.unread ?? rows.filter(a => !a.is_read).length;
  $("alertUnreadDot").style.display = unread ? "inline-flex" : "none";
  $("alertUnreadDot").textContent = unread;
  _alertFeedKey = page.ledger + ":" + (page.instance || "");
  const key = "astock-alert-cursor:" + _alertFeedKey;
  let seen = _lastKnownAlertId ?? 0;
  try { seen = Math.max(seen, Number(localStorage.getItem(key)) || 0); } catch (_) {}
  if (!initial) {
    const rank = a => /stop_loss|take_profit/.test(a.alert_type) || a.title?.includes("失联") ? 0 : 1;
    const unique = new Map(rows.filter(a => a.id > seen).map(a => [a.id,a]));
    for (const a of [...unique.values()].sort((a,b) => rank(a)-rank(b) || a.id-b.id)) {
      deliverLocalAlert(a);
    }
  }
  _lastKnownAlertId = rows.reduce((last,a) => Math.max(last,a.id), _lastKnownAlertId ?? 0);
  // Opening another tab must not consume events that an existing tab is about to play.
  if (!initial && _lastKnownAlertId > seen) {
    try { localStorage.setItem(key, String(_lastKnownAlertId)); } catch (_) {}
  }
}

async function pollAlertsQuietly() {
  if (pollInProgress) return;
  pollInProgress = true;
  try {
    if (navigator.locks) await navigator.locks.request("astock-web-alerts", collectAlerts);
    else await collectAlerts();
  } catch (_) {
    $("alertUnreadDot").style.display = "inline-flex";
    $("alertUnreadDot").textContent = "离线";
  } finally { pollInProgress = false; }
}


let liveRequest, liveTimer, lastLocal = "";
async function pollLiveStatus(forceVisible = false) {
  if (liveRequest) return;
  liveRequest = new AbortController();
  const timer = setTimeout(()=>liveRequest.abort(),5500);
  try { await queryLive(forceVisible, liveRequest.signal); }
  finally {
    clearTimeout(timer);
    clearTimeout(liveTimer);
    liveRequest = null;
    liveTimer = setTimeout(()=>pollLiveStatus(),Math.min(60000,15000*2**Math.min(2,_liveFailCount)));
  }
}
async function queryLive(forceVisible, signal) {
  if (!forceVisible && document.hidden) return;
  let res = null;
  try {
    res = await api("/api/live-status",{signal});
    if (!res.market || !res.discovery) throw new SyntaxError("状态缺少字段");
    if (res.instance && window.liveInstance && res.instance!==window.liveInstance) {
      _lastKnownAlertId=null;
      toast("已连接新进程，请核对当前账本");
    }
    window.liveInstance=res.instance;
    lastLocal=res.server_time;
    $("backendPulse").textContent="本地 v"+res.version+" · "+lastLocal;
    workbenchLog.show(res);
  } catch (err) {
    _liveFailCount += 1;
    const kind = signal.aborted ? "本地超时" : err instanceof SyntaxError ? "JSON 解析失败" :
      err.isNetwork ? "浏览器连接失败" : err.status===404 ? "404 接口版本不符" : "HTTP "+err.status;
    $("backendPulse").textContent=kind+" · 上次连接 "+(lastLocal||"未知");
    const badge = $("topMarketBadge");
    if (err.isNetwork) {
      if (_liveFailCount >= 2 && badge) {
        badge.className = "badge badge-red";
        badge.textContent = "⚠ 后端断网/未连接·请检查服务";
      }
      if (_liveFailCount >= 2) setDiscoveryUnknown("后端断网或服务已停止，盘中发现状态未确认");
    } else if (err.status === 404) {
      if (badge) {
        badge.className = "badge badge-red";
        badge.textContent = "⚠ 接口缺失(404)·请强刷/核对版本";
      }
      setDiscoveryUnknown("只读状态接口 /api/live-status 返回 404，请核对后端版本是否已重启到 v1.8.0");
    } else if (err.status >= 500) {
      if (badge) {
        badge.className = "badge badge-red";
        badge.textContent = `⚠ 后端服务异常(${err.status})`;
      }
      setDiscoveryUnknown(`后端返回 HTTP ${err.status}：${err.message}`);
    } else {
      setDiscoveryUnknown(`状态查询异常：${err.message}`);
    }
    return;
  }

  _liveFailCount = 0;
  try {
    if (res.market) {
      const prior = state.overview?.market;
      if (prior?.close_pending && !res.market.close_pending && res.market.freshness==="confirmed_close") {
        loadOverview();
        if (state.page==="chart") refreshCurrentChartLive(true);
      }
      if (state.overview) state.overview.market = res.market;
      renderMarketHeader(res.market);
    }
    if (res.monitor_state) updateMonitorUI(res.monitor_state);
    if (res.discovery) renderDiscoveryStatusBar(res.discovery);
    if (res.unread_alerts != null && $("alertUnreadDot")) {
      $("alertUnreadDot").style.display = res.unread_alerts > 0 ? "inline-flex" : "none";
      $("alertUnreadDot").textContent = res.unread_alerts;
    }
  } catch (renderErr) {
    // Strictly separate JS render errors from backend disconnect!
    if ($("discSubLine")) {
      $("discSubLine").style.color = "#b91c1c";
      $("discSubLine").textContent = `⚠ 页面渲染异常（后端正常在线）：${renderErr.message}`;
    }
  }
}

async function boot() {
  bindEvents();
  try {
    const s = await api("/api/settings");
    state.settings = s.settings;
    syncNotifyQuickPanel();
  } catch (err) {
    setDiscoveryUnknown("加载本地配置失败：" + err.message);
  }
  pollLiveStatus(true);
  await pollAlertsQuietly();
  await loadOverview();
  setInterval(pollAlertsQuietly, 12000);
  window.addEventListener("online",()=>pollLiveStatus(true));
  document.addEventListener("visibilitychange",()=>{if(!document.hidden) pollLiveStatus(true);});
}

boot();
