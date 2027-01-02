const workbenchLog = (() => {
  let latest, serial = 0, page = 0;
  const node = (id) => document.getElementById(id);
  const jobs = {
    holding: "持仓", star: "星标", dynamic: "动态发现", app: "工作台",
    network: "网络", notification: "手机", domestic: "行情", scanner: "筛选",
    report: "复盘", forecast: "次日预判", email: "邮件", dingtalk: "钉钉", feishu: "飞书",
  };
  const fmtVal = (v, fallback = "待初始化") => (v === null || v === undefined || v === "" || Number.isNaN(v) ? fallback : String(v));
  const fmtInt = (v, fallback = "待获取") => (Number.isFinite(Number(v)) && v !== null && v !== "" ? String(Number(v)) : fallback);

  function _diagBadge(st) {
    if (st === "ok") return '<span class="badge badge-green">正常</span>';
    if (st === "market_closed") return '<span class="badge badge-gray">正常休市</span>';
    if (st === "degraded") return '<span class="badge badge-yellow">降级/重试</span>';
    if (st === "error") return '<span class="badge badge-red">异常</span>';
    return '<span class="badge badge-gray">待初始化</span>';
  }

  function _renderMilestoneBar(ms) {
    const pct = Math.max(0, Math.min(100, Number(ms.pct || 0)));
    const barColor = ms.reached ? "#16a34a" : "#2563eb";
    return `<div style="margin-bottom:6px">
      <div style="display:flex;justify-content:space-between;font-size:11.5px;gap:8px">
        <span><b>${esc(ms.title)}</b> <span class="muted">(${esc(ms.description || "")})</span></span>
        <span class="num"><b>${ms.current}/${ms.target}</b> ${esc(ms.unit || "")} (${pct.toFixed(1)}%) ${ms.reached ? "✅" : ""}</span>
      </div>
      <div style="height:6px;background:#e2e8f0;border-radius:999px;overflow:hidden;margin-top:3px">
        <div style="width:${pct}%;height:100%;background:${barColor}"></div>
      </div>
    </div>`;
  }

  function renderForecastDashboard(fd) {
    const box = node("opsForecastDashboard");
    if (!box) return;
    if (!fd) {
      box.innerHTML = '<div class="muted">后台预测仪表盘暂不可用，请点击「刷新预测仪表盘」重试。</div>';
      return;
    }
    const q = fd.queue_status || {};
    const cap = Number.isFinite(Number(q.capacity)) && Number(q.capacity) > 0 ? Number(q.capacity) : 25;
    const actCodes = Array.isArray(q.active_codes) ? q.active_codes : [];
    const queCodes = Array.isArray(q.queued_codes) ? q.queued_codes : [];
    const qReasons = q.queue_reasons || {};
    const pc = fd.pool_counts || {};
    const lc = fd.last_cycle_counts || {};
    const tc = fd.today_cumulative || {};
    const rt = fd.runtime_env || {};
    const qd = fd.quote_diagnostics || {};
    const fw = fd.forward_2027 || {};
    const mp = fd.minute_archive_progress || {};

    const modelEntries = Object.values(rt.models || {});
    const modelChips = modelEntries.map((m) =>
      `<span class="badge ${m.active ? "badge-green" : "badge-red"}" title="${esc(m.reason || "")}">${esc(m.short_name || m.model_name)}: ${m.active ? "已激活" : "未激活"}</span>`
    ).join(" ");
    const inactiveReasons = Array.from(new Set(modelEntries.filter((m) => !m.active && m.reason).map((m) => String(m.reason))));

    const activeListHtml = actCodes.length
      ? actCodes.map((c) => `<span class="badge badge-blue num">${esc(c)}</span>`).join(" ")
      : '<span class="muted">当前无活跃采集标的（休市或池为空）</span>';
    const queuedListHtml = queCodes.length
      ? queCodes.slice(0, 20).map((c) => `<span class="badge badge-yellow num" style="white-space:normal;word-break:break-word" title="${esc(qReasons[c] || "达到免费分钟采集容量上限排队")}">${esc(c)}${qReasons[c] ? "·" + esc(qReasons[c]) : ""}</span>`).join(" ")
      : '<span class="muted">无排队</span>';

    const diagRow = (d) => {
      if (!d) return "";
      return `<div style="border:1px solid #e2e8f0;border-radius:8px;padding:7px 9px;background:#fafcff;font-size:11.5px;min-width:0;word-break:break-word">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap">
          <b>${esc(d.label || d.scope)}</b>
          ${_diagBadge(d.status)}
        </div>
        <div class="muted" style="margin-top:3px">源：${esc(d.source || "--")} · 最近成功：${esc(d.last_success_time || "待获取")}</div>
        <div style="margin-top:2px">${esc(d.summary || "待初始化")}${d.last_error_code ? ` <span style="color:#b91c1c">(${esc(d.last_error_code)} · ${esc(d.retry_status || "")})</span>` : ""}</div>
      </div>`;
    };

    box.innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:8px;margin-bottom:10px;font-size:12px">
        <div style="border:1px solid #e2e8f0;border-radius:8px;padding:8px 10px;background:#f8fafc;min-width:0;word-break:break-word">
          <div class="muted">后台线程与启动时间</div>
          <div><b>${fd.thread_alive ? "运行中" : "未运行"}</b>（状态：${esc(fd.state_label || "待机")} · 轮次 ${fd.cycles ?? 0}）</div>
          <div class="muted" style="font-size:11px;margin-top:2px">启动：${esc(fd.started_at || "待初始化")} · 下次调度：${esc(fd.next_run_at || "待命")}</div>
          ${fd.last_error ? `<div style="color:#b91c1c;font-size:11px;margin-top:2px">最近异常(${esc(fd.last_error_at || "")})：${esc(fd.last_error)}</div>` : ""}
        </div>
        <div style="border:1px solid #e2e8f0;border-radius:8px;padding:8px 10px;background:#f8fafc;min-width:0">
          <div class="muted">最近有效行情 / 预测 / 核验时间</div>
          <div class="num" style="font-size:11.5px">行情：<b>${esc(fd.last_valid_quote_time || "待获取")}</b></div>
          <div class="num" style="font-size:11.5px">预测：<b>${esc(fd.last_forecast_time || "待生成")}</b></div>
          <div class="num" style="font-size:11.5px">核验：<b>${esc(fd.last_verify_time || "待到期")}</b></div>
        </div>
        <div style="border:1px solid #e2e8f0;border-radius:8px;padding:8px 10px;background:#f8fafc;min-width:0">
          <div class="muted">跟踪标的池数量</div>
          <div class="num">持仓 <b>${fmtInt(pc.holdings, "0")}</b> · 星标 <b>${fmtInt(pc.stars, "0")}</b> · 动态候选 <b>${fmtInt(pc.dynamic, "0")}</b> · 临时查看 <b>${fmtInt(pc.active_view, "0")}</b></div>
          <div class="muted" style="font-size:11px;margin-top:2px">分钟队列容量：<b>${actCodes.length}/${cap}</b>（排队 ${queCodes.length} 只 · 研究候选 ${fmtInt(pc.research_candidates, "0")} 只）</div>
        </div>
        <div style="border:1px solid #e2e8f0;border-radius:8px;padding:8px 10px;background:#f8fafc;min-width:0">
          <div class="muted">最近一轮 · 今日(${esc(tc.date || "--")}) · 2027累计（严格去重）</div>
          <div class="num" style="font-size:11.5px">最近一轮：新冻 <b>+${lc.new_frozen ?? 0}</b> · 回读 <b>${lc.reused_frozen ?? 0}</b> · 核验 <b>${lc.verified ?? 0}</b> · 滚动+${lc.rolling_generated ?? 0}</div>
          <div class="num" style="font-size:11.5px">今日：新冻 <b>${tc.new_frozen_today ?? 0}</b> · 应到 <b>${tc.due_today ?? tc.matured_today ?? 0}</b>（已过点 <b>${tc.matured_as_of_now_today ?? 0}</b>）· 核验 <b>${tc.verified_today ?? 0}</b> · 排除 <b>${tc.excluded_today ?? 0}</b></div>
          <div class="num muted" style="font-size:11px">2027累计：到期 <b>${tc.cumulative_matured_2027 ?? 0}</b> · 已核 <b>${tc.cumulative_verified_2027 ?? 0}</b> · 待重试 <b>${tc.missing_retry_total ?? 0}</b></div>
        </div>
      </div>

      <div style="border:1px solid #e2e8f0;border-radius:8px;padding:8px 10px;background:#ffffff;margin-bottom:10px;font-size:12px;min-width:0;word-break:break-word">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:4px">
          <b>运行环境与四模型激活状态</b>
          <span class="badge ${rt.all_4_models_active ? "badge-green" : "badge-yellow"}">${esc(rt.quant_env_status || "待检测")} · ${rt.models_active_count ?? 0}/${rt.models_total_count ?? 4}</span>
        </div>
        <div class="muted" style="font-size:11.5px;margin-bottom:5px;word-break:break-all">Python <b>${esc(rt.python_version || "--")}</b> · 路径：<code style="word-break:break-all">${esc(rt.python_executable || "--")}</code></div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">${modelChips || '<span class="muted">模型状态待检</span>'}</div>
        ${inactiveReasons.length ? `<div style="margin-top:6px;padding:5px 8px;border-radius:6px;background:#fef2f2;color:#b91c1c;font-size:11.5px;line-height:1.45;word-break:break-word">未激活原因：${esc(inactiveReasons.join("；"))}</div>` : ""}
      </div>

      <div style="margin-bottom:10px">
        <div style="font-weight:700;font-size:12.5px;margin-bottom:5px">行情通道独立诊断（指数行情正常绝不掩盖个股或分钟异常）</div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:8px">
          ${diagRow(qd.index)}
          ${diagRow(qd.stock)}
          ${diagRow(qd.m1)}
        </div>
      </div>

      <div style="border:1px solid #e2e8f0;border-radius:8px;padding:8px 10px;background:#ffffff;margin-bottom:10px;font-size:12px;word-break:break-word">
        <div style="margin-bottom:4px;display:flex;gap:5px;flex-wrap:wrap;align-items:center"><b>分钟行情采集名单</b>（活跃 ${actCodes.length}/${cap}）：${activeListHtml}</div>
        <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center"><b>排队等待名单及原因</b>（排队 ${queCodes.length}）：${queuedListHtml}</div>
      </div>

      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px;margin-bottom:8px">
        <div style="border:1px solid #e2e8f0;border-radius:8px;padding:9px 10px;background:#ffffff;min-width:0">
          <div style="font-weight:700;font-size:12.5px;margin-bottom:6px">2027 真实前向验证里程碑（按模型×周期×特征独立分组）</div>
          ${(fw.milestones || []).map(_renderMilestoneBar).join("")}
          ${(fw.interval_quality_monitor?.degradation_alerts || []).length ? `<div style="margin:5px 0;padding:5px 7px;border-radius:6px;background:#fff7ed;border:1px solid #fdba74;color:#9a3412;font-size:11px">⚠️ 区间/模型退化研究提示（不自动重训）：${esc((fw.interval_quality_monitor.degradation_alerts || []).map((a) => `${a.group}:${a.reason}`).join("；"))}</div>` : ""}
          <div class="muted" style="font-size:11px;word-break:break-word">${esc(fw.note || "")}</div>
        </div>
        <div style="border:1px solid #e2e8f0;border-radius:8px;padding:9px 10px;background:#ffffff;min-width:0">
          <div style="font-weight:700;font-size:12.5px;margin-bottom:6px">真实分钟数据库积累进度（多股覆盖与协议完整率）</div>
          ${(mp.milestones || []).map(_renderMilestoneBar).join("")}
          ${mp.single_stock_warning ? `<div style="margin:4px 0;padding:4px 7px;border-radius:6px;background:#fef3c7;color:#92400e;font-size:11px">⚠️ 当前尚无满足事前目标池(≥3只且覆盖率≥80%)的多股完整日（完整覆盖 ${mp.complete_stock_coverage ?? 0} 只），单股完整日仅计入该股个人归档。</div>` : ""}
          <div class="muted" style="font-size:11px;word-break:break-word">协议有效日 <b>${mp.protocol_valid_trading_days ?? 0}</b> 天（探索 ${mp.exploration_valid_days ?? 0}/30 · 留出 ${mp.holdout_valid_days ?? 0}/50，严格不重叠）· 单股完整日 ${mp.single_stock_complete_days ?? 0} 天 · 缺事前目标池 ${mp.missing_target_pool_days ?? 0} 天 · 排除非法分钟 ${mp.excluded_invalid_minute_rows ?? 0} 条 · 样本完整率 <b>${mp.sample_completeness_rate_pct != null ? mp.sample_completeness_rate_pct + "%" : "--"}</b>（最新 ${esc(mp.latest_minute_date || "暂无")}）</div>
        </div>
      </div>

      <div class="muted" style="font-size:11.5px;padding:6px 9px;border-radius:6px;background:#f8fafc;border:1px dashed #cbd5e1">
        💡 <b>后台运行说明</b>：浏览器关闭后，只要黑色后台服务窗口保持运行、电脑不休眠且网络正常，后台会自动完成预测冻结、分钟归档与到期核验；休市期间不会产生新的盘中实时预测；免费分钟接口存在容量上限，超限标的自动排队。
      </div>
    `;
  }

  function show(data) {
    latest = data;
    if (state.page !== "operations") return;
    const m = data.monitor_state || {}, d = data.discovery || {}, s = data.market || {};
    const status = !m.thread_alive ? "未运行" : m.holding_protection_degraded ? "报价失联或不完整" : m.holding_count ? ("最近有效 " + (m.last_valid_at || "待获取")) : "无巡检样本";
    const sch = data.scheduler || {};
    const q = sch.queue_status || {};
    const a = sch.last_actions;
    const nq = m.notification_queue;
    const rp = d.v1_research_pool;
    const qCap = Number.isFinite(Number(q.capacity)) && Number(q.capacity) > 0 ? Number(q.capacity) : null;
    const qAct = Array.isArray(q.active_codes) ? q.active_codes.length : (Number.isFinite(Number(q.active_count)) ? Number(q.active_count) : 0);
    const qText = qCap
      ? `活跃 ${qAct}/${qCap} · 排队 ${fmtInt(q.queued_count, "0")} · 研究待采 ${fmtInt(q.research_waiting_count, "0")}${q.initialized === false ? "（待首轮初始化）" : ""}`
      : "待初始化";
    const starText = (m.thread_alive ? "运行中" : "未运行") + " · " + (Number.isFinite(Number(m.star_count)) ? `${Number(m.star_count)} 只` : "待获取");
    const qd = data.quote_diagnostics || {};
    const rt = data.runtime_env || {};
    const tiles = [
      ["预测任务状态", `${sch.state_label || "待命"} · 最近成功 ${sch.last_success_at || "未运行"} · 待核 ${sch.pending_count ?? 0} / 已核 ${sch.verified_count ?? 0} · 下次 ${sch.next_run_at || "待命"}${sch.last_error ? " · 异常:" + sch.last_error : ""}`],
      ["分钟与滚动预测", a && Object.keys(a).length ? `归档 ${a.m1_archived ?? 0} · 滚动(1~60m)+${a.rolling_generated ?? 0}/核${a.rolling_verified ?? 0} · 日线新冻+${a.daily_model_new_frozen ?? 0} / 回读${a.daily_model_reused_frozen ?? 0} / 核${a.daily_model_verified ?? 0} · 过期拒${a.daily_model_expired_rejected ?? 0} / 旧数据${a.daily_model_stale_data ?? 0} / 写错${a.daily_model_write_failed ?? 0}` : "待首轮运行"],
      ["分钟采集队列", qText],
      ["本地后端与环境", `${data.server_time} · v${data.version} · Py ${rt.python_version || "--"} · 四模型 ${rt.models_active_count ?? 0}/${rt.models_total_count ?? 4}`],
      ["上证指数行情", (s.freshness_label || qd.index?.summary || "待获取") + " " + (s.quote_time || s.date || "")],
      ["个股实时行情", qd.stock ? `${qd.stock.summary || "待初始化"}` : "待初始化"],
      ["持仓巡检", status + " · 下次 " + (m.next_at || "待命")],
      ["星标观察", starText],
      ["动态发现", d.auto_health_message || "待命"],
      ["五日低点轮转池", rp ? `${rp.status || "待命"} · 有效筛查 ${rp.scanned_this_round ?? 0}/${rp.pool_total ?? 0} · 覆盖 ${rp.cumulative_coverage_pct ?? 0}% · 候选 ${rp.candidate_count ?? 0} · 待分钟 ${rp.waiting_minute_count ?? 0} · 队列 ${rp.minute_queue_active ?? 0}/${rp.minute_queue_capacity ?? 25}${rp.last_error ? " · 异常:" + rp.last_error : ""}` : "未启动"],
      ["行情覆盖", d.reachable_count ? `${d.valid_count}/${d.reachable_count} · ${d.coverage_pct}% · ${d.last_duration_sec}s` : "未运行或待命"],
      ["手机推送与队列", (d.external_channels_configured?.join("、") || "未配置") + " · 动态" + (d.push_live_enabled ? "正式" : "仅观察") + (nq?.degraded ? ` · 队列异常(待恢复${nq.recovery_pending})` : " · 队列正常") + " · 实收待核"],
      ["桌面提醒", window.Notification?.permission === "granted" ? "已授权 · 需页面在线" : "未授权或不支持"],
      ["16:30 复盘", data.report?.label || "未开启"],
    ];
    node("runtimeTiles").innerHTML = tiles.map(([k, v]) => `<div><small>${esc(k)}</small><br>${esc(v)}</div>`).join("");
  }

  async function refreshDashboardOnly() {
    try {
      const fd = await api("/api/operations/forecast-dashboard");
      renderForecastDashboard(fd);
    } catch (e) {
      const box = node("opsForecastDashboard");
      if (box) box.innerHTML = `<div class="muted">刷新预测仪表盘失败：${esc(e.message)}</div>`;
    }
  }

  function _renderEventCell(e, labels) {
    const lbl = labels[e.reason] || e.reason;
    const det = e.detail && typeof e.detail === "object" && Object.keys(e.detail).length ? e.detail : null;
    if (!det) return esc(lbl);
    const parts = [];
    if (det.source) parts.push(`行情源：${det.source}`);
    if (det.route) parts.push(`通路：${det.route}`);
    if (det.http_status) parts.push(`HTTP：${det.http_status}`);
    if (det.request_time) parts.push(`请求时间：${det.request_time}`);
    if (det.last_success_time) parts.push(`最近成功：${det.last_success_time}`);
    if (det.retry_status) parts.push(`重试状态：${det.retry_status}`);
    if (det.summary) parts.push(`说明：${det.summary}`);
    return `<details style="margin:0"><summary style="cursor:pointer">${esc(lbl)}</summary><div class="muted" style="font-size:11px;margin-top:3px;line-height:1.5">${esc(parts.join(" ｜ "))}</div></details>`;
  }

  async function load(next = 0) {
    const id = ++serial;
    page = Math.max(0, next);
    const day = node("logDate").value;
    const params = new URLSearchParams({
      day, page, source: node("logSource").value, symbol: node("logSymbol").value.trim(),
      severity: node("logLevel").value, reason: node("logEvent").value,
    });
    try {
      const r = await api("/api/operations?" + params);
      if (id !== serial) return;
      node("logDate").value = r.day;
      node("downloadResearch").href = "/api/reports/daily/export?day=" + r.day;
      node("downloadDiagnostics").href = "/api/diagnostics?day=" + r.day;
      if (r.forecast_dashboard) renderForecastDashboard(r.forecast_dashboard);
      const s = r.summary, c = s.coverage, f = c.funnel;
      const labels = r.labels;
      if (node("logEvent").options.length === 1) Object.entries(labels).forEach(([k, v]) => node("logEvent").add(new Option(v, k)));
      const reasons = Object.entries(c.reason_counts).map(([k, n]) => esc(labels[k] || k) + " " + n + " 轮").join(" · ");
      const duration = (n) => Math.round(n / 60);
      const prevMissOpen = !!node("opsMissingDetails")?.open;
      node("dailyExplanation").innerHTML = `<strong>${esc(s.rounds.scan_vs_hit_diagnosis)}</strong>
        <p>有效 ${duration(c.effective_seconds)} / 应监控 ${duration(c.expected_seconds)} 分钟 · 自动 ${s.rounds.auto_rounds} 轮 · 手动 ${s.rounds.manual_rounds} 轮 · 可评估 ${duration(c.evaluated_seconds)} 分钟</p>
        <p>形态 ${c.distinct.stage1 ?? "待获取"} 只 → 企稳 ${c.distinct.stabilized ?? "待获取"} 只 → 终审通过 ${c.distinct.passed ?? "待获取"} 只 · 二阶段核验 ${f.stage2_checked ?? "待获取"} 次</p>
        <p>${reasons} · 未执行的后续条件待核</p>
        <p>首因 ${Object.entries(c.first_block || {}).map(([k, n]) => esc(labels[k] || k) + " " + n).join(" · ") || "无"} · 已知拦截 ${Object.entries(c.all_known_blocks || {}).map(([k, n]) => esc(labels[k] || k) + " " + n).join(" · ") || "无"}</p>
        <p>暂停 ${duration(c.paused_seconds || 0)} 分钟 · 未运行 ${duration(c.not_running_seconds || 0)} 分钟 · 按来源 ${Object.entries(c.funnel_by_source || {}).map(([k, v]) => esc(k) + " " + Object.values(v).reduce((a, b) => a + b, 0)).join(" · ") || "无"}</p>
        <p>拟推 ${s.delivery_summary.shadow_ready} · 平台接受 ${s.delivery_summary.platform_accepted} · 失败 ${s.delivery_summary.failed} · 结果未知 ${s.delivery_summary.unknown} · 手机实收待确认</p>
        <details id="opsMissingDetails" ${prevMissOpen ? "open" : ""}><summary>缺失与异常时段 · 日志写入丢弃 ${r.lost} 条</summary>${c.missing.map((x) => esc(x.join(" "))).join("<br>") || "无记录"}</details>`;
      node("logRows").innerHTML = r.events.map((e) => `<tr><td>${esc(e.ts)}</td><td>${e.source === "auto" ? "系统" : "手动"}</td><td>${esc(jobs[e.job] || e.job)}</td><td>${esc(e.symbol)}</td><td class="${e.severity === "error" ? "up" : ""}">${_renderEventCell(e, labels)}</td><td>${e.duration ?? "—"}</td></tr>`).join("") || '<tr><td colspan="6">此范围未采集到事件</td></tr>';
      node("logNext").disabled = r.events.length < 50;
      const v = await api("/api/reports/daily?day=" + r.day);
      if (v.day === node("logDate").value) {
        const b = v.body;
        node("digest").textContent = b ? [b.summary, "未有效观察 " + b.unobserved_seconds + " 秒 · 当日实盘成交记录 " + b.executions + " 笔", ...(b.plan_diffs || []).map((x) => (x.code || "") + " · " + x.kind), ...b.positions.map((x) => x.code + " · 锁定 " + x.locked + " 股 · 周期收盘估计 " + (x.pnl ?? "待核") + " · 批次保护 " + x.hard.join(" / ")), b.next, "报告通道 " + (Object.entries(v.channels).map((x) => x.join(" ")).join(" / ") || "未发送")].join("\n") : "没有当日报告，需交易日 16:30 后运行后台。";
      }
      node("logPrevious").disabled = !page;
    } catch (e) { toast(e.message); }
  }

  function open() {
    if (latest) show(latest);
    node("checkBackend").onclick = async () => {
      try { const h = await api("/api/healthz", { signal: AbortSignal.timeout(4000) }); node("backendDetail").textContent = "本地心跳 " + h.heartbeat + " · " + (h.ready ? "账本就绪" : "待核对"); }
      catch { node("backendDetail").textContent = "本地探活失败，检查服务窗口与 127.0.0.1 代理绕过规则"; }
    };
    const btnDash = node("btnRefreshOpsDashboard");
    if (btnDash) btnDash.onclick = () => refreshDashboardOnly();
    node("pushDigest").checked = !!state.settings?.schedule?.report_push;
    node("pushDigest").onchange = async (e) => {
      if (e.target.checked && !confirm("允许在交易日向已启用的通道外发收盘汇总？")) { e.target.checked = false; return; }
      try { const r = await api("/api/settings", { method: "PUT", body: { schedule: { report_push: e.target.checked } } }); state.settings = r.settings; toast("复盘开关已保存"); }
      catch (err) { e.target.checked = !e.target.checked; toast(err.message); }
    };
    node("observeRed").checked = !!state.settings?.schedule?.watch_red;
    node("observeRed").onchange = async (e) => {
      try { const r = await api("/api/settings", { method: "PUT", body: { schedule: { watch_red: e.target.checked } } }); state.settings = r.settings; toast("星标观察设置已保存"); }
      catch (err) { e.target.checked = !e.target.checked; toast(err.message); }
    };
    node("logRefresh").onclick = () => load();
    node("logDate").onchange = () => load();
    node("logNext").onclick = () => load(page + 1);
    node("logPrevious").onclick = () => load(page - 1);
    load();
  }
  return { open, show, refreshDashboardOnly };
})();
