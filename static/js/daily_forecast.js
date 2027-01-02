/* v1.10.4.6 Standalone Strictly-ReadOnly 4-Model × 4-Target Daily Forecast Panel & Reusable Component */
const dailyForecastView = (() => {
  let _code = "";
  let _signalDate = "";
  let _includePreview = false;
  let _bandMode = "80"; // "none" | "80" | "90"
  let _bandModel = "gbr_l1";
  let _data = null;
  let _loading = false;
  let _reqSeq = 0;

  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[m]));
  const el = (id) => document.getElementById(id);
  const fmtP = (v) => (v == null || Number.isNaN(Number(v)) ? "--" : Number(v).toFixed(2));
  const fmtPct = (v) => {
    if (v == null || Number.isNaN(Number(v))) return "--";
    const n = Number(v);
    return `${n >= 0 ? "+" : ""}${n.toFixed(2)}%`;
  };

  function _statusBadgeClass(code) {
    if (code === "verified") return "badge-green";
    if (code === "frozen_pending") return "badge-blue";
    if (code === "research_preview") return "badge-yellow";
    if (code === "inactive" || code === "expired_or_late" || code === "missing_retry") return "badge-red";
    return "badge-gray";
  }

  async function load(code, opts = {}) {
    if (!code) return;
    const c6 = String(code).padStart(6, "0");
    const stockChanged = c6 !== _code;
    _code = c6;
    if (stockChanged) {
      _signalDate = "";
      _includePreview = false;
    }
    if (opts.signalDate !== undefined) _signalDate = String(opts.signalDate || "");
    if (opts.includePreview !== undefined) _includePreview = !!opts.includePreview;

    const seq = ++_reqSeq;
    _loading = true;
    const box = el("dailyForecastBody");
    if (box && stockChanged) {
      box.innerHTML = `<div class="muted" style="padding:10px 0">正在只读加载 ${esc(_code)} 未来 1～3 日四模型预测...</div>`;
    }
    try {
      const qs = new URLSearchParams();
      if (_includePreview) qs.set("include_preview", "true");
      if (_signalDate) qs.set("signal_date", _signalDate);
      const url = `/api/models/daily-forecast/${encodeURIComponent(_code)}${qs.toString() ? "?" + qs.toString() : ""}`;
      const res = await api(url);
      if (seq !== _reqSeq || _code !== c6) return;
      _data = res;
      _loading = false;
      render();
    } catch (e) {
      if (seq !== _reqSeq) return;
      _loading = false;
      if (box) {
        box.innerHTML = `<div class="muted" style="padding:10px 0">只读加载未来 1～3 日预测失败：${esc(e.message)}</div>`;
      }
    }
  }

  function setBandMode(mode) {
    _bandMode = ["none", "80", "90"].includes(mode) ? mode : "80";
    render();
  }

  function setBandModel(model) {
    _bandModel = model || "gbr_l1";
    render();
  }

  function selectSignalDate(d) {
    load(_code, { signalDate: d || "", includePreview: false });
  }

  function requestPreview() {
    if (!_code) return;
    load(_code, { signalDate: "", includePreview: true });
  }

  function refreshReadonly() {
    if (!_code) return;
    load(_code, { signalDate: _signalDate, includePreview: _includePreview });
  }

  function drawChart() {
    const canvas = el("daily4ChartCanvas");
    if (!canvas || !_data || !_data.models) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const cssW = Math.max(320, Math.floor(canvas.clientWidth || canvas.parentElement?.clientWidth || 720));
    const cssH = 260;
    canvas.width = cssW * dpr;
    canvas.height = cssH * dpr;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);

    const anchorPx = _data.meta?.anchor_price != null ? Number(_data.meta.anchor_price) : null;
    const hOrder = _data.horizon_order || ["T+1_open", "T+1_close", "T+2_close", "T+3_close"];
    const hMeta = _data.horizons || {};
    const models = _data.models || [];

    // Collect numeric Y bounds across anchor + all model points + selected band
    const yVals = [];
    if (anchorPx != null && anchorPx > 0) yVals.push(anchorPx);
    models.forEach((m) => {
      hOrder.forEach((h) => {
        const c = (m.horizons || {})[h];
        if (!c || c.pred_price == null) return;
        yVals.push(Number(c.pred_price));
        if (c.actual_price != null) yVals.push(Number(c.actual_price));
        if (_bandMode === "80" && m.model_name === _bandModel) {
          if (c.pred_low80 != null) yVals.push(Number(c.pred_low80));
          if (c.pred_high80 != null) yVals.push(Number(c.pred_high80));
        } else if (_bandMode === "90" && m.model_name === _bandModel) {
          if (c.pred_low90 != null) yVals.push(Number(c.pred_low90));
          if (c.pred_high90 != null) yVals.push(Number(c.pred_high90));
        }
      });
    });

    if (!yVals.length) {
      ctx.fillStyle = "#64748b";
      ctx.font = "13px system-ui, -apple-system, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("暂无可绘制的预测目标点（尚未冻结或缺少本地原始日线）", cssW / 2, cssH / 2);
      return;
    }

    let yMin = Math.min(...yVals);
    let yMax = Math.max(...yVals);
    const pad = Math.max((yMax - yMin) * 0.16, yMax * 0.008, 0.05);
    yMin -= pad;
    yMax += pad;

    const L = 58, R = 22, T = 26, B = 42;
    const W = cssW - L - R;
    const H = cssH - T - B;
    const xCols = [
      { key: "anchor", label: "原始收盘锚点", sub: _data.meta?.signal_date || "" },
      ...hOrder.map((h) => ({
        key: h,
        label: hMeta[h]?.short || h,
        sub: (hMeta[h]?.target_date || "").slice(5),
      })),
    ];
    const xAt = (idx) => L + (W * idx) / Math.max(1, xCols.length - 1);
    const yAt = (val) => T + ((yMax - val) / Math.max(1e-9, yMax - yMin)) * H;

    // Horizontal grid + Y labels
    ctx.strokeStyle = "#e2e8f0";
    ctx.lineWidth = 1;
    ctx.fillStyle = "#64748b";
    ctx.font = "11px ui-monospace, SFMono-Regular, Menlo, monospace";
    ctx.textAlign = "right";
    for (let i = 0; i <= 4; i++) {
      const val = yMin + ((yMax - yMin) * i) / 4;
      const py = yAt(val);
      ctx.beginPath();
      ctx.moveTo(L, py);
      ctx.lineTo(cssW - R, py);
      ctx.stroke();
      ctx.fillText(val.toFixed(2), L - 6, py + 4);
    }

    // Vertical column guides & X labels
    ctx.textAlign = "center";
    xCols.forEach((col, idx) => {
      const px = xAt(idx);
      ctx.strokeStyle = idx === 0 ? "#cbd5e1" : "#f1f5f9";
      ctx.beginPath();
      ctx.moveTo(px, T);
      ctx.lineTo(px, T + H);
      ctx.stroke();
      ctx.fillStyle = "#334155";
      ctx.font = "11.5px system-ui, -apple-system, sans-serif";
      ctx.fillText(col.label, px, T + H + 16);
      if (col.sub) {
        ctx.fillStyle = "#94a3b8";
        ctx.font = "10.5px ui-monospace, monospace";
        ctx.fillText(col.sub, px, T + H + 30);
      }
    });

    // Anchor reference horizontal dashed line
    if (anchorPx != null && anchorPx > 0) {
      const ay = yAt(anchorPx);
      ctx.save();
      ctx.strokeStyle = "#94a3b8";
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(L, ay);
      ctx.lineTo(cssW - R, ay);
      ctx.stroke();
      ctx.restore();
    }

    // Selected model 80% / 90% interval band polygon
    if (_bandMode !== "none") {
      const bm = models.find((m) => m.model_name === _bandModel);
      if (bm) {
        const hiPts = [];
        const loPts = [];
        if (anchorPx != null) {
          hiPts.push([xAt(0), yAt(anchorPx)]);
          loPts.push([xAt(0), yAt(anchorPx)]);
        }
        hOrder.forEach((h, i) => {
          const c = (bm.horizons || {})[h];
          const lo = _bandMode === "90" ? c?.pred_low90 : c?.pred_low80;
          const hi = _bandMode === "90" ? c?.pred_high90 : c?.pred_high80;
          if (lo != null && hi != null) {
            hiPts.push([xAt(i + 1), yAt(Number(hi))]);
            loPts.push([xAt(i + 1), yAt(Number(lo))]);
          }
        });
        if (hiPts.length >= 2) {
          ctx.save();
          ctx.fillStyle = "rgba(37, 99, 235, 0.11)";
          ctx.beginPath();
          hiPts.forEach(([x, y], idx) => (idx === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y)));
          for (let j = loPts.length - 1; j >= 0; j--) ctx.lineTo(loPts[j][0], loPts[j][1]);
          ctx.closePath();
          ctx.fill();
          ctx.strokeStyle = "rgba(37, 99, 235, 0.35)";
          ctx.lineWidth = 1;
          ctx.setLineDash([3, 3]);
          ctx.beginPath();
          hiPts.forEach(([x, y], idx) => (idx === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y)));
          ctx.stroke();
          ctx.beginPath();
          loPts.forEach(([x, y], idx) => (idx === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y)));
          ctx.stroke();
          ctx.restore();
        }
      }
    }

    // Plot each of the 4 models (strictly discrete points + light comparison guide line, NO fake ensemble average!)
    models.forEach((m) => {
      const pts = [];
      if (anchorPx != null && anchorPx > 0) pts.push({ x: xAt(0), y: yAt(anchorPx), val: anchorPx, isAnchor: true });
      hOrder.forEach((h, i) => {
        const c = (m.horizons || {})[h];
        if (c && c.pred_price != null) {
          pts.push({ x: xAt(i + 1), y: yAt(Number(c.pred_price)), val: Number(c.pred_price), h, cell: c });
        }
      });
      if (pts.length < 2) return;
      ctx.save();
      ctx.strokeStyle = m.color || "#2563eb";
      ctx.lineWidth = m.model_name === "naive_persistence" ? 1.5 : 2;
      if (m.model_name === "naive_persistence") ctx.setLineDash([5, 4]);
      ctx.beginPath();
      pts.forEach((pt, idx) => (idx === 0 ? ctx.moveTo(pt.x, pt.y) : ctx.lineTo(pt.x, pt.y)));
      ctx.stroke();
      ctx.setLineDash([]);
      pts.forEach((pt) => {
        ctx.fillStyle = pt.isAnchor ? "#0f172a" : (m.color || "#2563eb");
        ctx.beginPath();
        ctx.arc(pt.x, pt.y, pt.isAnchor ? 3.5 : 4.2, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = 1.2;
        ctx.stroke();
      });
      ctx.restore();
    });

    // Plot realized actual prices as bold hollow diamonds when verified
    hOrder.forEach((h, i) => {
      const m0 = models.find((m) => (m.horizons || {})[h]?.actual_price != null);
      if (!m0) return;
      const act = Number(m0.horizons[h].actual_price);
      const ax = xAt(i + 1), ay = yAt(act);
      ctx.save();
      ctx.fillStyle = "#dc2626";
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(ax, ay - 6);
      ctx.lineTo(ax + 6, ay);
      ctx.lineTo(ax, ay + 6);
      ctx.lineTo(ax - 6, ay);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
      ctx.restore();
    });
  }

  function render() {
    const box = el("dailyForecastBody");
    const title = el("dailyForecastTitle");
    if (!box) return;
    if (!_data) {
      box.innerHTML = `<div class="muted">搜索或点击任意股票（无需持仓）即可只读查看未来 T+1开盘 / T+1收盘 / T+2收盘 / T+3收盘四模型预测。</div>`;
      return;
    }

    const meta = _data.meta || {};
    const models = _data.models || [];
    const hOrder = _data.horizon_order || ["T+1_open", "T+1_close", "T+2_close", "T+3_close"];
    const hMap = _data.horizons || {};
    const dates = _data.available_signal_dates || [];

    if (title) {
      title.textContent = `未来 1～3 日四模型预测（只读） · ${_data.code} ${_data.name || ""}`;
    }

    const dateOpts = dates.length
      ? `<label style="font-size:12px">冻结信号日 <select id="daily4DateSelect" onchange="dailyForecastView.selectSignalDate(this.value)" style="font-size:12px">
          ${dates.map((d) => `<option value="${esc(d)}" ${d === (meta.signal_date || _signalDate) ? "selected" : ""}>${esc(d)}</option>`).join("")}
        </select></label>`
      : `<span class="badge badge-gray">暂无历史冻结日</span>`;

    const bandControls = `
      <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;font-size:12px">
        <span class="muted">区间显示：</span>
        <button type="button" class="btn btn-sm ${_bandMode === "none" ? "btn-primary" : ""}" onclick="dailyForecastView.setBandMode('none')">隐藏区间</button>
        <button type="button" class="btn btn-sm ${_bandMode === "80" ? "btn-primary" : ""}" onclick="dailyForecastView.setBandMode('80')">80%区间</button>
        <button type="button" class="btn btn-sm ${_bandMode === "90" ? "btn-primary" : ""}" onclick="dailyForecastView.setBandMode('90')">90%区间</button>
        ${_bandMode !== "none" ? `<select onchange="dailyForecastView.setBandModel(this.value)" style="font-size:12px">
          ${models.map((m) => `<option value="${esc(m.model_name)}" ${m.model_name === _bandModel ? "selected" : ""}>区间模型：${esc(m.short_name)}</option>`).join("")}
        </select>` : ""}
      </div>
    `;

    const freshCls = _data.freshness_state === "fresh_frozen"
      ? "badge-green"
      : _data.freshness_state === "historical_frozen"
      ? "badge-blue"
      : _data.freshness_state === "research_preview"
      ? "badge-yellow"
      : "badge-gray";

    const headerMeta = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px">
        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
          <span class="badge ${freshCls}">${esc(_data.freshness_label || "只读查询")}</span>
          <span class="badge badge-gray">严格只读 · 绝不写入数据库</span>
          ${dateOpts}
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button type="button" class="btn btn-sm" onclick="dailyForecastView.refreshReadonly()">↻ 只读刷新</button>
          ${!_data.frozen_available ? `<button type="button" class="btn btn-sm btn-primary" onclick="dailyForecastView.requestPreview()">查看即时研究预览（不入库）</button>` : ""}
        </div>
      </div>
      <div style="display:flex;gap:12px;flex-wrap:wrap;padding:8px 10px;border-radius:8px;background:#f8fafc;border:1px solid #e2e8f0;font-size:12px;margin-bottom:10px">
        <span>原始收盘锚点：<b class="num">${fmtP(meta.anchor_price)}</b>（${esc(meta.signal_date || "--")}）</span>
        <span>价格口径：<b>${esc(meta.price_basis || "未证实/待查")}</b>${meta.price_basis_source ? `（${esc(meta.price_basis_source)}）` : ""}</span>
        <span>特征模式：<b>${esc(meta.feature_mode || "--")}</b></span>
        <span>模型版本：<b>${esc(meta.model_version || "--")}</b></span>
        <span>校准方式：<b>${esc(meta.band_method_label || "固定共形校准")}</b></span>
        <span>信息截止：<b>${esc(meta.info_cutoff || "--")}</b></span>
        <span>生成时间：<b>${esc(meta.generated_at || "--")}</b></span>
        <span>冻结时间：<b>${esc(meta.frozen_at || "未冻结")}</b></span>
      </div>
    `;

    const legendHtml = models.map((m) => `
      <span style="display:inline-flex;align-items:center;gap:4px;font-size:11.5px">
        <span style="width:10px;height:10px;border-radius:50%;display:inline-block;background:${esc(m.color)}"></span>
        <b>${esc(m.short_name)}</b>
        <span class="badge ${m.active ? "badge-green" : "badge-red"}" style="font-size:10px">${m.active ? "已激活" : "未激活"}</span>
      </span>
    `).join(" ");

    // Build 4 models × 4 targets matrix table
    const tableHead = `<tr>
      <th style="min-width:130px;padding:6px 7px">日线模型</th>
      ${hOrder.map((h) => `<th style="padding:6px 6px">${esc(hMap[h]?.label || h)}<div class="muted num" style="font-weight:400;font-size:10.5px">${esc((hMap[h]?.target_date || "待核").slice(5))} ${esc(hMap[h]?.target_time || "")}</div></th>`).join("")}
    </tr>`;

    const tableRows = models.map((m) => {
      const cells = hOrder.map((h) => {
        const c = (m.horizons || {})[h] || {};
        if (c.pred_price == null) {
          return `<td style="padding:6px 6px">
            <span class="badge ${_statusBadgeClass(c.status_code)}">${esc(c.status_label || "暂无")}</span>
            <div class="muted" style="font-size:10.5px;margin-top:3px">${esc(c.verify_note || "")}</div>
          </td>`;
        }
        const pctCls = (c.pred_chg_pct || 0) >= 0 ? "up" : "down";
        const actLine = c.actual_price != null
          ? `<div class="num" style="font-size:10.5px;margin-top:2px;color:#0f172a">实价 <b>${fmtP(c.actual_price)}</b> · 误 ${c.abs_error != null ? Number(c.abs_error).toFixed(3) : "--"}（${c.in_80 === 1 ? "✓80%" : "×80%"}）</div>`
          : "";
        return `<td style="padding:6px 6px">
          <div class="num" style="font-size:12px"><b>${fmtP(c.pred_price)}</b> <span class="${pctCls}">${fmtPct(c.pred_chg_pct)}</span></div>
          <div class="num muted" style="font-size:10.5px">80%: ${fmtP(c.pred_low80)}~${fmtP(c.pred_high80)}</div>
          <div class="num muted" style="font-size:10.5px">90%: ${fmtP(c.pred_low90)}~${fmtP(c.pred_high90)}</div>
          <div style="margin-top:3px"><span class="badge ${_statusBadgeClass(c.status_code)}" style="font-size:10px">${esc(c.status_label)}</span></div>
          ${actLine}
        </td>`;
      }).join("");
      return `<tr>
        <td style="padding:6px 7px;max-width:170px;word-break:break-word">
          <div style="display:flex;align-items:center;gap:5px;font-size:12px">
            <span style="width:8px;height:8px;border-radius:50%;background:${esc(m.color)};flex-shrink:0"></span>
            <b>${esc(m.display_name)}</b>
          </div>
          <div class="muted" style="font-size:10.5px;margin-top:2px">${esc(m.description || "")}</div>
          ${!m.active ? `<div style="font-size:10.5px;color:#b91c1c;margin-top:2px">未激活：${esc(m.inactive_reason || "")}</div>` : ""}
        </td>
        ${cells}
      </tr>`;
    }).join("");

    const previewReasonBanner = (!_data.frozen_available && _data.preview_reason)
      ? `<div style="margin-bottom:8px;padding:7px 10px;border-radius:7px;background:#fef3c7;border:1px solid #f59e0b;color:#92400e;font-size:12px">提示：${esc(_data.preview_reason)}</div>`
      : "";

    // Part II §7: Single-stock 4-model consensus & divergence observation (explicitly NOT win probability!)
    const cdMap = (_data.consensus_divergence && _data.consensus_divergence.by_horizon) || _data.consensus_divergence || {};
    const cdRows = hOrder.map((h) => {
      const cd = cdMap[h];
      if (!cd || !(cd.aligned_model_count > 0)) return "";
      const overlap = cd.interval80_overlap_pct != null ? `${Number(cd.interval80_overlap_pct).toFixed(1)}%` : "--";
      const diffTxt = cd.max_price_diff_yuan != null ? `${Number(cd.max_price_diff_yuan).toFixed(3)}元` : "--";
      const stdTxt = cd.price_std_yuan != null ? `${Number(cd.price_std_yuan).toFixed(3)}元` : "--";
      return `<tr>
        <td style="padding:4px 6px"><b>${esc(hMap[h]?.short || h)}</b></td>
        <td class="num" style="padding:4px 6px">看涨 ${cd.bullish_count ?? 0} / 看平 ${cd.flat_count ?? 0} / 看跌 ${cd.bearish_count ?? 0}（同向 ${cd.same_direction_count ?? 0} · 反向 ${cd.opposite_direction_count ?? 0}）</td>
        <td class="num" style="padding:4px 6px">最大差 <b>${diffTxt}</b> · 标准差 ${stdTxt}</td>
        <td class="num" style="padding:4px 6px">80%区间重叠 <b>${overlap}</b></td>
      </tr>`;
    }).filter(Boolean).join("");
    const consensusBox = cdRows ? `
      <div style="border:1px solid #e2e8f0;border-radius:8px;padding:8px 10px;background:#fafcff;margin-bottom:10px;font-size:11.5px">
        <div style="font-weight:700;margin-bottom:4px">四模型一致性与分歧观察（同口径齐整对比 · 绝不等同于上涨概率）</div>
        <div class="table-wrap">
          <table>
            <thead><tr><th style="padding:4px 6px">目标</th><th style="padding:4px 6px">方向分布（±0.3%平盘带）</th><th style="padding:4px 6px">价格离散度</th><th style="padding:4px 6px">80%区间重叠度</th></tr></thead>
            <tbody>${cdRows}</tbody>
          </table>
        </div>
        <div class="muted" style="font-size:11px;margin-top:4px">⚠️ 严格区分「模型一致性」「统计置信度」与「真实上涨概率」：四模型同向看涨绝不等于100%上涨概率，绝不虚构综合置信分。</div>
      </div>` : "";

    const cohortNote = (_data.cohort_alignment_note || (_data.cohorts_available && _data.cohorts_available.length > 1))
      ? `<div class="muted" style="font-size:11px;margin-bottom:8px">🔒 同口径对齐：${esc(_data.cohort_alignment_note || "严格按信号日、信息截止、特征模式、模型包版本、价格口径与正式/研究类别对齐；缺失模型标为缺失或未激活，不混用旧预览。")}</div>`
      : "";

    box.innerHTML = `
      ${headerMeta}
      ${cohortNote}
      ${previewReasonBanner}
      <div style="border:1px solid #e2e8f0;border-radius:8px;padding:10px;background:#ffffff;margin-bottom:10px">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:6px">
          <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">
            <b style="font-size:13px">四模型离散目标价对照图</b>
            ${legendHtml}
            <span style="font-size:11px;color:#dc2626">◆ 已核验真实价</span>
          </div>
          ${bandControls}
        </div>
        <canvas id="daily4ChartCanvas" style="display:block;width:100%;height:260px"></canvas>
        <div class="muted" style="font-size:11.5px;margin-top:6px;line-height:1.5">
          ⚠️ ${esc(_data.disclaimer || "图中连接线仅辅助比较离散目标时点，不能冒充分钟级真实走势路径；严禁将多模型简单平均冒充已验证融合模型，模型方向一致也不构成买卖指令或胜率保证。")}
        </div>
      </div>

      ${consensusBox}

      <div class="table-wrap" style="margin-bottom:10px">
        <table>
          <thead>${tableHead}</thead>
          <tbody>${tableRows}</tbody>
        </table>
      </div>

      <div style="padding:8px 10px;border-radius:8px;background:#f8fafc;border:1px dashed #cbd5e1;font-size:11.5px;color:#475569;line-height:1.6">
        <b>使用小贴士</b>：本地 4 个日线模型与 3 个分钟模型均在本机离线数学计算，<b>不消耗任何 AI API Token</b>；
        本页为<b>严格只读查询</b>，刷新或切股绝不会写入正式预测或污染前向覆盖率；正常只需保持后台运行、电脑不休眠且联网，收盘后会自动冻结并在到期后自动核验，日常无需手工重训模型。预测仅作研究参考，绝不替代风控与硬止损。
      </div>
    `;

    drawChart();
  }

  /**
   * Reusable compact 4-horizon × 4-model summary renderer for Holding Conditional Outlook (`app.js`).
   * Fixes previous implementation that only displayed `tmp.horizons["T+3_close"]`.
   */
  function renderCompactHoldingGrid(tmp) {
    if (!tmp || !tmp.ok || !tmp.horizons) {
      if (tmp && tmp.reason) {
        return `<br><span class="muted" style="color:#b45309">在线并行日线模型未激活：${esc(tmp.reason)}</span>`;
      }
      return "";
    }
    const hOrder = ["T+1_open", "T+1_close", "T+2_close", "T+3_close"];
    const hLabels = { "T+1_open": "T+1开盘", "T+1_close": "T+1收盘", "T+2_close": "T+2收盘", "T+3_close": "T+3收盘" };
    const mShort = { naive_persistence: "基准", ridge: "Ridge", gbr_l1: "GBR", lightgbm_l1: "LGBM" };
    const rows = hOrder.map((hk) => {
      const hObj = tmp.horizons[hk];
      if (!hObj || !hObj.models) return "";
      const cells = ["naive_persistence", "ridge", "gbr_l1", "lightgbm_l1"].map((mk) => {
        const m = hObj.models[mk];
        if (!m || m.pred_price == null) return `<td><span class="muted">--</span></td>`;
        const p = Number(m.pred_price).toFixed(2);
        const chg = m.pred_chg_pct != null ? `${m.pred_chg_pct >= 0 ? "+" : ""}${Number(m.pred_chg_pct).toFixed(2)}%` : "";
        const band = (m.low80 != null && m.high80 != null) ? `${Number(m.low80).toFixed(2)}~${Number(m.high80).toFixed(2)}` : "";
        const tag = m.frozen_from_db ? "冻" : (m.record_class && m.record_class !== "official_forward" ? "研" : "");
        return `<td class="num" style="font-size:11px;padding:3px 5px"><b>${p}</b> <span class="${(m.pred_chg_pct || 0) >= 0 ? "up" : "down"}">${chg}</span>${tag ? ` <span class="badge badge-gray" style="font-size:9px;padding:0 3px">${tag}</span>` : ""}<div class="muted" style="font-size:10px">80% ${band}</div></td>`;
      }).join("");
      return `<tr><td style="font-size:11px;padding:3px 5px;white-space:nowrap"><b>${hLabels[hk]}</b><div class="muted" style="font-size:10px">${esc((hObj.target_date || "").slice(5))}</div></td>${cells}</tr>`;
    }).filter(Boolean).join("");

    if (!rows) return "";
    const unavail = Object.entries(tmp.per_model_status || {}).filter(([, v]) => !v.active).map(([k, v]) => `${mShort[k] || k}未激活(${v.reason})`).join("；");
    const degNote = tmp.degradation_note ? `<div class="muted" style="font-size:11px">特征降级说明：${esc(tmp.degradation_note)}</div>` : "";
    const unavailNote = unavail ? `<div style="font-size:11px;color:#b45309">模型状态：${esc(unavail)}</div>` : "";
    return `
      <div style="margin-top:6px">
        <b>在线并行日线四模型（${esc(tmp.bundle_version || "v1.10.4.1")} · 截止 ${esc(tmp.info_cutoff || "--")} · 口径 ${esc(tmp.feature_mode || "--")} · 完整四目标）</b>
        <div class="table-wrap" style="margin-top:4px">
          <table>
            <thead><tr><th style="font-size:11px;padding:3px 5px">目标</th><th style="font-size:11px;padding:3px 5px">基准</th><th style="font-size:11px;padding:3px 5px">Ridge</th><th style="font-size:11px;padding:3px 5px">GBR L1</th><th style="font-size:11px;padding:3px 5px">LightGBM</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
        ${degNote}${unavailNote}
        <div class="muted" style="font-size:11px">${esc(tmp.intraday_model_scope_note || "离散目标研究参考，不平均为伪融合模型，不替代持仓硬止损。")}</div>
      </div>`;
  }

  return {
    load,
    render,
    drawChart,
    setBandMode,
    setBandModel,
    selectSignalDate,
    requestPreview,
    refreshReadonly,
    renderCompactHoldingGrid,
  };
})();
window.dailyForecastView = dailyForecastView;
