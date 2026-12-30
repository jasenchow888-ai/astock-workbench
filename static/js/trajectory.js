/* v1.9.0 Trajectory, 3-Scenario Branching, 10-Node Verification & T+1 Gap Stress UI */
const trajectoryView = (() => {
  let _code = "";
  let _activeVer = "V0";
  let _data = null;

  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[m]));
  const el = (id) => document.getElementById(id);

  async function load(code) {
    if (!code) return;
    _code = code;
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
      render();
    } catch (e) {
      box.innerHTML = `<div class="muted">走势推演暂不可用：${esc(e.message)}</div>`;
    }
  }

  async function generate(version) {
    if (!_code) return;
    try {
      const r = await api(`/api/stocks/${_code}/trajectory/generate`, {
        method: "POST",
        body: { version },
      });
      _activeVer = version;
      toast(`已冻结不可变版本 ${version}`);
      await load(_code);
    } catch (e) {
      toast(e.message);
    }
  }

  async function exportMd() {
    if (!_code) return;
    try {
      const r = await api(`/api/stocks/${_code}/trajectory/export`);
      if (navigator.clipboard && r.markdown) {
        await navigator.clipboard.writeText(r.markdown);
        toast("已复制脱敏分析资料（Markdown），可直接粘贴给 GPT/Gemini");
      } else {
        toast("已生成脱敏分析资料");
      }
    } catch (e) {
      toast(e.message);
    }
  }

  function selectVer(v) {
    _activeVer = v;
    render();
  }

  function render() {
    const box = el("trajectoryBody");
    const title = el("trajectoryTitle");
    if (!box || !_data) return;
    const versions = _data.versions || {};
    const v = versions[_activeVer] || versions.V1 || versions.V0 || versions.V2 || null;

    // Push dashed trajectory overlay to chart (intraday mode renders dashed blue-purple curve + band)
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

    const actions = `
      <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px">
        ${verTabs}
        <button class="btn btn-sm" onclick="trajectoryView.generate('V0')">生成 V0 盘前</button>
        <button class="btn btn-sm" onclick="trajectoryView.generate('V1')">生成 V1 竞价修正</button>
        <button class="btn btn-sm" onclick="trajectoryView.generate('V2')">生成 V2 午盘修正</button>
        <button class="btn btn-sm" onclick="trajectoryView.exportMd()">复制脱敏资料(MD)</button>
      </div>`;

    if (title) {
      title.textContent = v
        ? `智能走势推演 · ${_data.code} · ${v.version} (${v.scenarios?.active || "待核"}) · 历史相似与十节点核验`
        : `智能走势推演 · ${_data.code} · 尚未生成今日 V0/V1/V2`;
    }

    let html = actions;
    if (!v) {
      html += `<div class="muted">点击「生成 V0 盘前」基于本地日线生成不可变盘前推演（历史相似样本分布 + 三套剧本 + 示意参考轨迹）。</div>`;
    } else {
      const sim = v.similarity || {};
      const pd = sim.price_distribution || {};
      const op = sim.open_probabilities;
      const st = v.structure || {};
      const sc = v.scenarios || {};
      const score = v.research_score;

      html += `<div class="muted" style="font-size:12px;margin-bottom:6px">
        配置 <code>${esc(v.config_version)}</code> · ${esc(v.trajectory_note || "")}
      </div>`;

      if (sim.credibility_note) {
        html += `<div style="font-size:12px;padding:6px 8px;border-radius:6px;background:#f8fafc;border:1px solid #e2e8f0;margin-bottom:6px">
          <b>相似样本：</b>${esc(sim.credibility_note)}
          ${op ? `<br><b>次日开盘统计（未校准）：</b>高开 ${(op.up * 100).toFixed(1)}% ｜ 平开 ${(op.flat * 100).toFixed(1)}% ｜ 低开 ${(op.down * 100).toFixed(1)}%` : ""}
          ${score ? `<br><b>条件匹配评分（非概率）：</b>${score.score} / 100` : ""}
        </div>`;
      }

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
          <br><b>当前剧本：</b>${esc(sc.active)} — ${esc(sc.active_reason)}
        </div>`;
      }

      // 10-node verification table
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
          const stTxt = ck.excluded_known
            ? "已知排除"
            : ck.in_interval
            ? (ck.hit_05pct ? "区间+0.5%命中" : "区间命中")
            : "偏离区间";
          return `<tr><td>${pt.time}</td><td>${ck.pred_price.toFixed(2)}</td><td>${ck.lower_bound.toFixed(2)}~${ck.upper_bound.toFixed(2)}</td><td>${ck.actual_price.toFixed(2)}</td><td>${ck.error >= 0 ? "+" : ""}${ck.error.toFixed(2)} (${ck.rel_error_pct.toFixed(2)}%)</td><td>${stTxt}</td></tr>`;
        })
        .join("");

      html += `<div class="table-wrap" style="margin-bottom:6px"><table><thead><tr><th>节点</th><th>参考预测</th><th>P10~P90区间</th><th>实际价</th><th>误差</th><th>核验状态</th></tr></thead><tbody>${rowsHtml}</tbody></table></div>`;
    }

    const acc = _data.accuracy || {};
    if (acc.count) {
      html += `<div class="muted" style="font-size:12px;margin-bottom:6px">
        <b>基准对照（${acc.count} 节点）：</b>MAE ${acc.mae} vs 朴素基准 ${acc.baseline_mae} ｜ Skill ${acc.skill ?? "--"} ｜ 区间覆盖 ${acc.coverage_pct}% ｜ IntervalScore ${acc.interval_score}
      </div>`;
    }

    const stress = _data.gap_stress_100 || [];
    if (stress.length) {
      html += `<div class="muted" style="font-size:11px">
        <b>T+1 隔夜跳空压力试算（按 100 股）：</b>${stress.map((s) => `${s.scenario} → ${s.price}元 (约亏 ${s.net_loss}元)`).join(" ｜ ")}
      </div>`;
    }

    box.innerHTML = html;
  }

  return { load, generate, selectVer, exportMd };
})();
window.trajectoryView = trajectoryView;
