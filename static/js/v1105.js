/* v1.10.5 UI module:
 * - Settings: Monitor templates & alert modes, P0-P4 per-event alert policy table, daily prep schedule
 * - Chart/Calculator: Unified one-click plan fill, multi-scenario comparison, expiry re-verification, unsaved-input guard
 * - Operations/Health: Why-no-alert diagnostics, premarket readiness self-check, alert review stats
 */
(function () {
  "use strict";

  const $id = (id) => document.getElementById(id);
  const escHtml = (s) =>
    String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");

  async function req(url, opts = {}) {
    if (typeof window.api === "function") return window.api(url, opts);
    const res = await fetch(url, {
      method: opts.method || "GET",
      headers: opts.body ? { "Content-Type": "application/json" } : undefined,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    return data;
  }

  function showToast(msg) {
    if (typeof window.toast === "function") window.toast(msg);
  }

  // ---- Unsaved calculator input guard (§6.4) ----
  window._v1105CalcDirty = false;
  function bindCalcDirtyGuard() {
    for (const id of ["calcBuyPrice", "calcSoftStop", "calcHardStop", "calcTargetPrice", "calcShares", "calcMaxRisk"]) {
      const el = $id(id);
      if (el && !el.dataset.v1105Guard) {
        el.dataset.v1105Guard = "1";
        el.addEventListener("input", () => {
          window._v1105CalcDirty = true;
        });
      }
    }
  }

  // ---- §6 Unified One-Click Calculator Fill + Multi-Scenario Comparison ----
  async function v1105FillCalculator(code, opts = {}) {
    const cleanCode = String(code || (window.state && window.state.currentCode) || "").trim();
    if (!cleanCode) {
      showToast("请先选择股票后再一键填入科学计算器");
      return null;
    }
    if (typeof window.openStockChart === "function" && (!window.state || window.state.currentCode !== cleanCode || window.state.page !== "chart")) {
      await window.openStockChart(cleanCode, false);
    }
    const box = $id("v1105CalcPlanBox");
    if (box) box.innerHTML = `<div class="muted" style="font-size:12px">正在向后端重新核验行情、结构、资金并生成完整交易方案...</div>`;
    try {
      const data = await req("/api/v1105/calc/plan", {
        method: "POST",
        body: { code: cleanCode, ...opts },
      });
      const f = data.fill_fields || {};
      const shouldFill = opts.force_fill !== false;
      if (shouldFill) {
        if ($id("calcMaxRisk") && f.max_risk_yuan > 0) $id("calcMaxRisk").value = f.max_risk_yuan;
        if ($id("calcBuyPrice") && f.buy_price > 0) $id("calcBuyPrice").value = Number(f.buy_price).toFixed(2);
        if ($id("calcSoftStop") && f.soft_stop > 0) $id("calcSoftStop").value = Number(f.soft_stop).toFixed(2);
        if ($id("calcHardStop") && f.hard_stop > 0) $id("calcHardStop").value = Number(f.hard_stop).toFixed(2);
        if ($id("calcTargetPrice")) $id("calcTargetPrice").value = f.target_price > 0 ? Number(f.target_price).toFixed(2) : "";
        if ($id("calcShares")) $id("calcShares").value = f.shares >= 100 ? f.shares : "";
        window._v1105CalcDirty = false;
        if (typeof window.recalculateAndDrawLines === "function") {
          await window.recalculateAndDrawLines({ autoApplyShares: false });
        }
      }
      renderCalcPlanComparison(data);
      showToast(data.plan?.feasible_formal ? `已一键填入 ${data.name}(${data.code}) 完整方案（仅临时试算）` : `已填入 ${data.name}(${data.code}) 试算（当前无可行正式方案，请看风控提示）`);
      return data;
    } catch (e) {
      if (box) box.innerHTML = `<div style="color:#b91c1c;font-size:12px">方案核验失败：${escHtml(e.message)}</div>`;
      showToast("方案核验失败：" + e.message);
      return null;
    }
  }
  window.v1105FillCalculator = v1105FillCalculator;

  function renderCalcPlanComparison(data) {
    const box = $id("v1105CalcPlanBox");
    if (!box || !data) return;
    const ver = data.verification || {};
    const sep = data.prices_strictly_separated || {};
    const sr = sep.structural_ref || {};
    const pt = sep.planned_trade || {};
    const fc = sep.forecast_ref || {};
    const pl = data.plan || {};
    const warns = [...(ver.warnings || []), ...(pl.unmet_risk_conditions || [])];
    const warnHtml = warns.length
      ? `<div style="margin:6px 0;padding:6px 8px;border-radius:6px;background:#fef2f2;border:1px solid #fecaca;color:#991b1b;font-size:11.5px">${warns.map((w) => `• ${escHtml(w)}`).join("<br>")}</div>`
      : "";
    const scRows = (data.scenarios || [])
      .map(
        (s) => `
      <tr>
        <td><b>${escHtml(s.label)}</b><div class="muted" style="font-size:10.5px">${escHtml(s.note || "")}</div></td>
        <td class="num">${s.buy_price || "--"}</td>
        <td class="num">${s.target_price || "--"}</td>
        <td class="num">${s.shares || 0}</td>
        <td class="num">${s.hard_net_loss != null ? Number(s.hard_net_loss).toFixed(1) : "--"}</td>
        <td class="num">${s.target_net_profit != null ? Number(s.target_net_profit).toFixed(1) : "--"}</td>
        <td class="num">${s.net_rr != null ? Number(s.net_rr).toFixed(2) : "--"}</td>
        <td><span class="badge ${s.feasible ? "badge-green" : "badge-gray"}">${s.feasible ? "可行" : "不可行"}</span></td>
      </tr>`
      )
      .join("");
    box.innerHTML = `
      <div style="margin-top:8px;padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:#f8fafc;font-size:12px">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px">
          <span><b>${escHtml(data.name)}(${escHtml(data.code)})</b> · <span class="badge ${pl.feasible_formal ? "badge-green" : "badge-red"}">${escHtml(pl.feasible_label || "--")}</span></span>
          <span class="muted" style="font-size:11px">重核时间 ${escHtml(ver.reverified_at || "")} · 仅临时试算，不改账本</span>
        </div>
        ${warnHtml}
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:6px;margin-top:6px;font-size:11.5px">
          <div><b>结构参考价：</b>L5=${sr.prior_l5 ?? "--"} / 支撑=${sr.effective_support ?? "--"} / 60高=${sr.high_60d ?? "--"}</div>
          <div><b>计划交易价：</b>买=${pt.buy_price ?? "--"} / 上限=${pt.max_reasonable_buy_price ?? "--"} / 硬损=${pt.hard_stop ?? "--"} / 目标=${pt.target_price ?? "--"}</div>
          <div><b>量化预测价(参考)：</b>日线=${fc.daily_t1 ? fc.daily_t1.pred_price : "--"} / 5m=${fc.rolling_5m ? fc.rolling_5m.pred_price : "--"}</div>
          <div><b>T+1与费用：</b>${escHtml(pl.t1_lock_note || "")} · 保本=${pl.breakeven_price ?? "--"}</div>
        </div>
        <details style="margin-top:6px" open>
          <summary style="cursor:pointer;font-weight:600">多方案对比（当前价 / 等待低位 / 反推买价 / 100·200·300股）</summary>
          <div class="table-wrap" style="margin-top:6px">
            <table style="font-size:11.5px">
              <thead><tr><th>方案</th><th>买价</th><th>目标</th><th>股数</th><th>硬损亏(元)</th><th>目标净利</th><th>扣费比</th><th>状态</th></tr></thead>
              <tbody>${scRows}</tbody>
            </table>
          </div>
        </details>
      </div>`;
  }

  // ---- §3.2 & §3.3 Monitor Templates & Alert Modes (Settings) ----
  async function loadMonitorTemplatesUI() {
    const box = $id("v1105MonitorTemplatesBox");
    if (!box) return;
    try {
      const res = await req("/api/v1105/monitor_templates");
      const cfg = res.config || {};
      const sel = new Set(cfg.templates || []);
      const tplHtml = (res.templates || [])
        .map(
          (t) => `
        <label style="display:inline-flex;align-items:center;gap:4px;margin:0 12px 6px 0;font-size:12.5px">
          <input type="checkbox" class="v1105-mt-tpl" value="${escHtml(t.id)}" ${sel.has(t.id) ? "checked" : ""}>
          <span>${escHtml(t.name)}</span>
          <span class="muted" style="font-size:11px">(${escHtml(t.realtime_note || "")})</span>
        </label>`
        )
        .join("");
      const modeOpts = Object.entries(res.alert_modes || {})
        .map(([k, v]) => `<option value="${escHtml(k)}" ${cfg.alert_mode === k ? "selected" : ""}>${escHtml(v.label)} — ${escHtml(v.desc)}</option>`)
        .join("");
      const matchOpts = Object.entries(res.match_modes || {})
        .map(([k, v]) => `<option value="${escHtml(k)}" ${cfg.match === k ? "selected" : ""}>${escHtml(v)}</option>`)
        .join("");
      box.innerHTML = `
        <div style="margin-bottom:8px">${tplHtml}</div>
        <div class="grid-2" style="gap:10px">
          <div class="field"><label>多模板匹配方式</label><select id="v1105MtMatch">${matchOpts}</select></div>
          <div class="field"><label>提醒筛选模式</label><select id="v1105MtMode">${modeOpts}</select></div>
        </div>
        <div style="display:flex;align-items:center;gap:10px;margin-top:8px">
          <button type="button" class="btn btn-primary btn-sm" id="btnSaveV1105Mt">保存监控模板与筛选模式</button>
          <span class="muted" style="font-size:11.5px">配置指纹：<code>${escHtml(cfg.config_fingerprint || "")}</code>（先筛后发，普通股票仅触及五日低点绝不外发优质机会）</span>
        </div>`;
      $id("btnSaveV1105Mt").onclick = async () => {
        const templates = [...box.querySelectorAll(".v1105-mt-tpl:checked")].map((x) => x.value);
        if (!templates.length) return showToast("请至少选择一个监控模板");
        try {
          await req("/api/v1105/monitor_templates", {
            method: "POST",
            body: { templates, match: $id("v1105MtMatch").value, alert_mode: $id("v1105MtMode").value },
          });
          showToast("已保存监控模板与筛选模式");
          await loadMonitorTemplatesUI();
        } catch (e) {
          showToast("保存失败：" + e.message);
        }
      };
    } catch (e) {
      box.innerHTML = `<div class="muted">加载监控模板失败：${escHtml(e.message)}</div>`;
    }
  }

  // ---- §4 P0-P4 Alert Policy Table (Settings) ----
  async function loadAlertPolicyUI() {
    const box = $id("v1105AlertPolicyBox");
    if (!box) return;
    try {
      const res = await req("/api/v1105/alert_policy");
      const pol = res.policy || {};
      const cat = res.catalog || {};
      const rules = pol.rules || {};
      const modes = cat.quick_modes || {};
      const cdChoices = cat.cooldown_choices || [0, 1, 3, 5, 10, 15, 30, 60];
      const modeBtns = Object.entries(modes)
        .map(
          ([k, m]) =>
            `<button type="button" class="btn btn-sm ${pol.mode === k ? "btn-primary" : ""}" data-qmode="${escHtml(k)}" title="${escHtml(m.desc)}">${escHtml(m.label)}</button>`
        )
        .join("");

      const rowsHtml = (cat.events || [])
        .map((e) => {
          const r = rules[e.key] || {};
          const crit = !!e.critical;
          const cdVal = r.cooldown_min == null ? "default" : String(r.cooldown_min);
          const cdOpts =
            `<option value="default" ${cdVal === "default" ? "selected" : ""}>默认</option>` +
            cdChoices.map((c) => `<option value="${c}" ${cdVal === String(c) ? "selected" : ""}>${c}分</option>`).join("");
          const pOpts = (cat.priorities || ["P0", "P1", "P2", "P3", "P4"])
            .map((p) => {
              const pid = typeof p === "object" && p ? p.id : p;
              const plbl = typeof p === "object" && p ? (p.label || p.id) : p;
              return `<option value="${escHtml(pid)}" ${(r.priority || e.priority) === pid ? "selected" : ""}>${escHtml(plbl)}</option>`;
            })
            .join("");
          return `<tr data-evkey="${escHtml(e.key)}">
            <td><b>${escHtml(e.label)}</b>${e.note ? `<div class="muted" style="font-size:10.5px">${escHtml(e.note)}</div>` : ""}</td>
            <td><select class="ap-pri" ${crit ? "disabled" : ""} style="width:62px">${pOpts}</select></td>
            <td style="text-align:center"><input type="checkbox" class="ap-local" ${r.local_record !== false ? "checked" : ""} ${crit ? "disabled" : ""}></td>
            <td style="text-align:center"><input type="checkbox" class="ap-inapp" ${r.in_app ? "checked" : ""} ${crit ? "disabled" : ""}></td>
            <td style="text-align:center"><input type="checkbox" class="ap-desk" ${r.desktop ? "checked" : ""}></td>
            <td style="text-align:center"><input type="checkbox" class="ap-voice" ${r.voice ? "checked" : ""}></td>
            <td style="text-align:center"><input type="checkbox" class="ap-ding" ${r.dingtalk ? "checked" : ""}></td>
            <td style="text-align:center"><input type="checkbox" class="ap-fei" ${r.feishu ? "checked" : ""}></td>
            <td style="text-align:center"><input type="checkbox" class="ap-mail" ${r.email ? "checked" : ""}></td>
            <td><select class="ap-cd" ${crit ? "disabled" : ""} style="width:68px">${cdOpts}</select></td>
            <td><input type="number" class="ap-ps" min="0" max="10000" value="${Number(r.per_stock_daily_max || 0)}" style="width:54px" title="0=不限"></td>
            <td><input type="number" class="ap-dm" min="0" max="10000" value="${Number(r.daily_max || 0)}" style="width:54px" title="0=不限"></td>
            <td style="text-align:center"><input type="checkbox" class="ap-per" ${r.periodic_recheck ? "checked" : ""}></td>
          </tr>`;
        })
        .join("");

      box.innerHTML = `
        <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px">
          <span style="font-size:12px;font-weight:600">快捷提醒模式：</span>${modeBtns}
          <span style="margin-left:auto;display:flex;gap:6px;flex-wrap:wrap">
            <button type="button" class="btn btn-sm" data-bulk="select_all">全部选择</button>
            <button type="button" class="btn btn-sm" data-bulk="select_all_non_critical">全选非紧急</button>
            <button type="button" class="btn btn-sm" data-bulk="clear_non_critical">清空非紧急</button>
            <button type="button" class="btn btn-primary btn-sm" id="btnSaveV1105Policy">保存提醒管理表</button>
          </span>
        </div>
        <div class="muted" style="font-size:11.5px;margin-bottom:6px">
          P0 紧急持仓风控始终保留本地记录与应用内提醒，不受研究/机会配额或模式切换影响；外部渠道最终取「本表 ∩ 渠道总开关 ∩ 推送总开关」交集。单股/每日上限填 0 表示不限。
        </div>
        <div class="table-wrap" style="max-height:420px;overflow:auto">
          <table style="font-size:11.5px">
            <thead><tr>
              <th>事件</th><th>等级</th><th>本地</th><th>应用内</th><th>桌面</th><th>语音</th>
              <th>钉钉</th><th>飞书</th><th>QQ邮箱</th><th>冷却</th><th>单股/日</th><th>每日总计</th><th>周期复核</th>
            </tr></thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>`;

      for (const b of box.querySelectorAll("[data-qmode]")) {
        b.onclick = async () => {
          try {
            await req("/api/v1105/alert_policy", {
              method: "POST",
              body: { mode: b.dataset.qmode, apply_quick_mode: b.dataset.qmode !== "custom" },
            });
            showToast("已切换快捷提醒模式：" + b.textContent);
            await loadAlertPolicyUI();
          } catch (e) {
            showToast("切换失败：" + e.message);
          }
        };
      }
      for (const b of box.querySelectorAll("[data-bulk]")) {
        b.onclick = async () => {
          try {
            await req("/api/v1105/alert_policy", { method: "POST", body: { mode: "custom", bulk: b.dataset.bulk } });
            showToast("已应用批量设置：" + b.textContent);
            await loadAlertPolicyUI();
          } catch (e) {
            showToast("操作失败：" + e.message);
          }
        };
      }
      $id("btnSaveV1105Policy").onclick = async () => {
        const out = {};
        for (const tr of box.querySelectorAll("tbody tr[data-evkey]")) {
          const k = tr.dataset.evkey;
          const cd = tr.querySelector(".ap-cd").value;
          out[k] = {
            priority: tr.querySelector(".ap-pri").value,
            local_record: tr.querySelector(".ap-local").checked,
            in_app: tr.querySelector(".ap-inapp").checked,
            desktop: tr.querySelector(".ap-desk").checked,
            voice: tr.querySelector(".ap-voice").checked,
            dingtalk: tr.querySelector(".ap-ding").checked,
            feishu: tr.querySelector(".ap-fei").checked,
            email: tr.querySelector(".ap-mail").checked,
            cooldown_min: cd === "default" ? null : Number(cd),
            per_stock_daily_max: Number(tr.querySelector(".ap-ps").value || 0),
            daily_max: Number(tr.querySelector(".ap-dm").value || 0),
            periodic_recheck: tr.querySelector(".ap-per").checked,
          };
        }
        try {
          await req("/api/v1105/alert_policy", { method: "POST", body: { mode: "custom", rules: out } });
          showToast("已保存 P0–P4 提醒管理表");
          await loadAlertPolicyUI();
        } catch (e) {
          showToast("保存失败：" + e.message);
        }
      };
    } catch (e) {
      box.innerHTML = `<div class="muted">加载提醒管理表失败：${escHtml(e.message)}</div>`;
    }
  }

  // ---- §2.1 Daily Prep Schedule (Settings) ----
  async function loadPrepScheduleUI() {
    const box = $id("v1105PrepScheduleBox");
    if (!box) return;
    try {
      const s = await req("/api/v1105/prep_schedule");
      box.innerHTML = `
        <div class="grid-2" style="gap:10px;font-size:12.5px">
          <div class="field"><label><input type="checkbox" id="ps_postclose_on" ${s.postclose_update_enabled ? "checked" : ""}> 收盘后日线更新与次日筛选</label><input id="ps_postclose_time" type="time" value="${escHtml(s.postclose_update_time || "16:30")}"></div>
          <div class="field"><label><input type="checkbox" id="ps_prestart_on" ${s.premarket_start_enabled ? "checked" : ""}> 次交易日盘前自启与自检</label><input id="ps_prestart_time" type="time" value="${escHtml(s.premarket_start_time || "09:00")}"></div>
          <div class="field"><label><input type="checkbox" id="ps_prerecheck_on" ${s.premarket_recheck_enabled ? "checked" : ""}> 盘前候选池复核</label><input id="ps_prerecheck_time" type="time" value="${escHtml(s.premarket_recheck_time || "09:15")}"></div>
          <div class="field"><label>盘中自动监测启动时间</label><input id="ps_intraday_time" type="time" value="${escHtml(s.intraday_monitor_start_time || "09:25")}"></div>
          <div class="field"><label><input type="checkbox" id="ps_review_on" ${s.postclose_review_enabled ? "checked" : ""}> 收盘后自动核验与复盘</label><input id="ps_review_time" type="time" value="${escHtml(s.postclose_review_time || "15:10")}"></div>
          <div class="field"><label>交易日历与运行说明</label><div class="muted" style="font-size:11.5px">${escHtml(s.calendar_note || "")}<br>${escHtml(s.runtime_condition_note || "")}</div></div>
        </div>
        <button type="button" class="btn btn-primary btn-sm" id="btnSavePrepSched" style="margin-top:8px">保存每日准备时间</button>`;
      $id("btnSavePrepSched").onclick = async () => {
        try {
          await req("/api/v1105/prep_schedule", {
            method: "POST",
            body: {
              postclose_update_enabled: $id("ps_postclose_on").checked,
              postclose_update_time: $id("ps_postclose_time").value,
              premarket_start_enabled: $id("ps_prestart_on").checked,
              premarket_start_time: $id("ps_prestart_time").value,
              premarket_recheck_enabled: $id("ps_prerecheck_on").checked,
              premarket_recheck_time: $id("ps_prerecheck_time").value,
              intraday_monitor_start_time: $id("ps_intraday_time").value,
              postclose_review_enabled: $id("ps_review_on").checked,
              postclose_review_time: $id("ps_review_time").value,
            },
          });
          showToast("已保存每日自动准备时间（不覆盖现有账户/策略配置）");
        } catch (e) {
          showToast("保存失败：" + e.message);
        }
      };
    } catch (e) {
      box.innerHTML = `<div class="muted">加载每日准备时间失败：${escHtml(e.message)}</div>`;
    }
  }

  // ---- §10.2 & §2.2 & §9 Operations/Health Diagnostics ----
  async function loadHealthDiagnosticsUI() {
    const whyBox = $id("v1105WhyNoAlertBox");
    const readyBox = $id("v1105PremarketReadyBox");
    const revBox = $id("v1105AlertReviewBox");
    if (whyBox) {
      try {
        const w = await req("/api/v1105/health/why_no_alert");
        const rList = (w.reasons || [])
          .map((r) => `<li><b>${escHtml(r.label)}</b>：${escHtml(r.detail)}</li>`)
          .join("");
        const cList = (w.runtime_conditions || []).map((x) => `<li>${escHtml(x)}</li>`).join("");
        whyBox.innerHTML = `
          <div style="font-size:12.5px">
            <ul style="margin:4px 0 8px 18px">${rList}</ul>
            <div class="muted" style="font-size:11.5px">${escHtml(w.coverage_note || "")}</div>
            <details style="margin-top:6px"><summary style="cursor:pointer;font-size:12px">实际运行条件与送达口径说明</summary><ul style="margin:4px 0 0 18px;font-size:11.5px">${cList}</ul></details>
          </div>`;
      } catch (e) {
        whyBox.innerHTML = `<div class="muted">诊断加载失败：${escHtml(e.message)}</div>`;
      }
    }
    if (readyBox) {
      try {
        const rd = await req("/api/v1105/premarket/readiness");
        const badge = rd.overall_status === "ready" ? "badge-green" : rd.overall_status === "blocked" ? "badge-red" : "badge-yellow";
        const rows = (rd.items || [])
          .map((it) => `<tr><td>${escHtml(it.label)}</td><td><span class="badge ${it.status === "ok" ? "badge-green" : it.status === "blocked" ? "badge-red" : "badge-yellow"}">${escHtml(it.status)}</span></td><td>${escHtml(it.detail)}</td></tr>`)
          .join("");
        readyBox.innerHTML = `
          <div style="margin-bottom:6px;font-size:12.5px">综合状态：<span class="badge ${badge}">${escHtml(rd.overall_status)}</span> · 检查时间 ${escHtml(rd.checked_at || "")} · 应至完整日线 ${escHtml(rd.expected_daily_date || "")}</div>
          <div class="table-wrap"><table style="font-size:11.5px"><thead><tr><th>检查项</th><th>状态</th><th>详情</th></tr></thead><tbody>${rows}</tbody></table></div>`;
      } catch (e) {
        readyBox.innerHTML = `<div class="muted">盘前自检加载失败：${escHtml(e.message)}</div>`;
      }
    }
    if (revBox) {
      try {
        const st = await req("/api/v1105/alert_stats?limit=50");
        const evs = st.events || [];
        const rows = evs.length
          ? evs
              .slice(0, 20)
              .map(
                (e) => `<tr>
                <td>${escHtml(e.created_at)}</td><td>${escHtml(e.priority)}</td><td>${escHtml(e.code)}</td>
                <td>#${e.cycle_id}</td><td>${escHtml(e.ab_type)}</td><td class="num">${e.alert_price || "--"}</td>
                <td class="num">${e.post_alert_intraday_pct?.["15m"] ?? "--"}%</td>
                <td class="num">${e.post_alert_daily_pct?.["T+1"] ?? "--"}%</td>
                <td class="num">${e.executable_rule_sim_t1_net_pct ?? "--"}%</td>
                <td>${e.linked_real_trade_ids?.length ? "已关联#" + e.linked_real_trade_ids.join(",") : "未成交"}</td>
              </tr>`
              )
              .join("")
          : `<tr><td colspan="10" class="muted" style="text-align:center">暂无提醒事件复盘样本（研究版本 ${escHtml(st.research_version)}；不改变 2027 冻结评价协议）</td></tr>`;
        revBox.innerHTML = `
          <div class="muted" style="font-size:11.5px;margin-bottom:6px">研究版本：<code>${escHtml(st.research_version)}</code> · 2027前向协议未改动 · 共 ${st.total_events} 条（首次 ${st.by_cycle?.first || 0} / 多次 ${st.by_cycle?.repeat || 0}）</div>
          <div class="table-wrap"><table style="font-size:11.5px">
            <thead><tr><th>时间</th><th>等级</th><th>代码</th><th>周期</th><th>A/B</th><th>提醒价</th><th>+15m</th><th>T+1</th><th>扣费模拟</th><th>实盘关联</th></tr></thead>
            <tbody>${rows}</tbody>
          </table></div>`;
      } catch (e) {
        revBox.innerHTML = `<div class="muted">提醒复盘加载失败：${escHtml(e.message)}</div>`;
      }
    }
  }

  function init() {
    bindCalcDirtyGuard();
    const btnFill = $id("btnV1105FillPlan");
    if (btnFill) {
      btnFill.addEventListener("click", () => {
        const code = window.state && window.state.currentCode;
        v1105FillCalculator(code, { entry_source: "chart_button", force_fill: true });
      });
    }
    const btnRefreshHealth = $id("btnRefreshV1105Health");
    if (btnRefreshHealth) btnRefreshHealth.addEventListener("click", loadHealthDiagnosticsUI);
    loadMonitorTemplatesUI();
    loadAlertPolicyUI();
    loadPrepScheduleUI();
    loadHealthDiagnosticsUI();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
