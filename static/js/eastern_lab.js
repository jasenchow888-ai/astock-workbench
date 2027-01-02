/* v1.10.6.1 东方象数量化实验室 (Eastern Numerology Quant Lab) — Isolated Experimental UI
 * Upgraded for v1.10.6.1:
 * - Trained JSON bundle SHA-256 parity indicator (exact offline/online weight identity)
 * - Background auto-forecast & auto-verify scheduler control panel + 5 scope toggles
 * - Explicit separation of Full-Day Reference Curve vs Intraday 5/15/30/60m Rolling Forecasts
 * - 19-task full audit matrix (data_entry / freeze / verify / stats / mode)
 * - Multi-dimensional 7-model forward leaderboard (8 filters, paired events, day-block CI, HL time & target metrics)
 * - Dual-reference backtest table (vs E5 & vs E1 Holm-Bonferroni) + standalone index backtest + data integrity audit
 * - Isolated eastern_lab.db online hot backup button
 */
(function () {
  "use strict";

  const SUB_TABS = [
    { key: "comprehensive", label: "1. 智能综合预测" },
    { key: "index_sector",  label: "2. 大盘与板块" },
    { key: "stock",         label: "3. 个股预测" },
    { key: "intraday_hl",   label: "4. 全天走势与分钟滚动" },
    { key: "multi_day",     label: "5. 未来1~10日" },
    { key: "custom_target", label: "6. 自定义目标价" },
    { key: "meihua",        label: "7. 梅花易数详情" },
    { key: "bagua",         label: "8. 先天八卦特征" },
    { key: "qimen",         label: "9. 奇门遁甲排盘" },
    { key: "pool",          label: "10. 自动调度与观察池" },
    { key: "backtest",      label: "11. 同权重回测与指数实证" },
    { key: "forward",       label: "12. 多维前向排行榜" },
    { key: "competition",   label: "13. 7模型与19任务闭环" },
    { key: "settings",      label: "14. 隔离设置与库备份" },
  ];

  let _activeTab = "comprehensive";
  let _overview = null;
  let _lastPred = null;
  let _leaderboard = null;
  let _lastBackup = null;
  let _loading = false;
  let _lbFilters = {
    cohort: "forward_2027",
    task_key: "",
    horizon_label: "",
    session_group: "",
    price_tier: "",
    market_regime: "",
    ab_type: "",
    subject_code: "",
  };

  function _esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function _dirBadge(d) {
    if (d === "up") return '<span class="badge badge-red">偏多(涨)</span>';
    if (d === "down") return '<span class="badge badge-green">偏空(跌)</span>';
    if (d === "flat") return '<span class="badge badge-gray">震荡(平)</span>';
    return '<span class="badge badge-gray">不可用</span>';
  }

  async function _api(path, opts) {
    const r = await fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, opts || {}));
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || data.message || `HTTP ${r.status}`);
    return data;
  }

  async function open() {
    await refreshOverview();
    render();
  }

  async function refreshOverview() {
    try {
      _overview = await _api("/api/v1106/eastern/overview");
      if (!_leaderboard && _overview && _overview.forward_leaderboard) {
        _leaderboard = _overview.forward_leaderboard;
      }
    } catch (e) {
      _overview = { ok: false, error: e.message };
    }
  }

  async function queryLeaderboard() {
    const params = new URLSearchParams();
    Object.keys(_lbFilters).forEach(k => {
      if (_lbFilters[k]) params.set(k, _lbFilters[k]);
    });
    try {
      _leaderboard = await _api("/api/v1106/eastern/leaderboard?" + params.toString());
      render();
    } catch (e) {
      if (window.showToast) window.showToast("排行榜筛选失败：" + e.message, "error");
    }
  }

  function updateLbFilter(key, val) {
    _lbFilters[key] = val || "";
    queryLeaderboard();
  }

  async function runPredict(opts) {
    const o = opts || {};
    const qEl = document.getElementById("elabQueryInput");
    const hEl = document.getElementById("elabHorizonSel");
    const tpEl = document.getElementById("elabTargetPriceInput");
    const spEl = document.getElementById("elabStopPriceInput");
    const stepEl = document.getElementById("elabTimelineStepSel");
    const query = o.query != null ? o.query : (qEl ? qEl.value.trim() : "上证指数");
    const horizon_days = o.horizon_days != null ? o.horizon_days : Number((hEl && hEl.value) || 1);
    const target_price = o.target_price != null ? o.target_price : (tpEl && tpEl.value ? Number(tpEl.value) : null);
    const stop_price = o.stop_price != null ? o.stop_price : (spEl && spEl.value ? Number(spEl.value) : null);
    const timeline_step_min = o.timeline_step_min != null ? o.timeline_step_min : Number((stepEl && stepEl.value) || 15);
    const freeze = Boolean(o.freeze);

    _loading = true;
    render();
    try {
      _lastPred = await _api("/api/v1106/eastern/predict", {
        method: "POST",
        body: JSON.stringify({ query: query || "上证指数", horizon_days, target_price, stop_price, timeline_step_min, freeze }),
      });
      if (freeze) {
        await refreshOverview();
        await queryLeaderboard();
      }
      if (window.showToast) {
        const msg = freeze
          ? (_lastPred.frozen_count > 0 ? `已冻结 ${_lastPred.frozen_count} 条实验预测（服务器真实北京时间，不入正式交易）` : `未冻结：${_lastPred.freeze_skipped_reason || "数据质量或去重门禁"}`)
          : "东方象数实验排盘完成";
        window.showToast(msg, freeze && _lastPred.frozen_count === 0 ? "info" : "success");
      }
    } catch (e) {
      _lastPred = { ok: false, message: e.message };
      if (window.showToast) window.showToast("实验计算提示：" + e.message, "error");
    } finally {
      _loading = false;
      render();
    }
  }

  async function verifyNow() {
    try {
      const res = await _api("/api/v1106/eastern/verify", { method: "POST", body: "{}" });
      await refreshOverview();
      await queryLeaderboard();
      if (window.showToast) window.showToast(`到期核验完成：已核验 ${res.verified || 0} 条，待补采 ${res.missing_data_retry || 0} 条`, "success");
      render();
    } catch (e) {
      if (window.showToast) window.showToast("核验失败：" + e.message, "error");
    }
  }

  async function schedulerAction(action) {
    try {
      const res = await _api("/api/v1106/eastern/scheduler/" + encodeURIComponent(action), { method: "POST", body: "{}" });
      await refreshOverview();
      if (action === "run-tick") await queryLeaderboard();
      if (window.showToast) {
        const extra = action === "run-tick" ? `（本轮冻结 ${res.frozen || 0} / 核验 ${res.verified || 0} / 状态 ${res.status || "ok"}）` : "";
        window.showToast(`自动调度动作 [${action}] 已完成${extra}`, "success");
      }
      render();
    } catch (e) {
      if (window.showToast) window.showToast("调度操作失败：" + e.message, "error");
    }
  }

  async function backupLabDb() {
    try {
      _lastBackup = await _api("/api/v1106/eastern/backup", { method: "POST", body: "{}" });
      if (window.showToast) window.showToast(`实验室独立库备份成功（SHA-256: ${String(_lastBackup.sha256 || "").slice(0, 12)}…）`, "success");
      render();
    } catch (e) {
      if (window.showToast) window.showToast("备份失败：" + e.message, "error");
    }
  }

  async function saveSettings(patch) {
    try {
      const res = await _api("/api/v1106/eastern/settings", { method: "POST", body: JSON.stringify(patch) });
      await refreshOverview();
      if (window.showToast) window.showToast("实验室设置已保存（正式联动继续锁闭）", "success");
      render();
      return res;
    } catch (e) {
      if (window.showToast) window.showToast("保存失败：" + e.message, "error");
    }
  }

  async function addPool() {
    const inp = document.getElementById("elabPoolAddInput");
    const q = inp ? inp.value.trim() : "";
    if (!q) return;
    try {
      await _api("/api/v1106/eastern/pool", { method: "POST", body: JSON.stringify({ query: q }) });
      if (inp) inp.value = "";
      await refreshOverview();
      render();
      if (window.showToast) window.showToast(`已加入实验观察池：${q}`, "success");
    } catch (e) {
      if (window.showToast) window.showToast("添加失败：" + e.message, "error");
    }
  }

  async function removePool(code) {
    try {
      await _api("/api/v1106/eastern/pool/" + encodeURIComponent(code), { method: "DELETE" });
      await refreshOverview();
      render();
    } catch (e) {
      if (window.showToast) window.showToast("移除失败：" + e.message, "error");
    }
  }

  function copySummary() {
    const txt = (_lastPred && _lastPred.explanation && _lastPred.explanation.summary_text)
      || (_overview && _overview.backtest_summary && _overview.backtest_summary.headline_conclusion)
      || "暂无可复制的研究结果";
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(() => {
        if (window.showToast) window.showToast("已复制研究摘要到剪贴板", "success");
      }).catch(() => {});
    }
  }

  function exportJson() {
    const blob = new Blob([JSON.stringify({ overview: _overview, leaderboard: _leaderboard, last_prediction: _lastPred }, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "eastern_quant_lab_v11061_export.json";
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }

  function setTab(k) {
    _activeTab = k;
    if (k === "forward" && !_leaderboard) {
      queryLeaderboard();
      return;
    }
    render();
  }

  function _renderSvgTimeline(tl) {
    if (!tl || !tl.ok || !tl.nodes || !tl.nodes.length) {
      return '<div class="muted">缺少可观测历史行情，未生成全天价格参考曲线（绝不凭空编造价格）。</div>';
    }
    const nodes = tl.nodes;
    const W = 760, H = 220, padL = 48, padR = 16, padT = 16, padB = 28;
    const vals = [];
    nodes.forEach(n => {
      vals.push(n.band_low, n.band_high, n.pred_price);
      if (n.actual_price != null) vals.push(n.actual_price);
    });
    const vmin = Math.min(...vals), vmax = Math.max(...vals);
    const span = Math.max(vmax - vmin, 0.02);
    const xOf = (i) => padL + (i / Math.max(1, nodes.length - 1)) * (W - padL - padR);
    const yOf = (v) => padT + (1 - (v - vmin) / span) * (H - padT - padB);
    const predPts = nodes.map((n, i) => `${xOf(i).toFixed(1)},${yOf(n.pred_price).toFixed(1)}`).join(" ");
    const bandTop = nodes.map((n, i) => `${xOf(i).toFixed(1)},${yOf(n.band_high).toFixed(1)}`);
    const bandBot = nodes.map((n, i) => `${xOf(i).toFixed(1)},${yOf(n.band_low).toFixed(1)}`).reverse();
    const actPts = nodes.map((n, i) => n.actual_price != null ? `${xOf(i).toFixed(1)},${yOf(n.actual_price).toFixed(1)}` : null).filter(Boolean).join(" ");
    return `
      <svg viewBox="0 0 ${W} ${H}" style="width:100%;max-width:780px;height:220px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px">
        <polygon points="${bandTop.concat(bandBot).join(" ")}" fill="rgba(59,130,246,0.14)" />
        <polyline points="${predPts}" fill="none" stroke="#2563eb" stroke-width="2" />
        ${actPts ? `<polyline points="${actPts}" fill="none" stroke="#dc2626" stroke-width="2" />` : ""}
        <text x="6" y="${padT + 10}" font-size="11" fill="#475569">${vmax.toFixed(2)}</text>
        <text x="6" y="${H - padB}" font-size="11" fill="#475569">${vmin.toFixed(2)}</text>
        <text x="${padL}" y="${H - 8}" font-size="11" fill="#64748b">${nodes[0].time}</text>
        <text x="${W / 2 - 16}" y="${H - 8}" font-size="11" fill="#64748b">${nodes[Math.floor(nodes.length / 2)].time}</text>
        <text x="${W - 44}" y="${H - 8}" font-size="11" fill="#64748b">${nodes[nodes.length - 1].time}</text>
      </svg>
      <div class="muted" style="font-size:12px;margin-top:4px">蓝线：<b>盘前全天参考曲线（非盘中滚动预测）</b>｜浅蓝带：未校准波动参考带｜红线：实际分钟行情叠加。${_esc(tl.band_note || "")}</div>`;
  }

  function _renderMinuteRollingBlock(mr) {
    if (!mr) return '<div class="muted">尚未执行盘中分钟滚动预测。</div>';
    if (!mr.ok) {
      return `<div style="padding:10px;border-radius:8px;background:#f8fafc;border:1px solid #e2e8f0;font-size:12px">
        <b>盘中 5/15/30/60 分钟真实滚动预测</b>：<span class="badge badge-gray">${_esc(mr.status || "insufficient_minute_bars")}</span>
        <div class="muted" style="margin-top:4px">${_esc(mr.reason || "当前缺少足够已完成的真实1分钟K线（至少需要10根截点前已完成分钟线），绝不伪造分钟预测。")}</div>
      </div>`;
    }
    const items = mr.forecasts || mr.horizons || [];
    return `
      <div style="margin-top:12px">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:6px">
          <b>盘中 5/15/30/60 分钟真实滚动预测（严格使用截点前已完成 1m K线，独立于全天参考曲线）</b>
          <span class="badge badge-gray">锚定时间: ${_esc(mr.anchor_minute || mr.cutoff_time || "")} · 有效分钟: ${mr.completed_bar_count || mr.completed_m1_count || 0}根</span>
        </div>
        <div style="overflow-x:auto">
          <table class="table">
            <thead><tr><th>周期</th><th>目标时刻</th><th>锚定价</th><th>参考预测价</th><th>相对涨跌%</th><th>方向</th><th>参考带</th><th>状态</th></tr></thead>
            <tbody>
              ${items.map(it => `<tr>
                <td><b>${_esc(it.horizon_label || (it.horizon_min + "m"))}</b></td>
                <td>${_esc(it.target_time || "-")}</td>
                <td>${it.ref_price != null ? it.ref_price : "-"}</td>
                <td><b>${it.pred_price != null ? it.pred_price : "-"}</b></td>
                <td>${it.pred_pct != null ? (it.pred_pct >= 0 ? "+" : "") + it.pred_pct + "%" : "-"}</td>
                <td>${_dirBadge(it.direction)}</td>
                <td>${it.pred_low != null ? `${it.pred_low} ~ ${it.pred_high}` : "-"}</td>
                <td><span class="badge badge-gray">${_esc(it.calibration_status || "experimental")}</span></td>
              </tr>`).join("")}
            </tbody>
          </table>
        </div>
      </div>`;
  }

  function _renderQimenGrid(qm) {
    if (!qm || !qm.palaces) return '<div class="muted">请先运行一次智能预测以生成奇门九宫排盘。</div>';
    const order = [4, 9, 2, 3, 5, 7, 8, 1, 6];
    return `
      <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;max-width:760px">
        ${order.map(p => {
          const cell = qm.palaces[p] || qm.palaces[String(p)] || {};
          const tags = [cell.is_void ? "空亡" : "", cell.is_yima ? "马星" : "", p === qm.day_palace ? "日干" : "", p === qm.hour_palace ? "时干" : ""].filter(Boolean).join("·");
          return `<div style="border:1px solid #cbd5e1;border-radius:8px;padding:8px;background:${p === 5 ? "#f8fafc" : "#ffffff"}">
            <div style="display:flex;justify-content:space-between;font-weight:600;font-size:12px">
              <span>${_esc(cell.name || p)} (${_esc(cell.element || "")})</span>
              <span style="color:#d97706">${_esc(tags)}</span>
            </div>
            <div style="font-size:12px;margin-top:4px">八神：<b>${_esc(cell.deity)}</b>｜九星：<b>${_esc(cell.star)}</b></div>
            <div style="font-size:12px">八门：<b>${_esc(cell.door)}</b>｜天盘：<b>${_esc(cell.heaven_gan)}</b> / 地盘：${_esc(cell.earth_gan)}</div>
          </div>`;
        }).join("")}
      </div>`;
  }

  function _renderBacktestTab(bt) {
    if (!bt) return '<div class="card">尚未生成 2021–2026 历史回测报告。</div>';
    const t1 = (bt.horizons && bt.horizons["T+1"] && bt.horizons["T+1"].models) || {};
    const dia = bt.data_integrity_audit || {};
    const ds = bt.dataset || {};
    const sp = bt.split_protocol || {};
    const rows = Object.keys(t1).map(mid => {
      const m = t1[mid];
      const sk5 = m.skill_vs_e5_financial || {};
      const sk1 = m.skill_vs_e1_calendar || {};
      return `<tr>
        <td><b>${_esc(mid)}</b></td>
        <td>${m.mae_yuan != null ? m.mae_yuan.toFixed(4) : "-"}</td>
        <td>${m.rel_mae_pct != null ? m.rel_mae_pct.toFixed(3) + "%" : "-"}</td>
        <td>${m.hit_005_pct != null ? m.hit_005_pct.toFixed(1) + "%" : "-"} / ${m.hit_010_pct != null ? m.hit_010_pct.toFixed(1) + "%" : "-"}</td>
        <td>${m.direction_acc_pct != null ? m.direction_acc_pct.toFixed(2) + "%" : "-"}</td>
        <td>${m.balanced_acc_pct != null ? m.balanced_acc_pct.toFixed(2) + "%" : "-"}</td>
        <td>${m.interval80_coverage_pct != null ? m.interval80_coverage_pct.toFixed(1) + "% (" + m.interval80_mean_width_pct + "%)" : "-"}</td>
        <td>${sk5.skill_pct != null ? (sk5.skill_pct >= 0 ? "+" : "") + sk5.skill_pct.toFixed(3) + "%" : "-"} (p=${sk5.holm_bonferroni_p != null ? sk5.holm_bonferroni_p : "-"})</td>
        <td>${sk1.skill_pct != null ? (sk1.skill_pct >= 0 ? "+" : "") + sk1.skill_pct.toFixed(3) + "%" : "-"} (p=${sk1.holm_bonferroni_p != null ? sk1.holm_bonferroni_p : "-"})</td>
        <td>${(sk5.significant_beat_e5 || sk1.significant_beat_e1) ? '<span class="badge badge-red">是</span>' : '<span class="badge badge-gray">否</span>'}</td>
      </tr>`;
    }).join("");

    // Standalone index direction backtest table (sh000001 & sz399001)
    const idxBt = bt.index_direction_backtest || {};
    const sh1 = (idxBt.sh000001 && idxBt.sh000001.horizons && idxBt.sh000001.horizons["T+1"]) || {};
    const sz1 = (idxBt.sz399001 && idxBt.sz399001.horizons && idxBt.sz399001.horizons["T+1"]) || {};
    const idxKeys = Object.keys(sh1);
    const idxHtml = idxKeys.length ? `
      <div class="card" style="margin-top:12px">
        <h4>独立大盘指数日线方向回测（2025–2026 留出集 · T+1 · 独立数据绝不互相替代）</h4>
        <div style="overflow-x:auto">
          <table class="table">
            <thead><tr><th>模型</th><th>上证方向准%(均衡%)</th><th>上证MAE(点)</th><th>上证 vs E5 Skill</th><th>深成指方向准%(均衡%)</th><th>深成指MAE(点)</th><th>深成指 vs E5 Skill</th></tr></thead>
            <tbody>
              ${idxKeys.map(mid => {
                const a = sh1[mid] || {};
                const b = sz1[mid] || {};
                return `<tr>
                  <td><b>${_esc(mid)}</b></td>
                  <td>${a.direction_acc_pct != null ? a.direction_acc_pct + "% (" + a.balanced_acc_pct + "%)" : "-"}</td>
                  <td>${a.mae_points != null ? a.mae_points : "-"}</td>
                  <td>${a.skill_vs_e5 ? (a.skill_vs_e5.skill_pct >= 0 ? "+" : "") + a.skill_vs_e5.skill_pct + "%" : "-"}</td>
                  <td>${b.direction_acc_pct != null ? b.direction_acc_pct + "% (" + b.balanced_acc_pct + "%)" : "-"}</td>
                  <td>${b.mae_points != null ? b.mae_points : "-"}</td>
                  <td>${b.skill_vs_e5 ? (b.skill_vs_e5.skill_pct >= 0 ? "+" : "") + b.skill_vs_e5.skill_pct + "%" : "-"}</td>
                </tr>`;
              }).join("")}
            </tbody>
          </table>
        </div>
      </div>` : "";

    return `
      <div class="card">
        <h3>2021–2026 离线/在线同权重实证与双重多重检验（如实展示负面结果，原始 v1.10.6 报告已永久保留）</h3>
        <div style="padding:10px;border-radius:8px;background:#fff7ed;border:1px solid #fed7aa;margin-bottom:10px;font-size:13px">
          <b>实证结论：</b>${_esc(bt.headline_conclusion)}
        </div>
        <div class="muted" style="font-size:12px;margin-bottom:8px">
          权重包：<code>${_esc(bt.bundle_version || "legacy")}</code>（SHA-256: <code>${_esc(String(bt.bundle_sha256 || "").slice(0, 16))}…</code>）｜
          样本：${dia.stock_count || ds.stock_count || "-"} 只主板股 · ${dia.usable_panel_rows || ds.total_panel_rows || "-"} 条真实日线｜
          切分：${_esc(sp.holdout || sp.holdout_label || "")}｜Purge=${sp.purge_days || 10}日，Embargo=${sp.embargo_days || 5}日。<br/>
          数据完整性审计：缺口槽位 ${dia.missing_stock_day_slots != null ? dia.missing_stock_day_slots : "-"} · 零成交量 ${dia.zero_volume_rows != null ? dia.zero_volume_rows : "-"} · 疑似除权/极端跳变(>±22%) ${dia.extreme_jump_over_22pct_rows != null ? dia.extreme_jump_over_22pct_rows : "-"} · ${_esc(dia.minute_history_note || ds.minute_history_note || "")}
        </div>
        <div style="overflow-x:auto">
          <table class="table">
            <thead><tr><th>模型</th><th>MAE(元)</th><th>相对MAE</th><th>5分/1毛命中</th><th>方向总准</th><th>均衡准</th><th>80%覆盖(宽)</th><th>相对E5 Skill (Holm p)</th><th>相对E1日历 Skill (Holm p)</th><th>显著胜出</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>${idxHtml}`;
  }

  function _renderBody() {
    const ov = _overview || {};
    const cfg = ov.settings || {};
    const sched = ov.scheduler || {};
    const p = _lastPred;

    if (_activeTab === "backtest") return _renderBacktestTab(ov.backtest_summary);

    if (_activeTab === "forward") {
      const fw = _leaderboard || ov.forward_leaderboard || { models: [] };
      const tasks = ov.tasks_19 || [];
      return `
        <div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
            <h3>2027 真实前向多维排行榜（协议：${_esc(fw.protocol_id || "eastern-forward-protocol-v1")}）</h3>
            <button class="btn btn-sm" onclick="easternLab.verifyNow()">立即核验到期预测</button>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;margin:8px 0;font-size:12px">
            <select id="elabLbTask" class="input" style="width:170px" onchange="easternLab.updateLbFilter('task_key', this.value)">
              <option value="">全部研究任务(19项)</option>
              ${tasks.map(t => `<option value="${_esc(t.key)}" ${_lbFilters.task_key === t.key ? "selected" : ""}>${_esc(t.name)}</option>`).join("")}
            </select>
            <select id="elabLbHorizon" class="input" style="width:110px" onchange="easternLab.updateLbFilter('horizon_label', this.value)">
              <option value="">全部周期</option>
              ${["T+1","T+2","T+3","T+5","T+10","5m","15m","30m","60m"].map(h => `<option value="${h}" ${_lbFilters.horizon_label === h ? "selected" : ""}>${h}</option>`).join("")}
            </select>
            <select id="elabLbSession" class="input" style="width:120px" onchange="easternLab.updateLbFilter('session_group', this.value)">
              <option value="">全部时段</option>
              <option value="pre_market" ${_lbFilters.session_group === "pre_market" ? "selected" : ""}>盘前</option>
              <option value="intraday_morning" ${_lbFilters.session_group === "intraday_morning" ? "selected" : ""}>早盘</option>
              <option value="lunch" ${_lbFilters.session_group === "lunch" ? "selected" : ""}>午间</option>
              <option value="intraday_afternoon" ${_lbFilters.session_group === "intraday_afternoon" ? "selected" : ""}>尾盘</option>
              <option value="post_close" ${_lbFilters.session_group === "post_close" ? "selected" : ""}>收盘后</option>
            </select>
            <select id="elabLbPriceTier" class="input" style="width:110px" onchange="easternLab.updateLbFilter('price_tier', this.value)">
              <option value="">全部价位</option>
              ${["<5","5-10","10-15","15-20","20-30","30-45",">=45","index"].map(pt => `<option value="${pt}" ${_lbFilters.price_tier === pt ? "selected" : ""}>${pt}</option>`).join("")}
            </select>
            <select id="elabLbRegime" class="input" style="width:110px" onchange="easternLab.updateLbFilter('market_regime', this.value)">
              <option value="">全部大盘灯</option>
              <option value="green" ${_lbFilters.market_regime === "green" ? "selected" : ""}>绿灯</option>
              <option value="yellow" ${_lbFilters.market_regime === "yellow" ? "selected" : ""}>黄灯</option>
              <option value="red" ${_lbFilters.market_regime === "red" ? "selected" : ""}>红灯</option>
            </select>
            <select id="elabLbAb" class="input" style="width:120px" onchange="easternLab.updateLbFilter('ab_type', this.value)">
              <option value="">全部A/B型</option>
              <option value="type_a_uptrend_pullback" ${_lbFilters.ab_type === "type_a_uptrend_pullback" ? "selected" : ""}>A型上涨回踩</option>
              <option value="type_b_recovery_repair" ${_lbFilters.ab_type === "type_b_recovery_repair" ? "selected" : ""}>B型修复企稳</option>
              <option value="unclassified" ${_lbFilters.ab_type === "unclassified" ? "selected" : ""}>未分类</option>
            </select>
            <input id="elabLbCode" class="input" style="width:110px" placeholder="代码过滤" value="${_esc(_lbFilters.subject_code)}" onchange="easternLab.updateLbFilter('subject_code', this.value.trim())" />
          </div>
          <div class="muted" style="font-size:12px;margin-bottom:8px">
            晋级门槛：至少 <b>${fw.promotion_min_trading_days || 100}</b> 个独立真实预测交易日（同日多周期不重复计天）+ 7模型配对显著优于 E0/E1/E5 + 人工批准。
            当前切片冻结 <b>${fw.total_frozen || 0}</b> 条 · 七模型同事件配对 <b>${fw.paired_7model_events || 0}</b> 组。
          </div>
          <div style="overflow-x:auto">
            <table class="table">
              <thead><tr><th>模型</th><th>冻结/待/已核</th><th>独立交易日</th><th>MAE(元) [95%CI]</th><th>方向准(均衡%)</th><th>80%覆盖(宽)</th><th>高低时间误差(分)</th><th>目标命中%</th><th>证据状态</th></tr></thead>
              <tbody>
                ${(fw.models || []).map(m => {
                  const ci = m.mae_day_block_ci95 ? `[${m.mae_day_block_ci95[0]}, ${m.mae_day_block_ci95[1]}]` : "";
                  const hlT = (m.hl_high_time_mae_min != null || m.hl_low_time_mae_min != null) ? `高${m.hl_high_time_mae_min ?? "-"} / 低${m.hl_low_time_mae_min ?? "-"}` : "-";
                  return `<tr>
                    <td><b>${_esc(m.name)}</b></td>
                    <td>${m.total_frozen} / ${m.pending_count} / ${m.verified_count}</td>
                    <td>${m.independent_prediction_days ?? m.independent_trading_days} / ${m.promotion_gate_days}</td>
                    <td>${m.mae_yuan != null ? m.mae_yuan + " " + ci : "-"}</td>
                    <td>${m.direction_acc_pct != null ? m.direction_acc_pct + "% (" + (m.balanced_acc_pct ?? "-") + "%)" : "-"}</td>
                    <td>${m.band_coverage_pct != null ? m.band_coverage_pct + "% (" + (m.band_mean_width_pct ?? "-") + "%)" : "-"}</td>
                    <td>${hlT}</td>
                    <td>${m.target_hit_rate_pct != null ? m.target_hit_rate_pct + "%" : "-"}</td>
                    <td><span class="badge badge-gray">${_esc(m.evidence_status)}</span></td>
                  </tr>`;
                }).join("")}
              </tbody>
            </table>
          </div>
        </div>`;
    }

    if (_activeTab === "pool") {
      const pool = ov.watch_pool || [];
      const scopes = cfg.auto_scope || {};
      const runs = sched.recent_runs || [];
      return `
        <div class="card" style="margin-bottom:12px">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">
            <h3>后台全自动预测与到期核验调度器（避让正式持仓巡检 · 重启自动恢复去重）</h3>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              <button id="btnElabSchedStart" class="btn btn-primary btn-sm" onclick="easternLab.schedulerAction('start')">启动调度</button>
              <button id="btnElabSchedPause" class="btn btn-sm" onclick="easternLab.schedulerAction('pause')">暂停</button>
              <button id="btnElabSchedResume" class="btn btn-sm" onclick="easternLab.schedulerAction('resume')">恢复</button>
              <button id="btnElabSchedStop" class="btn btn-sm" onclick="easternLab.schedulerAction('stop')">停止</button>
              <button id="btnElabSchedTick" class="btn btn-sm" onclick="easternLab.schedulerAction('run-tick')">立即执行一轮</button>
            </div>
          </div>
          <div style="font-size:12px;margin:8px 0;padding:8px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:6px">
            运行状态：<b>${sched.running ? (sched.paused ? "已暂停" : "运行中") : "已停止"}</b>｜
            累计巡检：<b>${sched.total_ticks || 0}</b> 次｜累计冻结：<b>${sched.total_frozen || 0}</b> 条｜
            累计核验：<b>${sched.total_verified || 0}</b> 条｜错过窗口记录：<b>${sched.missed_windows || 0}</b> 次（绝不事后补造）｜
            最近巡检：${_esc(sched.last_tick_at || "尚未运行")} (${_esc(sched.last_slot || "-")})
          </div>
          <div style="display:flex;gap:12px;flex-wrap:wrap;font-size:12px;margin-bottom:8px">
            <b>自动预测池范围：</b>
            <label><input type="checkbox" ${scopes.indices !== false ? "checked" : ""} onchange="easternLab.saveSettings({auto_scope:{indices:this.checked}})" /> 大盘指数</label>
            <label><input type="checkbox" ${scopes.holdings !== false ? "checked" : ""} onchange="easternLab.saveSettings({auto_scope:{holdings:this.checked}})" /> 当前持仓</label>
            <label><input type="checkbox" ${scopes.focus_stars !== false ? "checked" : ""} onchange="easternLab.saveSettings({auto_scope:{focus_stars:this.checked}})" /> 重点星标</label>
            <label><input type="checkbox" ${scopes.formal_candidates !== false ? "checked" : ""} onchange="easternLab.saveSettings({auto_scope:{formal_candidates:this.checked}})" /> 正式筛选候选</label>
            <label><input type="checkbox" ${scopes.lab_pool !== false ? "checked" : ""} onchange="easternLab.saveSettings({auto_scope:{lab_pool:this.checked}})" /> 自定义观察池</label>
          </div>
          ${runs.length ? `<details><summary style="cursor:pointer;font-size:12px;font-weight:600">最近调度运行与错过窗口审计记录（${runs.length}条）</summary>
            <table class="table" style="margin-top:6px;font-size:12px">
              <thead><tr><th>时间</th><th>窗口槽</th><th>状态</th><th>标的数量</th><th>冻结</th><th>核验</th><th>说明</th></tr></thead>
              <tbody>${runs.slice(0, 10).map(r => `<tr><td>${_esc(r.started_at)}</td><td>${_esc(r.slot_name || r.slot_key || "")}</td><td>${_esc(r.status)}</td><td>${r.subjects_count}</td><td>${r.frozen_count}</td><td>${r.verified_count}</td><td>${_esc(r.missed_reason || r.error_msg || "")}</td></tr>`).join("")}</tbody>
            </table></details>` : ""}
        </div>
        <div class="card">
          <h3>自定义实验观察池（与正式星标/持仓完全解耦）</h3>
          <div style="display:flex;gap:8px;margin-bottom:10px;flex-wrap:wrap">
            <input id="elabPoolAddInput" class="input" placeholder="输入股票代码/简称或指数（如 600519 / 沪深300）" style="max-width:300px" />
            <button class="btn btn-primary btn-sm" onclick="easternLab.addPool()">加入实验池</button>
          </div>
          <table class="table">
            <thead><tr><th>代码</th><th>名称</th><th>类型</th><th>加入时间</th><th>操作</th></tr></thead>
            <tbody>
              ${pool.length ? pool.map(it => `<tr>
                <td>${_esc(it.code)}</td><td>${_esc(it.name)}</td><td>${_esc(it.subject_type)}</td><td>${_esc(it.added_at)}</td>
                <td>
                  <button class="btn btn-sm" onclick="easternLab.runPredict({query:'${_esc(it.code)}'})">预测</button>
                  <button class="btn btn-sm" onclick="easternLab.removePool('${_esc(it.code)}')">移除</button>
                </td>
              </tr>`).join("") : '<tr><td colspan="5" class="muted">暂无自定义观察池标的，可点击上方输入框添加。</td></tr>'}
            </tbody>
          </table>
        </div>`;
    }

    if (_activeTab === "settings") {
      const em = cfg.enabled_models || {};
      const tb = ov.trained_bundle || {};
      return `
        <div class="card">
          <h3>东方象数量化实验室 · 隔离设置、独立数据库备份与晋级门槛</h3>
          <div style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:12px">
            <label><input type="checkbox" ${cfg.enabled ? "checked" : ""} onchange="easternLab.saveSettings({enabled:this.checked})" /> 启用实验室总开关（关闭后自动停止后台任务，零占用）</label>
            <label><input type="checkbox" ${cfg.paused ? "checked" : ""} onchange="easternLab.saveSettings({paused:this.checked})" /> 暂停后台实验任务</label>
            <label><input type="checkbox" ${cfg.ai_explain_enabled ? "checked" : ""} onchange="easternLab.saveSettings({ai_explain_enabled:this.checked})" /> 允许现有 AI 接口辅助白话解释（严禁 AI 编造股价/概率）</label>
          </div>
          <div style="padding:10px;border-radius:8px;background:#fef2f2;border:1px solid #fecaca;margin-bottom:12px;font-size:12px">
            <b>正式交易联动状态：已硬锁定关闭（formal_linkage_enabled = false）</b><br/>
            ${_esc(cfg.formal_linkage_locked_reason || "")}
          </div>
          <div style="padding:10px;border-radius:8px;background:#f8fafc;border:1px solid #cbd5e1;margin-bottom:12px;font-size:12px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">
            <div>
              <b>在线/离线同权重包状态：</b>${tb.loaded ? `<span class="badge badge-red">已加载验签</span> <code>${_esc(tb.bundle_version)}</code> (SHA-256: <code>${_esc(String(tb.bundle_sha256 || "").slice(0, 16))}…</code>)` : '<span class="badge badge-gray">未加载</span>'}
              ${_lastBackup ? `<div style="margin-top:4px">最近热备份：<code>${_esc(_lastBackup.backup_path)}</code> (SHA-256: <code>${_esc(String(_lastBackup.sha256 || "").slice(0, 16))}…</code>)</div>` : ""}
            </div>
            <button id="btnElabBackup" class="btn btn-sm" onclick="easternLab.backupLabDb()">在线热备份 eastern_lab.db</button>
          </div>
          <h4>7 组竞争模型独立开关</h4>
          <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:8px;margin-bottom:12px">
            ${(ov.models || []).map(m => `<label style="border:1px solid #e2e8f0;padding:8px;border-radius:6px;font-size:12px">
              <input type="checkbox" ${em[m.id] !== false ? "checked" : ""} onchange="easternLab.saveSettings({enabled_models:{'${_esc(m.id)}':this.checked}})" />
              <b>${_esc(m.name)}</b><div class="muted">${_esc(m.version)}</div>
            </label>`).join("")}
          </div>
          <h4>四阶段晋级审查路径</h4>
          <ol style="font-size:13px">
            ${(ov.promotion_stages || []).map(s => `<li><b>${_esc(s.title)}</b> — <span class="badge badge-gray">${_esc(s.status)}</span></li>`).join("")}
          </ol>
        </div>`;
    }

    if (_activeTab === "competition") {
      return `
        <div class="card">
          <h3>7 组模型竞争架构与 19 项研究任务完整闭环核验矩阵</h3>
          <table class="table" style="margin-bottom:14px">
            <thead><tr><th>模型</th><th>类别</th><th>版本</th><th>输入说明与纪律</th></tr></thead>
            <tbody>
              ${(ov.models || []).map(m => `<tr><td><b>${_esc(m.name)}</b></td><td>${_esc(m.category)}</td><td><code>${_esc(m.version)}</code></td><td style="font-size:12px">${_esc(m.formula_desc)}</td></tr>`).join("")}
            </tbody>
          </table>
          <h4>19 项细化预测研究任务闭环核验（数据入口 / 生成 / 冻结 / 核验 / 统计 / 展示）</h4>
          <div style="overflow-x:auto">
            <table class="table" style="font-size:12px">
              <thead><tr><th>任务键</th><th>名称</th><th>范围</th><th>实现定性</th><th>数据入口</th><th>冻结</th><th>核验</th><th>独立统计</th></tr></thead>
              <tbody>
                ${(ov.tasks_19 || []).map(t => `<tr>
                  <td><code>${_esc(t.key)}</code></td>
                  <td><b>${_esc(t.name)}</b></td>
                  <td>${_esc(t.scope)}</td>
                  <td><span class="badge badge-gray">${_esc(t.mode || "experimental")}</span></td>
                  <td>${_esc(t.data_entry || "-")}</td>
                  <td>${t.freeze ? "已接入" : "只读"}</td>
                  <td>${t.verify ? "已接入" : "无"}</td>
                  <td>${t.stats ? "已接入" : "无"}</td>
                </tr>`).join("")}
              </tbody>
            </table>
          </div>
        </div>`;
    }

    if (_activeTab === "index_sector") {
      return `
        <div class="card">
          <h3>大盘指数与板块快速实验预测（各指数独立加载行情，绝不用上证指数代替其他指数）</h3>
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">
            ${(ov.indices || []).map(ix => `<button class="btn btn-sm" onclick="easternLab.runPredict({query:'${_esc(ix.code)}'})">${_esc(ix.name)} (${_esc(ix.code)})</button>`).join("")}
          </div>
          ${p && p.ok ? _renderComprehensiveBlocks(p) : '<div class="muted">点击上方任意代表性指数按钮，独立取数并执行 E0–E6 对照实验；缺失行情时如实标注不可用。</div>'}
        </div>`;
    }

    if (!p || !p.ok) {
      return `<div class="card"><div class="muted">${p && p.message ? _esc(p.message) : "在上方输入任意股票代码/简称或指数名称，点击「一键智能排盘与7模型对照」即可开始（用户无需懂传统术数）。"}</div></div>`;
    }

    if (_activeTab === "meihua") {
      const mh = p.meihua || {};
      return `
        <div class="card">
          <h3>梅花易数排盘详情（流派：${_esc(mh.school)} · <code>${_esc(mh.rule_version)}</code>）</h3>
          <p>${_esc(mh.plain_summary)}</p>
          <details open><summary style="cursor:pointer;font-weight:600">展开专业卦象与数值特征</summary>
            <pre style="background:#f8fafc;padding:10px;border-radius:8px;overflow:auto;font-size:12px">${_esc(JSON.stringify(mh, null, 2))}</pre>
          </details>
        </div>`;
    }

    if (_activeTab === "bagua") {
      const bg = p.bagua || {};
      return `
        <div class="card">
          <h3>先天八卦象数特征详情（<code>${_esc(bg.rule_version)}</code>）</h3>
          <div style="padding:8px;background:#eff6ff;border:1px solid #bfdbfe;border-radius:6px;font-size:12px;margin-bottom:8px">${_esc(bg.dedup_warning)}</div>
          <p>本卦：<b>${_esc(bg.ben_gua && bg.ben_gua.name)}</b>｜错卦：<b>${_esc(bg.cuo_gua && bg.cuo_gua.name)}</b>｜综卦：<b>${_esc(bg.zong_gua && bg.zong_gua.name)}</b>｜周期：${_esc(bg.yang_cycle_half)}</p>
          <details><summary style="cursor:pointer;font-weight:600">展开共享特征 vs 去重正交特征明细</summary>
            <pre style="background:#f8fafc;padding:10px;border-radius:8px;overflow:auto;font-size:12px">${_esc(JSON.stringify({ shared_features: bg.shared_features, orthogonal_features: bg.orthogonal_features }, null, 2))}</pre>
          </details>
        </div>`;
    }

    if (_activeTab === "qimen") {
      const qm = p.qimen || {};
      return `
        <div class="card">
          <h3>奇门遁甲排盘详情（${_esc(qm.school)} · <code>${_esc(qm.rule_version)}</code>）</h3>
          <p>${_esc(qm.plain_summary)}</p>
          <div class="muted" style="font-size:12px;margin-bottom:8px">${_esc(qm.school_notes)}</div>
          ${_renderQimenGrid(qm)}
        </div>`;
    }

    if (_activeTab === "intraday_hl") {
      const tl = p.intraday_timeline_and_hl || {};
      const mr = p.intraday_minute_rolling || null;
      return `
        <div class="card" style="margin-bottom:12px">
          <h3>① 盘前全天走势参考曲线（每${tl.step_min || 15}分钟）与高低点时间窗口</h3>
          ${tl.ok ? `<div style="display:flex;gap:16px;flex-wrap:wrap;margin-bottom:10px;font-size:13px">
            <span>参考开盘：<b>${tl.pred_open}</b></span>
            <span>参考收盘：<b>${tl.pred_close}</b></span>
            <span>参考高点：<b>${tl.pred_high}</b>（${_esc(tl.pred_high_window)}）</span>
            <span>参考低点：<b>${tl.pred_low}</b>（${_esc(tl.pred_low_window)}）</span>
            <span>参考振幅：<b>${tl.pred_amplitude_pct}%</b></span>
            <span>高低先后：<b>${tl.high_before_low ? "先高后低" : "先低后高"}</b></span>
          </div>` : ""}
          ${_renderSvgTimeline(tl)}
        </div>
        <div class="card">
          <h3>② 盘中未来 5 / 15 / 30 / 60 分钟真实滚动预测（与全天曲线严格分离）</h3>
          ${_renderMinuteRollingBlock(mr)}
        </div>`;
    }

    if (_activeTab === "multi_day") {
      const md10 = p.multi_day_1_10d || { rows: [] };
      return `
        <div class="card">
          <h3>未来 1～10 个交易日逐日预测表（严格按交易所交易日历）</h3>
          ${md10.ok ? `<div class="muted" style="font-size:12px;margin-bottom:8px">
            参考基准价：${md10.ref_price}（${_esc(md10.price_basis_ref)}）｜阶段高点参考：<b>${md10.stage_high_price}</b>（预计交易日 ${md10.stage_high_likely_date}）｜阶段低点参考：<b>${md10.stage_low_price}</b>（预计交易日 ${md10.stage_low_likely_date}）
          </div>
          <table class="table">
            <thead><tr><th>周期</th><th>目标交易日</th><th>方向</th><th>参考收盘</th><th>参考涨跌%</th><th>参考区间</th><th>粒度说明</th></tr></thead>
            <tbody>
              ${md10.rows.map(r => `<tr>
                <td>T+${r.horizon_day}</td><td>${_esc(r.target_date)}</td><td>${_dirBadge(r.pred_direction)}</td>
                <td><b>${r.pred_close}</b></td><td>${r.pred_pct_vs_ref >= 0 ? "+" : ""}${r.pred_pct_vs_ref}%</td>
                <td>${r.pred_low} ~ ${r.pred_high}</td><td style="font-size:12px">${_esc(r.time_granularity_note)}</td>
              </tr>`).join("")}
            </tbody>
          </table>` : '<div class="muted">数据不足，暂无法生成未来 1~10 日逐日表。</div>'}
        </div>`;
    }

    if (_activeTab === "custom_target") {
      const ct = p.custom_target;
      return `
        <div class="card">
          <h3>自定义目标价触及与双障碍（止盈/止损先后）多日全窗口研究</h3>
          ${ct && ct.ok ? `
            <div style="font-size:13px;line-height:1.8">
              <div>标的：<b>${_esc(p.subject.name)} (${_esc(p.subject.code)})</b>｜基准价：${ct.ref_price}｜目标价：<b>${ct.target_price}</b>（${ct.distance_pct >= 0 ? "+" : ""}${ct.distance_pct}%）｜期限：${ct.horizon_days} 个交易日（核验窗口：${_esc((ct.target_dates || []).join(", "))}）</div>
              <div>理论波动触及参考：<b>${(ct.theoretical_touch_ref * 100).toFixed(1)}%</b> ｜ 实证校准概率：<span class="badge badge-gray">样本不足·未校准</span> ｜ 预计首次触及时段：<b>${_esc(ct.expected_first_touch_window)}</b></div>
              ${ct.dual_barrier ? `<div>止盈(${ct.dual_barrier.take_profit_price}) vs 止损(${ct.dual_barrier.stop_loss_price}) 理论先触参考：先触止盈 ${(ct.dual_barrier.tp_first_theoretical_ref * 100).toFixed(1)}% / 先触止损 ${(ct.dual_barrier.sl_first_theoretical_ref * 100).toFixed(1)}%（${_esc(ct.dual_barrier.note)}）</div>` : ""}
              <ul style="font-size:12px;color:#b45309;margin-top:6px">${(ct.warnings || []).map(w => `<li>${_esc(w)}</li>`).join("")}</ul>
            </div>` : '<div class="muted">请在顶部工具栏填入「目标价」（及可选止损价）后点击运行。</div>'}
        </div>`;
    }

    return _renderComprehensiveBlocks(p);
  }

  function _renderComprehensiveBlocks(p) {
    return `
      <div class="card" style="margin-bottom:12px">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">
          <h3 style="margin:0">${_esc(p.subject.name)}（${_esc(p.subject.code)}）· 智能综合实验摘要</h3>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <span class="badge badge-gray">口径: ${_esc(p.price_basis)}</span>
            <span class="badge badge-gray">质量: ${_esc(p.data_quality_status)}</span>
            <span class="badge badge-gray">批次: ${_esc(p.session_group)}</span>
            <span class="badge badge-gray">可冻结: ${p.freeze_eligible ? "是" : "否"}</span>
          </div>
        </div>
        <pre style="white-space:pre-wrap;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:10px;font-size:13px;line-height:1.65;margin-top:8px">${_esc(p.explanation && p.explanation.summary_text)}</pre>
        <div class="muted" style="font-size:12px;margin-top:6px">
          模型观点分布：看涨 ${p.model_consensus.up_count} / 震荡 ${p.model_consensus.flat_count} / 看跌 ${p.model_consensus.down_count} —— ${_esc(p.model_consensus.note)}
        </div>
      </div>
      <div class="card" style="margin-bottom:12px">
        <h4>E0～E6 七模型同截点同权重对照表（目标日：${_esc(p.model_comparison[0] && p.model_comparison[0].target_date)}）</h4>
        <div style="overflow-x:auto">
          <table class="table">
            <thead><tr><th>模型</th><th>方向</th><th>基准价</th><th>参考预测价</th><th>相对涨跌%</th><th>80%参考区间</th><th>校准口径</th><th>版本与依据</th></tr></thead>
            <tbody>
              ${(p.model_comparison || []).map(r => `<tr>
                <td><b>${_esc(r.name)}</b></td>
                <td>${_dirBadge(r.direction)}</td>
                <td>${r.ref_price != null ? r.ref_price : "-"}</td>
                <td><b>${r.pred_price != null ? r.pred_price : "-"}</b></td>
                <td>${r.pred_pct != null ? (r.pred_pct >= 0 ? "+" : "") + r.pred_pct + "%" : "-"}</td>
                <td>${r.pred_low != null ? `${r.pred_low} ~ ${r.pred_high}` : "-"}</td>
                <td><span class="badge badge-gray">${_esc(r.calibration_status || "experimental")}</span></td>
                <td style="font-size:12px"><code>${_esc(r.model_version || "")}</code> · ${_esc(r.note)}</td>
              </tr>`).join("")}
            </tbody>
          </table>
        </div>
        ${_renderMinuteRollingBlock(p.intraday_minute_rolling)}
      </div>
      <details class="card">
        <summary style="cursor:pointer;font-weight:600">展开传统排盘专业详情（梅花易数 + 先天八卦 + 奇门遁甲九宫）</summary>
        <div style="margin-top:10px">
          <p><b>梅花易数：</b>${_esc(p.meihua && p.meihua.plain_summary)}</p>
          <p><b>奇门遁甲：</b>${_esc(p.qimen && p.qimen.plain_summary)}</p>
          ${_renderQimenGrid(p.qimen)}
        </div>
      </details>`;
  }

  function render() {
    const root = document.getElementById("easternLabRoot");
    if (!root) return;
    const cfg = (_overview && _overview.settings) || {};
    const tb = (_overview && _overview.trained_bundle) || {};
    const sched = (_overview && _overview.scheduler) || {};
    root.innerHTML = `
      <div style="padding:10px 14px;border-radius:10px;background:#fef3c7;border:1px solid #f59e0b;color:#78350f;margin-bottom:12px;font-size:13px">
        <b>☯ 东方象数量化实验室（v1.10.6.1 一致性闭环版 · 独立实验模块）</b>：离线/在线严格同权重（<code>${_esc(String(tb.bundle_sha256 || "loading").slice(0, 12))}…</code>），采用独立数据库（<code>eastern_lab.db</code>）与正式交易链路完全隔离，后台调度 <b>${sched.running ? (sched.paused ? "已暂停" : "运行中") : "待机"}</b>，严禁作为直接下单依据。
      </div>
      <div class="card" style="margin-bottom:12px">
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <input id="elabQueryInput" class="input" value="${_esc((_lastPred && _lastPred.subject && _lastPred.subject.code) || "上证指数")}" placeholder="股票代码/名称或指数（如 600519 / 蔚蓝锂芯 / 上证指数）" style="min-width:220px;flex:1" />
          <select id="elabHorizonSel" class="input" style="width:120px">
            <option value="1">当日 / T+1</option><option value="2">T+2日</option><option value="3">T+3日</option><option value="5">T+5日</option><option value="10">T+10日</option>
          </select>
          <select id="elabTimelineStepSel" class="input" style="width:110px">
            <option value="15">15分钟轴</option><option value="5">5分钟轴</option>
          </select>
          <input id="elabTargetPriceInput" class="input" type="number" step="0.01" placeholder="可选目标价" style="width:115px" />
          <input id="elabStopPriceInput" class="input" type="number" step="0.01" placeholder="可选止损价" style="width:115px" />
          <button id="btnElabRun" class="btn btn-primary btn-sm" onclick="easternLab.runPredict({freeze:false})" ${_loading ? "disabled" : ""}>${_loading ? "计算中..." : "一键智能排盘与7模型对照"}</button>
          <button id="btnElabFreeze" class="btn btn-sm" onclick="easternLab.runPredict({freeze:true})" ${_loading ? "disabled" : ""}>冻结入库(前向记录)</button>
          <button class="btn btn-sm" onclick="easternLab.copySummary()">一键复制</button>
          <button class="btn btn-sm" onclick="easternLab.exportJson()">导出JSON</button>
        </div>
        ${cfg.enabled === false ? '<div style="color:#dc2626;font-size:12px;margin-top:6px">实验室当前处于关闭状态，请在「14. 隔离设置与库备份」重新启用。</div>' : ""}
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px">
        ${SUB_TABS.map(t => `<button class="btn btn-sm ${_activeTab === t.key ? "btn-primary" : ""}" data-elab-tab="${t.key}" onclick="easternLab.setTab('${t.key}')">${_esc(t.label)}</button>`).join("")}
      </div>
      <div id="easternLabBody">${_renderBody()}</div>
    `;
  }

  window.easternLab = {
    open, render, setTab, runPredict, verifyNow, schedulerAction, backupLabDb,
    saveSettings, addPool, removePool, updateLbFilter, queryLeaderboard, copySummary, exportJson,
  };
})();
