/* v1.10.4.6 Integrated Trajectory, Independent Forecast Canvas, Rolling 1/3/5/15/30/60m, 3-Model Same-Cutoff Comparison, Model Leaderboard & Historical Frozen Review UI */
const trajectoryView = (() => {
  let _code = "";
  let _activeVer = "V0";
  const rollingLabels = {
    ewma_log_return: "现价基准＋EWMA",
    momentum_reversion: "动量与均值回归",
    kalman_local_trend: "卡尔曼局部趋势",
  };
  const rollingDescs = {
    ewma_log_return: "价格中心保持基准，估算近期波动。",
    momentum_reversion: "研究动量及回归近期均值。",
    kalman_local_trend: "研究过滤噪声后的局部趋势。",
  };
  let _rollingModel = "ewma_log_return";
  let _activeHorizon = "day"; // 'day' | '1' | '3' | '5' | '15' | '30' | '60'
  let _showCompareAll = true;
  let _lbWindow = 20;
  let _lbScope = "all"; // 'all' | 'stock'
  let _data = null;
  let _histData = null;
  let _histFilterCode = "";
  let _histFilterDate = "";
  let _histFilterModel = "";
  let _busy = false;
  let _notice = "";
  let _noticeKind = "info";
  let _pollTimer = null;
  let _fChart = null;

  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[m]));
  const el = (id) => document.getElementById(id);

  const featureStats = fs => ({...fs, ...(fs?.build_state || {}), symbols:fs?.symbols ?? fs?.stocks ?? null});
  const featureText = fs => fs.symbols == null ? "股票数待核" : fs.symbols+" 股 / "+(fs.total_rows ?? 0)+" 条";
  function _setNotice(msg, kind = "info") {
    _notice = msg || "";
    _noticeKind = kind;
    render();
  }

  function _stopPoll() {
    if (_pollTimer) {
      clearInterval(_pollTimer);
      _pollTimer = null;
    }
  }

  function _ensureBuildPoll() {
    if (_pollTimer) return;
    _pollTimer = setInterval(async () => {
      try {
        const cfg = await api("/api/v19/config");
        const fs = featureStats(cfg.feature_store || {});
        if (_data) _data.feature_store = fs;
        if (fs.running) {
          const prog = fs.total_stocks ? `${fs.stocks_processed || 0}/${fs.total_stocks} 股` : (fs.phase || "处理中...");
          _setNotice(`⏳ 正在后台构建全市场特征库：${fs.phase || "计算中"}（${prog}，已写入 ${fs.rows_inserted || 0} 条）`, "info");
        } else {
          _stopPoll();
          if (fs.last_error) {
            _setNotice(`⚠️ 特征库构建异常：${fs.last_error}`, "warn");
          } else if (!(fs.symbols > 0 && fs.total_rows > 0)) {
            _setNotice(`特征库尚无可确认有效数据：${featureText(fs)}`, "warn");
          } else {
            _setNotice(`✅ 全市场特征库已有数据：${featureText(fs)}`, "ok");
            if (_code) await load(_code);
          }
        }
      } catch (_) {}
    }, 3000);
  }

  async function load(code) {
    if (!code) return;
    const changed = _code !== code;
    _code = code;
    if (changed) {
      _notice = "";
      _histFilterCode = code;
      _histFilterDate = "";
    }
    const box = el("trajectoryBody");
    if (!box) return;
    try {
      const r = await api(`/api/stocks/${code}/trajectory`);
      if (_code !== code) return;
      _data = r;
      const vers = Object.keys(r.versions || {});
      if (vers.length && !r.versions[_activeVer]) {
        _activeVer = vers[vers.length - 1];
      }
      if (featureStats(r.feature_store || {}).running) {
        _ensureBuildPoll();
      }
      render();
      loadHistoryReview({ silent: true });
    } catch (e) {
      box.innerHTML = `<div class="muted">走势推演暂不可用：${esc(e.message)}</div>`;
    }
  }

  async function refreshRollingReadonly() {
    if (!_code) return;
    try {
      const r = await api(`/api/stocks/${_code}/rolling-forecast/readonly`);
      if (_data) _data.rolling = r;
      _setNotice("✅ 已只读刷新 1/3/5/15/30/60 分钟滚动预测结果（未写入数据库）", "ok");
    } catch (e) {
      _setNotice(`⚠️ 只读刷新失败：${e.message}`, "warn");
    }
  }

  async function generate(version, isBackfill = false) {
    if (!_code || _busy) return;
    _busy = true;
    _setNotice(`⏳ 正在生成 ${version}${isBackfill ? "（研究补算）" : ""}，请稍候...`, "info");
    try {
      const r = await api(`/api/stocks/${_code}/trajectory/generate`, {
        method: "POST",
        body: { version, is_backfill: isBackfill },
      });
      _activeVer = version;
      const msg = r.already_exists
        ? (r.message || `今日 ${version} 已冻结保存，不可覆盖`)
        : isBackfill
        ? `✅ 已生成研究补算版本 ${version}（不计入正式成绩）`
        : `✅ 已冻结不可变版本 ${version}`;
      _busy = false;
      toast(msg);
      _notice = msg;
      _noticeKind = "ok";
      await load(_code);
    } catch (e) {
      _busy = false;
      const msg = `⚠️ ${e.message || "生成失败"}`;
      toast(msg);
      _setNotice(msg, "warn");
    }
  }

  async function runRolling() {
    if (!_code || _busy) return;
    _busy = true;
    _setNotice("⏳ 正在基于真实已完成 1 分钟 K 线手动生成并核验 1/3/5/15/30/60 分钟三模型滚动预测...", "info");
    try {
      const r = await api(`/api/stocks/${_code}/rolling-forecast/run`, { method: "POST", body: {} });
      _busy = false;
      const msg = r.ok
        ? `✅ 已生成 ${r.generated || 0} 条 1~60 分钟预测，因果核验 ${r.verified || 0} 条到期预测${r.fetch_warning ? "（注：" + r.fetch_warning + "）" : ""}`
        : `⚠️ ${r.reason || "暂无真实已完成 1 分钟数据"}`;
      toast(msg);
      _notice = msg;
      _noticeKind = r.ok ? "ok" : "warn";
      await load(_code);
    } catch (e) {
      _busy = false;
      const msg = `⚠️ 滚动预测失败：${e.message}`;
      toast(msg);
      _setNotice(msg, "warn");
    }
  }

  async function _reloadLeaderboard() {
    try {
      const qs = new URLSearchParams({ window_days: String(_lbWindow) });
      if (_lbScope === "stock" && _code) qs.set("code", _code);
      const r = await api(`/api/v19/leaderboard?${qs.toString()}`);
      if (_data) _data.leaderboard = r;
      renderVerifyAndLeaderboard();
    } catch (_) {}
  }

  async function setLeaderboardWindow(days) {
    _lbWindow = Number(days || 0);
    await _reloadLeaderboard();
  }

  async function setLeaderboardScope(scope) {
    _lbScope = scope === "stock" ? "stock" : "all";
    await _reloadLeaderboard();
  }

  async function loadHistoryReview(opts = {}) {
    try {
      const qs = new URLSearchParams();
      if (_histFilterCode) qs.set("code", _histFilterCode);
      if (_histFilterDate) qs.set("trade_date", _histFilterDate);
      if (_histFilterModel) qs.set("model_name", _histFilterModel);
      const r = await api(`/api/forecast-history${qs.toString() ? "?" + qs.toString() : ""}`);
      _histData = r;
      renderVerifyAndLeaderboard();
    } catch (e) {
      if (!opts.silent) toast("历史冻结预测复盘加载失败：" + e.message);
    }
  }

  function setHistoryFilter(field, val) {
    if (field === "code") _histFilterCode = String(val || "").trim();
    if (field === "date") _histFilterDate = String(val || "").trim();
    if (field === "model") _histFilterModel = String(val || "").trim();
    loadHistoryReview();
  }

  function exportHistoryReview(fmt) {
    const qs = new URLSearchParams({ fmt: fmt === "csv" ? "csv" : "md" });
    if (_histFilterCode) qs.set("code", _histFilterCode);
    if (_histFilterDate) qs.set("trade_date", _histFilterDate);
    if (_histFilterModel) qs.set("model_name", _histFilterModel);
    window.open(`/api/forecast-history/export?${qs.toString()}`, "_blank");
  }

  async function buildFeatureStore() {
    try {
      const r = await api("/api/v19/feature-store/build", { method: "POST", body: {} });
      const msg = r.started || r.status === "started"
        ? "⏳ 已启动全市场历史特征库后台构建（约 1~2 分钟，下方将每 3 秒刷新进度，不阻塞持仓风控）"
        : "⏳ 特征库正在后台构建中，下方将自动刷新进度...";
      toast(msg);
      if (_data && r.feature_store) _data.feature_store = r.feature_store;
      _setNotice(msg, "info");
      _ensureBuildPoll();
    } catch (e) {
      const msg = `⚠️ 启动特征库构建失败：${e.message}`;
      toast(msg);
      _setNotice(msg, "warn");
    }
  }

  async function _copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (_) {}
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return ok;
    } catch (_) {
      return false;
    }
  }

  async function exportMd() {
    if (!_code) return;
    try {
      const r = await api(`/api/stocks/${_code}/trajectory/export`);
      if (r.markdown) {
        const copied = await _copyText(r.markdown);
        const msg = copied
          ? "✅ 已复制脱敏分析资料（Markdown）到剪贴板，可直接粘贴给 GPT / Gemini"
          : "⚠️ 浏览器拦截了自动复制，请重试或升级浏览器权限";
        toast(msg);
        _setNotice(msg, copied ? "ok" : "warn");
      } else {
        _setNotice("⚠️ 当前股票暂无可导出的今日推演资料", "warn");
      }
    } catch (e) {
      const msg = `⚠️ 导出失败：${e.message}`;
      toast(msg);
      _setNotice(msg, "warn");
    }
  }

  function selectVer(v) {
    _activeVer = v;
    _activeHorizon = "day";
    render();
  }

  function selectHorizon(h) {
    _activeHorizon = String(h || "day");
    render();
  }

  function selectRollingModel(model) {
    if (!Object.hasOwn(rollingLabels, model)) return;
    _rollingModel = model;
    if (_activeHorizon === "day") _activeHorizon = "5";
    render();
  }

  function toggleCompareAll(checked) {
    _showCompareAll = !!checked;
    _drawForecastCanvas();
  }

  function _drawForecastCanvas() {
    const canvas = el("forecastCanvas");
    const hud = el("forecastHud");
    if (!canvas || !window.ForecastCanvasChart) return;
    if (!_fChart || _fChart.canvas !== canvas) {
      _fChart = new window.ForecastCanvasChart(canvas, hud);
    }
    _fChart.setData(_data, {
      horizon: _activeHorizon,
      rollingModel: _rollingModel,
      activeVer: _activeVer,
      showCompareAll: _showCompareAll,
    });
  }

  function _stageLabel(stage) {
    const map = {
      APPROACHING: "接近条件",
      PRELIMINARY: "条件初步满足",
      WAITING_CONFIRM: "等待连续确认",
      CONFIRMED: "条件正式满足",
      VOIDED: "机会作废",
      STANDBY: "观察待定",
    };
    return map[stage] || stage || "观察中";
  }

  function renderVerifyAndLeaderboard() {
    const lbEl = el("verifyLeaderboardBody");
    if (!lbEl || !_data) return;
    const checks = _data.node_checks || [];
    const rolling = _data.rolling || {};
    const rHist = rolling.history || [];
    const lb = _data.leaderboard || {};
    const ma = _data.minute_archive || {};
    const mdc = _data.minute_day_completeness || {};
    const qst = (_data.scheduler && _data.scheduler.queue_status) || {};

    const winBtns = [
      [5, "近5日"],
      [10, "近10日"],
      [20, "近20日"],
      [60, "近60日"],
      [0, "全部历史"],
    ]
      .map(
        ([d, lbl]) =>
          `<button class="btn btn-sm ${_lbWindow === d ? "btn-primary" : ""}" onclick="trajectoryView.setLeaderboardWindow(${d})">${lbl}</button>`
      )
      .join(" ");

    const lbRows = (lb.horizons || [])
      .map(
        (h) => `<tr>
        <td><b>${esc(h.label)}</b></td>
        <td><span class="badge ${h.status === "candidate" ? "badge-green" : "badge-gray"}">${esc(h.status_label)}</span></td>
        <td class="num">${h.verified_samples}（${h.distinct_days}天）</td>
        <td class="num">${h.mae != null ? h.mae.toFixed(4) : "--"} / ${h.baseline_mae != null ? h.baseline_mae.toFixed(4) : "--"}</td>
        <td class="num">${h.baseline_zero_error ? "基准0误差" : h.skill != null ? (h.skill * 100).toFixed(1) + "%" : "--"}</td>
        <td class="num">${h.band_hit_rate_pct != null ? h.band_hit_rate_pct + "%" : "--"}（宽 ${h.avg_band_width_pct != null ? h.avg_band_width_pct + "%" : "--"}）</td>
        <td class="num">${h.interval_score != null ? h.interval_score.toFixed(4) : "--"}</td>
        <td class="num">压${h.obstacle_counts?.hit_resistance_first || 0} / 支${h.obstacle_counts?.hit_support_first || 0} / 同根${h.obstacle_counts?.both_same_bar_unknown || 0}</td>
      </tr>`
      )
      .join("");

    const regRows = (lb.registry || [])
      .map(
        (m) => `<tr>
        <td><code>${esc(m.model_id)}</code></td>
        <td>${esc(m.family)}</td>
        <td>${m.horizon_min === 240 ? "全天" : m.horizon_min + "分钟"}</td>
        <td><span class="badge badge-gray">${esc(m.status)}</span></td>
        <td>${esc(m.note)}</td>
      </tr>`
      )
      .join("");

    function nodeResult(check) {
      if (check.status === "excluded" || check.excluded_known)
        return "不参与评分" + (check.unverified_reason ? " · " + check.unverified_reason : "");
      if (check.status !== "verified")
        return "数据不足" + (check.unverified_reason ? " · " + check.unverified_reason : "");
      const precision = [check.hit_05pct && "0.5%", check.hit_025atr && "0.25 ATR"].filter(Boolean);
      return (check.in_interval ? "区间命中" : "区间偏离") +
        (precision.length ? " · 精度命中 " + precision.join(" / ") : " · 未达精度阈值");
    }

    const nodeRows = checks
      .map(
        (c) => `<tr>
        <td><b>${esc(c.version)} · ${esc(c.node_time)}</b></td>
        <td class="num">${c.pred_price != null ? Number(c.pred_price).toFixed(2) : "--"}</td>
        <td class="num">${c.actual_price != null ? Number(c.actual_price).toFixed(2) : "未核验"}</td>
        <td class="num">${c.abs_error != null ? Number(c.abs_error).toFixed(2) : "--"}</td>
        <td class="num">${c.rel_error_pct != null ? Number(c.rel_error_pct).toFixed(2) + "%" : "--"}</td>
        <td>${esc(nodeResult(c))}${c.backfilled_from_m1 ? " (分钟补录)" : ""}</td>
      </tr>`
      )
      .join("");

    const rollRows = rHist
      .slice(0, 20)
      .map(
        (r) => `<tr>
        <td><b>${r.horizon_min}分</b>${r.tier === "experimental_micro" ? " <span class='muted'>(实验)</span>" : ""}</td>
        <td class="num">${esc(r.data_cutoff_time)} → ${esc(r.target_time)}</td>
        <td class="num">${Number(r.pred_price).toFixed(2)}（${Number(r.pred_low).toFixed(2)}~${Number(r.pred_high).toFixed(2)}）</td>
        <td class="num">${r.actual_price != null ? Number(r.actual_price).toFixed(2) : "--"}</td>
        <td class="num">${r.abs_error != null ? Number(r.abs_error).toFixed(3) : "--"}</td>
        <td>${r.status === "verified" ? (r.in_band ? "✅区间命中" : "⚠️超出区间") : r.is_cross_session ? "跨时段不混评" : "⏳待核验"}</td>
        <td>${esc(r.obstacle_outcome || "--")}</td>
      </tr>`
      )
      .join("");

    const scopeBtns = `
      <button class="btn btn-sm ${_lbScope === "all" ? "btn-primary" : ""}" onclick="trajectoryView.setLeaderboardScope('all')">全部股票</button>
      <button class="btn btn-sm ${_lbScope === "stock" ? "btn-primary" : ""}" onclick="trajectoryView.setLeaderboardScope('stock')">当前个股(${esc(_code || "--")})</button>
    `;

    // Historical frozen forecast review (§8)
    const hd = _histData || {};
    const hDates = hd.available_dates || [];
    const hStocks = hd.available_stocks || [];
    const hDaily = hd.daily || [];
    const hRoll = hd.rolling || [];
    const hTraj = hd.trajectory || [];

    const histDailyRows = hDaily.slice(0, 40).map((r) => `<tr>
      <td><b>${esc(r.code)}</b></td>
      <td class="num">${esc(r.signal_date)}</td>
      <td>${esc(r.horizon_label)}<div class="muted num" style="font-size:10.5px">${esc(r.target_date)} ${esc(r.target_time)}</div></td>
      <td>${esc(r.model_label)}<div class="muted" style="font-size:10.5px">${esc(r.feature_mode)}</div></td>
      <td class="num"><b>${r.pred_price != null ? Number(r.pred_price).toFixed(2) : "--"}</b><div class="muted" style="font-size:10.5px">80%: ${r.pred_low80 != null ? Number(r.pred_low80).toFixed(2) : "--"}~${r.pred_high80 != null ? Number(r.pred_high80).toFixed(2) : "--"}</div></td>
      <td class="num">${r.actual_price != null ? Number(r.actual_price).toFixed(2) : "--"}</td>
      <td class="num">${r.abs_error != null ? Number(r.abs_error).toFixed(3) : "--"}${r.rel_error_pct != null ? ` (${Number(r.rel_error_pct).toFixed(2)}%)` : ""}</td>
      <td>${r.in_80 === 1 ? "✅命中" : r.in_80 === 0 ? "⚠️偏离" : "--"}</td>
      <td class="num" style="font-size:11px">截止 ${esc(r.info_cutoff)}<br>冻结 ${esc(r.frozen_at || "--")}${r.verified_at ? `<br>核验 ${esc(r.verified_at)}` : ""}</td>
      <td><span class="badge ${r.forward_eligible ? "badge-green" : "badge-gray"}">${r.forward_eligible ? "正式前向" : "排除"}</span><div style="font-size:11px;margin-top:2px">${esc(r.status_label)}</div></td>
    </tr>`).join("");

    const histRollRows = hRoll.slice(0, 30).map((r) => `<tr>
      <td><b>${esc(r.code)}</b></td>
      <td class="num">${esc(r.trade_date)}</td>
      <td>${esc(r.model_label)}</td>
      <td class="num">${esc(r.info_cutoff)} → ${esc(r.target_time)}</td>
      <td class="num">${r.pred_price != null ? Number(r.pred_price).toFixed(2) : "--"}（${r.pred_low != null ? Number(r.pred_low).toFixed(2) : "--"}~${r.pred_high != null ? Number(r.pred_high).toFixed(2) : "--"}）</td>
      <td class="num">${r.actual_price != null ? Number(r.actual_price).toFixed(2) : "--"}</td>
      <td class="num">${r.abs_error != null ? Number(r.abs_error).toFixed(3) : "--"}${r.rel_error_pct != null ? ` (${Number(r.rel_error_pct).toFixed(2)}%)` : ""}</td>
      <td><span class="badge ${r.forward_eligible ? "badge-green" : "badge-gray"}">${r.forward_eligible ? "正式" : "排除"}</span> ${esc(r.status_label)}</td>
    </tr>`).join("");

    const histTrajRows = hTraj.slice(0, 20).map((r) => `<tr>
      <td><b>${esc(r.code)}</b></td>
      <td class="num">${esc(r.trade_date)}</td>
      <td><b>${esc(r.version)}</b></td>
      <td class="num">${r.pred_price != null ? Number(r.pred_price).toFixed(2) : "--"}（${r.pred_low != null ? Number(r.pred_low).toFixed(2) : "--"}~${r.pred_high != null ? Number(r.pred_high).toFixed(2) : "--"}）</td>
      <td class="num">${r.actual_price != null ? Number(r.actual_price).toFixed(2) : "--"}</td>
      <td class="num">${r.abs_error != null ? Number(r.abs_error).toFixed(3) : "--"}${r.rel_error_pct != null ? ` (${Number(r.rel_error_pct).toFixed(2)}%)` : ""}</td>
      <td class="num" style="font-size:11px">截止 ${esc(r.info_cutoff)}<br>冻结 ${esc(r.frozen_at)}</td>
      <td><span class="badge ${r.forward_eligible ? "badge-green" : "badge-gray"}">${r.forward_eligible ? "正式" : "补算"}</span> ${esc(r.status_label)}</td>
    </tr>`).join("");

    lbEl.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:8px">
        <div><b>1/3/5/15/30/60 分钟三模型长期排行榜（按交易日分组防重叠虚增）</b> <span class="muted" style="font-size:12px">维度：${_lbScope === "stock" ? "个股 " + esc(_code) : "全部股票"}</span></div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">${scopeBtns}<span style="color:#cbd5e1">|</span>${winBtns}</div>
      </div>
      <div class="muted" style="font-size:12px;margin-bottom:8px">${esc(lb.note || "")}（分钟参考带尚未完成实盘校准，不代表真实 80%/90% 覆盖概率。）</div>
      <div class="table-wrap" style="margin-bottom:14px">
        <table>
          <thead><tr><th>周期 · 分钟模型</th><th>模型状态</th><th>样本(天数)</th><th>MAE / 基准MAE</th><th>Skill改善</th><th>区间命中率(宽度)</th><th>Interval Score</th><th>先触压/支统计</th></tr></thead>
          <tbody>${lbRows || '<tr><td colspan="8" class="muted">暂无已核验短周期样本</td></tr>'}</tbody>
        </table>
      </div>

      <!-- §8 个股历史冻结预测复盘（严格只读，绝不事后重算） -->
      <div id="historicalForecastReviewCard" style="border:1px solid #cbd5e1;border-radius:10px;padding:12px;background:#ffffff;margin-bottom:14px">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:8px">
          <div>
            <b>历史冻结预测复盘（严格只读 · 绝不事后重算）</b>
            <span class="muted" style="font-size:11.5px;margin-left:6px">支持按日期 / 个股 / 模型查看 V0~V2、1~60分滚动及 T+1~T+3 四模型原始冻结记录</span>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <button type="button" class="btn btn-sm" onclick="trajectoryView.loadHistoryReview()">↻ 只读刷新</button>
            <button type="button" class="btn btn-sm" onclick="trajectoryView.exportHistoryReview('md')">导出脱敏 Markdown</button>
            <button type="button" class="btn btn-sm" onclick="trajectoryView.exportHistoryReview('csv')">导出脱敏 CSV</button>
          </div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px;font-size:12px">
          <label>股票
            <select id="histReviewStock" onchange="trajectoryView.setHistoryFilter('code', this.value)">
              <option value="" ${!_histFilterCode ? "selected" : ""}>全部有记录股票</option>
              ${Array.from(new Set([_code, ...hStocks].filter(Boolean))).map((c) => `<option value="${esc(c)}" ${c === _histFilterCode ? "selected" : ""}>${esc(c)}</option>`).join("")}
            </select>
          </label>
          <label>日期
            <select id="histReviewDate" onchange="trajectoryView.setHistoryFilter('date', this.value)">
              <option value="" ${!_histFilterDate ? "selected" : ""}>全部日期</option>
              ${hDates.map((d) => `<option value="${esc(d)}" ${d === _histFilterDate ? "selected" : ""}>${esc(d)}</option>`).join("")}
            </select>
          </label>
          <label>模型
            <select id="histReviewModel" onchange="trajectoryView.setHistoryFilter('model', this.value)">
              <option value="" ${!_histFilterModel ? "selected" : ""}>全部模型</option>
              <option value="naive_persistence" ${_histFilterModel === "naive_persistence" ? "selected" : ""}>日线 · Naive Persistence</option>
              <option value="ridge" ${_histFilterModel === "ridge" ? "selected" : ""}>日线 · Ridge</option>
              <option value="gbr_l1" ${_histFilterModel === "gbr_l1" ? "selected" : ""}>日线 · GBR L1</option>
              <option value="lightgbm_l1" ${_histFilterModel === "lightgbm_l1" ? "selected" : ""}>日线 · LightGBM L1</option>
              <option value="ewma_log_return" ${_histFilterModel === "ewma_log_return" ? "selected" : ""}>分钟 · 现价基准＋EWMA</option>
              <option value="momentum_reversion" ${_histFilterModel === "momentum_reversion" ? "selected" : ""}>分钟 · 动量与均值回归</option>
              <option value="kalman_local_trend" ${_histFilterModel === "kalman_local_trend" ? "selected" : ""}>分钟 · 卡尔曼局部趋势</option>
              <option value="V0" ${_histFilterModel === "V0" ? "selected" : ""}>盘前推演 V0</option>
              <option value="V1" ${_histFilterModel === "V1" ? "selected" : ""}>竞价推演 V1</option>
              <option value="V2" ${_histFilterModel === "V2" ? "selected" : ""}>午盘推演 V2</option>
            </select>
          </label>
          <span class="muted">共匹配：日线四模型 <b>${hDaily.length}</b> 条 · 分钟滚动 <b>${hRoll.length}</b> 条 · V0~V2 <b>${hTraj.length}</b> 条</span>
        </div>

        <details open style="margin-bottom:8px">
          <summary style="cursor:pointer;font-weight:600;font-size:12.5px">① 未来 T+1开 / T+1收 / T+2收 / T+3收 四模型历史冻结与核验（${hDaily.length} 条）</summary>
          <div class="table-wrap" style="margin-top:6px">
            <table>
              <thead><tr><th>股票</th><th>信号日</th><th>目标</th><th>模型</th><th>原预测(80%区间)</th><th>实际价</th><th>绝对/相对误差</th><th>区间命中</th><th>截止/冻结/核验时间</th><th>资格与状态</th></tr></thead>
              <tbody>${histDailyRows || '<tr><td colspan="10" class="muted">当前筛选下无已冻结日线四模型记录（缺失记录如实显示缺失，绝不事后补算）</td></tr>'}</tbody>
            </table>
          </div>
        </details>

        <details style="margin-bottom:8px">
          <summary style="cursor:pointer;font-weight:600;font-size:12.5px">② 盘中 1/3/5/15/30/60 分钟历史冻结记录（${hRoll.length} 条）</summary>
          <div class="table-wrap" style="margin-top:6px">
            <table>
              <thead><tr><th>股票</th><th>日期</th><th>周期·模型</th><th>截止→目标</th><th>原预测(参考带)</th><th>实际价</th><th>绝对/相对误差</th><th>资格与状态</th></tr></thead>
              <tbody>${histRollRows || '<tr><td colspan="8" class="muted">当前筛选下无已冻结分钟滚动记录</td></tr>'}</tbody>
            </table>
          </div>
        </details>

        <details>
          <summary style="cursor:pointer;font-weight:600;font-size:12.5px">③ 盘前 V0 / 竞价 V1 / 午盘 V2 历史冻结记录（${hTraj.length} 条）</summary>
          <div class="table-wrap" style="margin-top:6px">
            <table>
              <thead><tr><th>股票</th><th>日期</th><th>版本</th><th>预计收盘(区间)</th><th>实际收盘</th><th>绝对/相对误差</th><th>截止/冻结时间</th><th>资格与状态</th></tr></thead>
              <tbody>${histTrajRows || '<tr><td colspan="8" class="muted">当前筛选下无 V0/V1/V2 历史冻结记录</td></tr>'}</tbody>
            </table>
          </div>
        </details>
      </div>

      <div style="display:grid;grid-template-columns:minmax(0,1fr);gap:14px;margin-bottom:14px">
        <div>
          <div style="font-weight:700;font-size:13px;margin-bottom:6px">今日全天十节点核验明细</div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>版本·节点</th><th>预测价</th><th>实际价</th><th>绝对误差</th><th>相对误差</th><th>结果</th></tr></thead>
              <tbody>${nodeRows || '<tr><td colspan="6" class="muted">今日暂无十节点核验记录</td></tr>'}</tbody>
            </table>
          </div>
        </div>
        <div>
          <div style="font-weight:700;font-size:13px;margin-bottom:6px">今日 1/3/5/15/30/60 分钟滚动核验明细（最新20条）</div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>周期</th><th>发出→目标</th><th>预测(区间)</th><th>实际价</th><th>误差</th><th>状态</th><th>障碍触及</th></tr></thead>
              <tbody>${rollRows || '<tr><td colspan="7" class="muted">今日暂无短周期滚动预测记录</td></tr>'}</tbody>
            </table>
          </div>
        </div>
      </div>

      <div style="padding:10px 12px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;font-size:12px;margin-bottom:12px">
        <b>分钟数据库覆盖与采集队列</b>：全库已归档 ${ma.symbols ?? ma.stocks ?? 0} 股 / ${ma.trading_days ?? ma.trade_days ?? 0} 交易日 / ${ma.complete_bars || 0} 根完整 1m K线；
        当前股应采集窗口 <b>${esc(mdc.expected_window || "--")}</b> 完整率 <b>${mdc.expected_window_completeness_pct != null ? mdc.expected_window_completeness_pct + "%" : "未开始"}</b>（${mdc.expected_complete_bars ?? "--"}/${mdc.expected_bars ?? "--"} 根；全天常规 ${mdc.regular_complete_bars ?? "--"}/240 根，${mdc.full_day_completeness_pct ?? 0}%；额外时点 ${mdc.extra_complete_bars ?? 0} 根；未来排除 ${mdc.future_bars_excluded || 0} 根）。
        ${qst.status_note ? `<br>采集队列：${esc(qst.status_note)}` : (qst.capacity ? `<br>采集队列：活跃 ${qst.active_count ?? (qst.active_codes || []).length}/${qst.capacity} 只，排队 ${qst.queued_count ?? (qst.queued_codes || []).length} 只` : "")}
        ${mdc.missing_reason ? `<br>说明：${esc(mdc.missing_reason)}` : ""}
      </div>

      <details>
        <summary style="cursor:pointer;font-size:12.5px;color:#255cb2;font-weight:600">查看多模型注册表与扩展接口状态（Kalman / 分钟KNN / 分位数回归 / LightGBM）</summary>
        <div class="table-wrap" style="margin-top:8px">
          <table>
            <thead><tr><th>模型 ID</th><th>家族</th><th>周期</th><th>当前生命周期状态</th><th>说明</th></tr></thead>
            <tbody>${regRows}</tbody>
          </table>
        </div>
      </details>
    `;
  }

  function render() {
    const box = el("trajectoryBody");
    const title = el("trajectoryTitle");
    if (!box || !_data) return;
    const versions = _data.versions || {};
    const v = versions[_activeVer] || versions.V1 || versions.V0 || versions.V2 || null;

    if (window.state && state.chart && typeof state.chart.setPrediction === "function") {
      state.chart.setPrediction(v ? v.trajectory : null);
    }

    const verKeys = ["V0", "V1", "V2"];
    const verTabs = verKeys
      .map((k) => {
        const has = !!versions[k];
        const act = _activeHorizon === "day" && k === _activeVer && has ? "btn-primary" : "";
        return `<button class="btn btn-sm ${act}" ${has ? `onclick="trajectoryView.selectVer('${k}')"` : "disabled"}>${k}${has ? " ✓" : ""}</button>`;
      })
      .join(" ");

    const horizonTabs = [
      ["day", "全天走势"],
      ["1", "1分(实验)"],
      ["3", "3分(实验)"],
      ["5", "5分(滚动)"],
      ["15", "15分(滚动)"],
      ["30", "30分(滚动)"],
      ["60", "60分(滚动)"],
    ]
      .map(
        ([h, lbl]) =>
          `<button class="btn btn-sm ${_activeHorizon === h ? "btn-primary" : ""}" onclick="trajectoryView.selectHorizon('${h}')">${lbl}</button>`
      )
      .join(" ");

    const dis = _busy ? "disabled" : "";
    const fsRunning = !!featureStats(_data.feature_store || {}).running;
    const advancedOpen = el("trajectoryAdvanced")?.open || false;
    const actions = `
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:6px">
        ${verTabs}
        <span style="color:#cbd5e1">|</span>
        ${horizonTabs}
        <label title="此下拉框仅切换上方曲线与卡片显示的分钟模型视图，不是启用开关；三个分钟模型后台始终并行计算">查看分钟模型 <select id="rollingModelSelect" onchange="trajectoryView.selectRollingModel(this.value)">
          ${Object.entries(rollingLabels).map(([id, label]) => `<option value="${id}" ${id === _rollingModel ? "selected" : ""}>${esc(label)}</option>`).join("")}
        </select></label>
        <label style="display:inline-flex;align-items:center;gap:4px;font-size:12px;margin-left:4px;cursor:pointer">
          <input type="checkbox" ${_showCompareAll ? "checked" : ""} onchange="trajectoryView.toggleCompareAll(this.checked)" />
          <span>叠加对比 V0/V1/V2</span>
        </label>
        <button class="btn btn-sm" ${dis} onclick="trajectoryView.refreshRollingReadonly()" title="仅读取已保存结果，不写入数据库">仅查看结果（只读刷新）</button>
        <button class="btn btn-sm btn-primary" ${dis} onclick="trajectoryView.runRolling()" title="主动拉取已完成1m K线并生成/核验 1/3/5/15/30/60 分钟三模型预测">手动生成/核验（1~60分）</button>
      </div>
      <div class="muted" style="font-size:11.5px;margin-bottom:8px">
        💡 分钟模型下拉菜单<b>仅用于切换当前查看的模型视图，并非启用开关</b>（三模型在盘中自动并行生成）：
        <b>现价基准＋EWMA</b>（${esc(rollingDescs.ewma_log_return)}）｜
        <b>动量与均值回归</b>（${esc(rollingDescs.momentum_reversion)}）｜
        <b>卡尔曼局部趋势</b>（${esc(rollingDescs.kalman_local_trend)}）
      </div>
      <details id="trajectoryAdvanced" ${advancedOpen ? "open" : ""} style="margin-bottom:8px"><summary>模型管理与手动补算</summary>
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px">
          <button class="btn btn-sm" ${dis} onclick="trajectoryView.generate('V0',false)">生成 V0 盘前</button>
          <button class="btn btn-sm" ${dis} onclick="trajectoryView.generate('V1',false)">生成 V1 竞价</button>
          <button class="btn btn-sm" ${dis} onclick="trajectoryView.generate('V2',false)">生成 V2 午盘</button>
          <button class="btn btn-sm" ${dis} onclick="trajectoryView.generate('V0',true)">研究补算</button>
          <button class="btn btn-sm" ${fsRunning ? "disabled" : ""} onclick="trajectoryView.buildFeatureStore()">${fsRunning ? "特征库构建中..." : "构建全市场特征库"}</button>
          <button class="btn btn-sm" onclick="trajectoryView.exportMd()">导出给 GPT/Gemini</button>
        </div>
      </details>`;

    let noticeHtml = "";
    if (_notice) {
      const nStyle =
        _noticeKind === "warn"
          ? "background:#fef3c7;border:1px solid #f59e0b;color:#92400e;"
          : _noticeKind === "ok"
          ? "background:#ecfdf5;border:1px solid #34d399;color:#065f46;"
          : "background:#eff6ff;border:1px solid #93c5fd;color:#1e3a8a;";
      noticeHtml = `<div style="margin-bottom:8px;padding:7px 10px;border-radius:7px;font-size:12px;${nStyle}">${esc(_notice)}</div>`;
    }

    const dev = _activeHorizon === "day" ? (_data.deviation_by_version?.[_activeVer] || _data.deviation || {}) : {};
    const devCls = dev.severity === "high" ? "high" : dev.deviated ? "warn" : "";
    const devHtml = dev.summary
      ? `<div class="deviation-banner ${devCls}"><b>客观偏差分析</b>：${esc(dev.summary)}</div>`
      : "";

    // Rolling horizon cards (all 6 horizons: 1/3/5/15/30/60m!)
    const latestRoll = _data.rolling?.latest_by_family?.[_rollingModel] || {};
    const rollCards = [1, 3, 5, 15, 30, 60]
      .map((h) => {
        const r = latestRoll[h] || latestRoll[String(h)];
        const isExp = h <= 3;
        const actCls = _activeHorizon === String(h) ? "active" : "";
        if (!r) {
          return `<div class="rolling-card ${actCls}" style="cursor:pointer" onclick="trajectoryView.selectHorizon('${h}')">
            <div><b>未来 ${h} 分钟</b> <span class="badge ${isExp ? "badge-yellow" : "badge-blue"}">${isExp ? "实验" : "滚动"}</span></div>
            <div class="muted" style="margin-top:4px">${_data.market_session?.is_open === false ? "休市时段 · 今日无此周期预测记录" : "等待真实已完成 1m 分钟数据"}</div>
          </div>`;
        }
        const pct = r.ref_price > 0 ? (((r.pred_price - r.ref_price) / r.ref_price) * 100).toFixed(2) : "0.00";
        return `<div class="rolling-card ${actCls}" style="cursor:pointer" onclick="trajectoryView.selectHorizon('${h}')">
          <div><b>未来 ${h} 分钟</b> <span class="badge ${isExp ? "badge-yellow" : "badge-blue"}">${isExp ? "实验研究" : "盘中滚动"}</span></div>
          <div class="num" style="margin-top:2px">中位 <b>${Number(r.pred_price).toFixed(2)}</b> (${pct}%)</div>
          <div class="num muted">未校准参考带 ${Number(r.pred_low).toFixed(2)} ~ ${Number(r.pred_high).toFixed(2)}</div>
          <div class="muted" style="font-size:11px">${r.run_mode === "research" ? "历史研究补算 · " : ""}截止 ${esc(r.data_cutoff_time)} → 目标 ${esc(r.target_time)} · ${r.status === "verified" ? "已核验" : r.is_cross_session ? "跨休市不混评" : _data.market_session?.is_open === false ? "休市 · 历史记录" : "待核验"}</div>
        </div>`;
      })
      .join("");

    // Strict same-cutoff 3-model comparison table across 1/3/5/15/30/60m (§6.5 + Part II §7 consensus/divergence)
    const scc = _data.rolling?.same_cutoff_comparison || {};
    const mcd = (_data.rolling?.consensus_divergence && _data.rolling.consensus_divergence.by_horizon) || _data.rolling?.consensus_divergence || {};
    const cmpRows = [1, 3, 5, 15, 30, 60].map((h) => {
      const slot = scc[String(h)] || {};
      const mMap = slot.models || {};
      const cd = mcd[String(h)] || null;
      const cell = (fam) => {
        const it = mMap[fam];
        if (!it || !it.available) return `<td class="muted">同截止暂无</td>`;
        const pct = it.ref_price > 0 ? (((it.pred_price - it.ref_price) / it.ref_price) * 100).toFixed(2) : "0.00";
        return `<td class="num"><b>${Number(it.pred_price).toFixed(2)}</b> (${pct}%)<div class="muted" style="font-size:10.5px">未校准 ${Number(it.pred_low).toFixed(2)}~${Number(it.pred_high).toFixed(2)}${it.actual_price != null ? ` · 实${Number(it.actual_price).toFixed(2)}` : ""}</div></td>`;
      };
      const cdCell = (cd && cd.aligned_model_count > 0)
        ? `<td class="num" style="font-size:11px">涨${cd.bullish_count ?? 0}/平${cd.flat_count ?? 0}/跌${cd.bearish_count ?? 0}<div class="muted" style="font-size:10px">差 ${cd.max_price_diff_yuan != null ? Number(cd.max_price_diff_yuan).toFixed(3) : "--"}元 · 重叠 ${cd.band_overlap_pct != null ? Number(cd.band_overlap_pct).toFixed(0) + "%" : "--"}</div></td>`
        : `<td class="muted">--</td>`;
      return `<tr>
        <td><b>${h}分钟</b></td>
        <td class="num">${slot.data_cutoff_time ? `${esc(slot.data_cutoff_time)} → ${esc(slot.target_time)}` : '<span class="muted">--</span>'}</td>
        ${cell("ewma_log_return")}
        ${cell("momentum_reversion")}
        ${cell("kalman_local_trend")}
        ${cdCell}
      </tr>`;
    }).join("");

    const sameCutoffHtml = `
      <div id="rolling3ModelCompareBox" style="margin-top:10px;border:1px solid #e2e8f0;border-radius:8px;padding:10px;background:#ffffff">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:6px">
          <b style="font-size:12.5px">三分钟模型同一截止时刻对照与分歧表（1/3/5/15/30/60 分钟）</b>
          <span class="badge badge-gray">严格对齐相同(股票, 截止时间, 目标时刻) · 绝不将不同时点混比</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>周期</th>
                <th>同一截止 → 目标</th>
                <th>现价基准＋EWMA</th>
                <th>动量与均值回归</th>
                <th>卡尔曼局部趋势</th>
                <th>一致性 / 分歧</th>
              </tr>
            </thead>
            <tbody>${cmpRows}</tbody>
          </table>
        </div>
        <div class="muted" style="font-size:11px;margin-top:5px">
          ⚠️ ${esc(_data.rolling?.band_notice || "现有分钟预测区间尚未完成实盘校准，仅作未校准参考带，绝不冒充真实 80% 或 90% 覆盖概率；跨午休、跨收盘、过期及演示数据已严格排除正式评分；三模型同向绝不等同于真实上涨概率。")}
        </div>
      </div>
    `;

    const fs = featureStats(_data.feature_store || {});
    const fsProgress = fs.running
      ? `构建中 ${fs.stocks_processed || 0}/${fs.total_stocks || "?"} 股`
      : featureText(fs);

    let dailyDetailHtml = "";
    if (v) {
      const s = v.structure || {};
      const sim = v.similarity || {};
      const credMap = { high: "高可信", medium: "中可信", low: "低可信", insufficient: "样本不足" };
      const credLabel =
        typeof sim.credibility === "string"
          ? credMap[sim.credibility] || (sim.credibility === "research_ok" ? "研究参考（非交易概率）" : "可信度待核")
          : (sim.credibility && sim.credibility.label) || "研究参考";
      const scObj = v.scenarios || {};
      const branchesList = Array.isArray(scObj)
        ? scObj
        : Object.entries(scObj.branches || {}).map(([id, b]) => ({ id, ...(b || {}) }));
      if (title) {
        title.textContent = `智能走势推演 · ${_data.code} · ${v.version}${v.late_v1 ? "(迟到修正)" : ""}（${credLabel}）`;
      }
      const scHtml = branchesList
        .map(
          (sc) => `
          <div style="border:1px solid ${sc.status === "active" ? "#93c5fd" : "#e2e8f0"};border-radius:8px;padding:8px 10px;background:${sc.status === "active" ? "#eff6ff" : "#fafcff"}">
            <div><b>${esc(sc.name || sc.id)}</b> · <span class="badge ${sc.stage === "CONFIRMED" ? "badge-green" : sc.stage === "VOIDED" ? "badge-red" : "badge-gray"}">${esc(_stageLabel(sc.stage))}</span></div>
            <div style="font-size:12px;margin-top:3px">条件：${esc(sc.condition || sc.trigger || "--")}</div>
            <div style="font-size:12px;color:#475569;margin-top:2px">纪律：${esc(sc.action || sc.confirm || "--")}</div>
          </div>`
        )
        .join("");

      const activeBanner = scObj.active_reason
        ? `<div style="font-size:12px;margin:6px 0;color:#1e3a8a">当前剧本判定：<b>${esc(_stageLabel(scObj.confirmation_stage))}</b> — ${esc(scObj.active_reason)}</div>`
        : "";

      dailyDetailHtml = `
        <div style="display:flex;gap:12px;flex-wrap:wrap;font-size:12px;margin:8px 0;padding:8px 10px;background:#f8fafc;border-radius:8px;border:1px solid #e2e8f0">
          <span>版本：<b>${esc(v.version)}</b>${v.late_v1 ? ' <span class="badge badge-yellow">迟到修正</span>' : ""}${v.run_mode === "backfill" || v.is_backfill ? ' <span class="badge badge-gray">研究补算</span>' : ""}</span>
          <span>样本：${sim.sample_count ?? sim.matched_count ?? 0} 条（${sim.distinct_days || 0} 交易日 / 有效样本 ESS=${sim.ess ?? "--"}）</span>
          <span>特征完整度：${sim.feature_completeness_pct ?? "--"}%</span>
          <span>参考带：支撑 ${s.support_band ? `${s.support_band.low}~${s.support_band.high}` : "--"} ｜ 压力 ${s.resistance_band ? `${s.resistance_band.low}~${s.resistance_band.high}` : "--"}</span>
          <span>特征库：${esc(fsProgress)}</span>
        </div>
        ${activeBanner}
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:8px;margin-top:8px">${scHtml}</div>
      `;
    } else {
      dailyDetailHtml = `<div class="muted" style="font-size:12px;margin-top:6px">今日尚未生成 V0/V1/V2 全天推演（特征库：${esc(fsProgress)}）。</div>`;
    }

    box.innerHTML = `
      ${actions}
      ${noticeHtml}
      ${devHtml}
      <div class="forecast-chart-box">
        <div id="forecastHud" class="forecast-hud">移动鼠标查看任意节点预测价、实际价与误差</div>
        <canvas id="forecastCanvas" style="display:block;width:100%;height:290px"></canvas>
      </div>
      <div class="rolling-cards-grid">${rollCards}</div>
      ${sameCutoffHtml}
      ${dailyDetailHtml}
      <div class="muted" style="font-size:11.5px;margin-top:8px">
        ⚠️ 声明：实线为真实行情，虚线为历史相似统计或本地三模型波动研究参考路径，休市时段不会生成新的盘中实时预测；免费分钟采集存在队列容量上限，不消耗 AI API Token；新仓 T+1 锁定，硬止损绝不因模型预测反弹而放宽。
      </div>
    `;

    _drawForecastCanvas();
    renderVerifyAndLeaderboard();
  }

  return {
    load,
    generate,
    runRolling,
    refreshRollingReadonly,
    buildFeatureStore,
    exportMd,
    selectVer,
    selectHorizon,
    selectRollingModel,
    toggleCompareAll,
    setLeaderboardWindow,
    setLeaderboardScope,
    loadHistoryReview,
    setHistoryFilter,
    exportHistoryReview,
    redraw: _drawForecastCanvas,
  };
})();
window.trajectoryView = trajectoryView;
