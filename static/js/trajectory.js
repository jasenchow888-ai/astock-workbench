/* v1.9.3 Trajectory, 3-Scenario 5-Stage Confirmation, Live Build Progress, Inline Feedback & Clipboard Fallback UI */
const trajectoryView = (() => {
  let _code = "";
  let _activeVer = "V0";
  let _data = null;
  let _busy = false;
  let _notice = "";
  let _noticeKind = "info"; // info | ok | warn
  let _pollTimer = null;

  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[m]));
  const el = (id) => document.getElementById(id);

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
        const fs = cfg.feature_store || {};
        if (_data) _data.feature_store = fs;
        if (fs.running) {
          const prog = fs.total_stocks ? `${fs.stocks_processed || 0}/${fs.total_stocks} 股` : (fs.phase || "处理中...");
          _setNotice(`⏳ 正在后台构建全市场特征库：${fs.phase || "计算中"}（${prog}，已写入 ${fs.rows_inserted || 0} 条）`, "info");
        } else {
          _stopPoll();
          if (fs.last_error) {
            _setNotice(`⚠️ 特征库构建异常：${fs.last_error}`, "warn");
          } else {
            _setNotice(`✅ 全市场特征库已就绪：共 ${fs.stocks || 0} 只股票 / ${fs.total_rows || 0} 条样本`, "ok");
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
    if (changed) _notice = "";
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
      if (r.feature_store && r.feature_store.running) {
        _ensureBuildPoll();
      }
      render();
    } catch (e) {
      box.innerHTML = `<div class="muted">走势推演暂不可用：${esc(e.message)}</div>`;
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
    render();
  }

  function _stageLabel(stage) {
    const map = {
      APPROACHING: "接近条件",
      PRELIMINARY: "条件初步满足",
      WAITING_CONFIRM: "等待连续确认",
      CONFIRMED: "条件正式满足",
      VOIDED: "机会作废",
    };
    return map[stage] || stage || "观察中";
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
        const act = k === _activeVer && has ? "btn-primary" : "";
        return `<button class="btn btn-sm ${act}" ${has ? `onclick="trajectoryView.selectVer('${k}')"` : "disabled"}>${k}${has ? " ✓" : ""}</button>`;
      })
      .join(" ");

    const dis = _busy ? "disabled" : "";
    const fsRunning = !!(_data.feature_store && _data.feature_store.running);
    const actions = `
      <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:6px">
        ${verTabs}
        <button class="btn btn-sm" ${dis} onclick="trajectoryView.generate('V0', false)" title="仅限交易日 09:25 前冻结正式盘前预测">生成 V0 盘前</button>
        <button class="btn btn-sm" ${dis} onclick="trajectoryView.generate('V1', false)" title="仅限交易日 09:25-15:00 有真实开盘价后生成">生成 V1 竞价修正</button>
        <button class="btn btn-sm" ${dis} onclick="trajectoryView.generate('V2', false)" title="仅限交易日 11:30-15:00 午盘后生成">生成 V2 午盘修正</button>
        <button class="btn btn-sm" ${dis} onclick="trajectoryView.generate('V0', true)" title="盘后或非盘前仅供研究回看，不计入正式成绩">研究补算 V0</button>
        <button class="btn btn-sm" ${fsRunning ? "disabled" : ""} onclick="trajectoryView.buildFeatureStore()">${fsRunning ? "特征库构建中..." : "构建/更新全市场特征库"}</button>
        <button class="btn btn-sm" onclick="trajectoryView.exportMd()">复制脱敏资料(MD)</button>
      </div>`;

    let noticeHtml = "";
    if (_notice) {
      const bg = _noticeKind === "warn" ? "#fff7ed" : _noticeKind === "ok" ? "#f0fdf4" : "#eff6ff";
      const bd = _noticeKind === "warn" ? "#fdba74" : _noticeKind === "ok" ? "#86efac" : "#93c5fd";
      const fg = _noticeKind === "warn" ? "#9a3412" : _noticeKind === "ok" ? "#166534" : "#1e40af";
      noticeHtml = `<div style="font-size:12px;padding:6px 8px;border-radius:6px;background:${bg};border:1px solid ${bd};color:${fg};margin-bottom:6px">${esc(_notice)}</div>`;
    }

    if (title) {
      title.textContent = v
        ? `智能走势推演 · ${_data.code} · ${v.version} (${v.scenarios?.active || "待核"} / ${_stageLabel(v.scenarios?.confirmation_stage)}) · 研究观察模式`
        : `智能走势推演 · ${_data.code} · 研究观察模式（不具自动入场推送权限）`;
    }

    let html = actions + noticeHtml;
    if (!v) {
      html += `<div class="muted">后台调度器将在收盘后自动生成次日盘前草案并在开盘前冻结 V0；您也可点击上方按钮手动触发（09:25 后请点「生成 V1 竞价修正」或「研究补算 V0」）。</div>`;
    } else {
      const sim = v.similarity || {};
      const pd = sim.price_distribution || {};
      const op = sim.open_probabilities;
      const st = v.structure || {};
      const sc = v.scenarios || {};
      const score = v.research_score;
      const bandLabel = v.band_label || "模拟参考通道（基于日线分位数扩张，非已验证每分钟80%预测区间）";
      const activeGroups = (sim.active_feature_groups || []).join("、") || "无";
      const missingGroups = (sim.missing_feature_groups || []).join("、");
      const compPct = sim.feature_completeness_pct ?? 100;

      const lateTag = v.late_v1 ? " ｜ <b style='color:#b45309'>迟到修正（开盘后生成）</b>" : "";
      html += `<div class="muted" style="font-size:12px;margin-bottom:6px">
        配置 <code>${esc(v.config_version)}</code> ｜ 模式：<b>${v.run_mode === "backfill" ? "研究补算（不计正式成绩）" : "正式观察"}</b>${lateTag} ｜ ${esc(bandLabel)}
      </div>`;

      const poolDays = sim.pool_distinct_days ? `（候选库覆盖 ${sim.pool_distinct_days} 个历史交易日 / 同股最多 ${sim.max_same_code_count ?? "-"} 次）` : "";
      html += `<div style="font-size:12px;padding:6px 8px;border-radius:6px;background:#f8fafc;border:1px solid #e2e8f0;margin-bottom:6px">
        <b>相似样本：</b>${esc(sim.credibility_note || "暂无")}${poolDays}
        <br><b>特征完整度：</b>${compPct}%（已启用：${esc(activeGroups)}${missingGroups ? ` ｜ 缺失降权：${esc(missingGroups)}` : ""}）
        ${op ? `<br><b>次日开盘统计（未校准）：</b>高开 ${(op.up * 100).toFixed(1)}% ｜ 平开 ${(op.flat * 100).toFixed(1)}% ｜ 低开 ${(op.down * 100).toFixed(1)}%` : ""}
        ${score ? `<br><b>条件匹配评分（非概率）：</b>${score.score} / 100` : ""}
      </div>`;

      if (pd.open && pd.close) {
        html += `<div style="display:grid;grid-template-columns:repeat(4,1fr);gap:6px;font-size:12px;margin-bottom:8px">
          <div style="background:#f8fafc;padding:6px;border-radius:6px"><b>开盘 P50</b><br>${pd.open.p50} <span class="muted">(${pd.open.p10}~${pd.open.p90})</span></div>
          <div style="background:#f8fafc;padding:6px;border-radius:6px"><b>最高 P50</b><br>${pd.high.p50} <span class="muted">(${pd.high.p10}~${pd.high.p90})</span></div>
          <div style="background:#f8fafc;padding:6px;border-radius:6px"><b>最低 P50</b><br>${pd.low.p50} <span class="muted">(${pd.low.p10}~${pd.low.p90})</span></div>
          <div style="background:#f8fafc;padding:6px;border-radius:6px"><b>收盘 P50</b><br>${pd.close.p50} <span class="muted">(${pd.close.p10}~${pd.close.p90})</span></div>
        </div>`;
      }

      if (st.support_band && st.resistance_band) {
        html += `<div style="font-size:12px;margin-bottom:6px">
          <b>三层结构：</b>支撑带 <b>${st.support_band.low}–${st.support_band.high}</b> ｜ 中枢 <b>${st.pivot}</b> ｜ 压力带 <b>${st.resistance_band.low}–${st.resistance_band.high}</b>
          <br><b>当前剧本：</b>${esc(sc.active)}（阶段：<b>${esc(_stageLabel(sc.confirmation_stage))}</b>）— ${esc(sc.active_reason)}
        </div>`;
      }

      const checksMap = {};
      for (const ck of _data.node_checks || []) {
        if (ck.version === v.version) checksMap[ck.node_time] = ck;
      }
      const rowsHtml = (v.trajectory || [])
        .map((pt) => {
          const ck = checksMap[pt.time];
          if (!ck) {
            return `<tr><td>${pt.time}</td><td>${pt.pred.toFixed(2)}</td><td>${pt.low.toFixed(2)}~${pt.high.toFixed(2)}</td><td>—</td><td>—</td><td class="muted">待核验</td></tr>`;
          }
          if (ck.status === "unverified") {
            return `<tr><td>${pt.time}</td><td>${ck.pred_price.toFixed(2)}</td><td>${ck.lower_bound.toFixed(2)}~${ck.upper_bound.toFixed(2)}</td><td>—</td><td>—</td><td class="muted">未核验（${esc(ck.unverified_reason || "行情无效")}）</td></tr>`;
          }
          const stTxt = ck.excluded_known || ck.status === "excluded"
            ? `已排除（${esc(ck.unverified_reason || "已知节点")}）`
            : ck.in_interval
            ? (ck.hit_05pct ? "通道+0.5%命中" : "参考通道命中")
            : "偏离通道";
          const actualStr = ck.actual_price > 0 ? ck.actual_price.toFixed(2) : "—";
          const errStr = ck.actual_price > 0 ? `${ck.error >= 0 ? "+" : ""}${ck.error.toFixed(2)} (${ck.rel_error_pct.toFixed(2)}%)` : "—";
          const srcTag = ck.backfilled_from_m1 ? " [M1补录]" : "";
          return `<tr><td>${pt.time}</td><td>${ck.pred_price.toFixed(2)}</td><td>${ck.lower_bound.toFixed(2)}~${ck.upper_bound.toFixed(2)}</td><td>${actualStr}</td><td>${errStr}</td><td>${stTxt}${srcTag}</td></tr>`;
        })
        .join("");

      html += `<div class="table-wrap" style="margin-bottom:6px"><table><thead><tr><th>节点</th><th>参考预测</th><th>参考通道(非80%区间)</th><th>实际价</th><th>误差</th><th>核验状态</th></tr></thead><tbody>${rowsHtml}</tbody></table></div>`;
    }

    const bd = _data.accuracy_breakdown || {};
    const dV0 = bd.daily_v0 || {};
    const nV0 = bd.illustrative_nodes_v0 || {};
    const nV1 = bd.illustrative_nodes_v1 || {};
    const nV2 = bd.illustrative_nodes_v2 || {};
    html += `<div class="muted" style="font-size:12px;margin-bottom:6px;line-height:1.5">
      <b>分类核验统计（严禁混算）：</b>
      日线 V0 样本 ${dV0.count || 0}${dV0.count ? `（收盘MAE ${dV0.close_mae ?? "--"} / 方向命中 ${dV0.dir_hit_pct ?? "--"}% / Brier ${dV0.brier_model ?? "--"} vs 基准 ${dV0.brier_baseline ?? "--"}）` : ""} ｜
      示意节点 V0(${nV0.count || 0}) / V1(${nV1.count || 0}) / V2(${nV2.count || 0}) ｜
      未核验 ${bd.unverified_node_count || 0} ｜ 真实分钟模型：暂未就绪
    </div>`;

    const ma = _data.minute_archive || {};
    const fs = _data.feature_store || {};
    html += `<div class="muted" style="font-size:11px;margin-bottom:4px">
      <b>本地量化底座：</b>特征库 ${fs.stocks || fs.symbols || 0} 股 / ${fs.total_rows || fs.rows || 0} 条样本${fs.running ? `（${esc(fs.phase || "构建中...")}）` : ""} ｜ 分钟归档 ${ma.trading_days || 0} 交易日 / ${ma.symbols || 0} 股 / 完整率 ${ma.avg_completeness_pct ?? 0}%（分钟模型训练就绪：${ma.ready_for_minute_knn ? "是" : "否"}）
    </div>`;

    const stress = _data.gap_stress_100 || [];
    if (stress.length) {
      html += `<div class="muted" style="font-size:11px">
        <b>T+1 隔夜跳空压力试算（按 100 股）：</b>${stress.map((s) => `${s.scenario} → ${s.price}元 (约亏 ${s.net_loss}元)`).join(" ｜ ")}
      </div>`;
    }

    box.innerHTML = html;
  }

  return { load, generate, selectVer, exportMd, buildFeatureStore };
})();
window.trajectoryView = trajectoryView;
