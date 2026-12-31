/**
 * v1.9.4 独立智能走势预测 Canvas 图表引擎（Chapter 12）
 * 严格区分真实走势（蓝色实线）与预测曲线（各版本独立虚线，绝不覆盖原 V0/V1 历史记录）：
 * - 真实 1m 走势实线 (#2563eb)
 * - V0 盘前预测虚线 (#6366f1)
 * - V1 竞价修正虚线 (#0d9488)
 * - V2 午盘修正虚线 (#d97706)
 * - 1/3/5/15/30 分钟滚动短周期预测虚线 (#db2777)
 * - 半透明参考波动带 + 支撑/压力水平线 + 当前时间分界线 + 节点命中/偏离标记 + 悬停精确误差 HUD
 */
const formatForecastNumber = (value, places = 2) =>
  Number.isFinite(value) ? value.toFixed(places) : "—";

class ForecastCanvasChart {
  constructor(canvas, hudEl) {
    this.canvas = canvas;
    this.ctx = canvas ? canvas.getContext("2d") : null;
    this.hudEl = hudEl;
    this.w = 0;
    this.h = 0;
    this.mouseX = -1;
    this.mouseY = -1;
    this.payload = null;
    this.horizon = "day"; // 'day' | '1' | '3' | '5' | '15' | '30'
    this.activeVer = "V0";
    this.showCompareAll = true;
    this._bind();
  }

  _bind() {
    if (!this.canvas) return;
    this.canvas.addEventListener("mousemove", (e) => {
      const r = this.canvas.getBoundingClientRect();
      this.mouseX = e.clientX - r.left;
      this.mouseY = e.clientY - r.top;
      this.render();
    });
    this.canvas.addEventListener("mouseleave", () => {
      this.mouseX = -1;
      this.mouseY = -1;
      this.render();
    });
    window.addEventListener("resize", () => this.resize());
  }

  resize() {
    if (!this.canvas || !this.canvas.parentElement) return;
    const dpr = window.devicePixelRatio || 1;
    const w = this.canvas.parentElement.clientWidth;
    const h = 290;
    if (w <= 20) return;
    this.w = w;
    this.h = h;
    this.canvas.style.width = w + "px";
    this.canvas.style.height = h + "px";
    this.canvas.width = Math.floor(w * dpr);
    this.canvas.height = Math.floor(h * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.render();
  }

  setData(payload, { horizon = "day", activeVer = "V0", showCompareAll = true, rollingModel = "ewma_log_return" } = {}) {
    this.payload = payload;
    this.rollingModel = rollingModel;
    this.horizon = String(horizon || "day");
    this.activeVer = activeVer || "V0";
    this.showCompareAll = showCompareAll;
    this.resize();
  }

  _timeToFrac(hhmm) {
    if (!hhmm || hhmm.length < 5) return 0;
    const h = parseInt(hhmm.slice(0, 2), 10);
    const m = parseInt(hhmm.slice(3, 5), 10);
    const mins = h * 60 + m;
    if (mins <= 9 * 60 + 30) return 0;
    if (mins <= 11 * 60 + 30) return (mins - (9 * 60 + 30)) / 240;
    if (mins < 13 * 60) return 0.5;
    if (mins <= 15 * 60) return 0.5 + (mins - 13 * 60) / 240;
    return 1;
  }

  render() {
    if (!this.ctx || !this.w || !this.h) return;
    const ctx = this.ctx;
    ctx.clearRect(0, 0, this.w, this.h);
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, this.w, this.h);

    const d = this.payload;
    if (!d) {
      this._drawEmpty("选择股票后自动绘制真实走势与预测轨迹对比图");
      return;
    }

    const versions = d.versions || {};
    const primaryV = versions[this.activeVer] || versions.V1 || versions.V0 || versions.V2 || null;
    const realM1 = d.real_m1_bars || [];
    const checks = d.node_checks || [];
    const rollingHist = (d.rolling?.history || []).filter(r => (r.model_family || "ewma_log_return") === this.rollingModel && r.run_mode !== "research");
    const rollingLatest = d.rolling?.latest_by_family?.[this.rollingModel] || {};
    const isShort = this.horizon !== "day";

    const padL = 56, padR = 24, padT = 26, padB = 28;
    const plotW = Math.max(80, this.w - padL - padR);
    const plotH = Math.max(80, this.h - padT - padB);

    // Collect price bounds across active curves
    const allPrices = [];
    for (const b of realM1) {
      if (b.close > 0) allPrices.push(b.close);
    }
    const verKeysToShow = this.showCompareAll ? ["V0", "V1", "V2"].filter((k) => versions[k]) : (primaryV ? [this.activeVer] : []);
    if (!isShort) {
      for (const k of verKeysToShow) {
        const traj = (versions[k] && versions[k].trajectory) || [];
        for (const pt of traj) {
          if (pt.pred > 0) allPrices.push(pt.pred);
          if (k === this.activeVer || verKeysToShow.length === 1) {
            if (pt.low > 0) allPrices.push(pt.low);
            if (pt.high > 0) allPrices.push(pt.high);
          }
        }
      }
      if (primaryV && primaryV.structure) {
        const s = primaryV.structure;
        if (s.support_band && s.support_band.low > 0) allPrices.push(s.support_band.low);
        if (s.resistance_band && s.resistance_band.high > 0) allPrices.push(s.resistance_band.high);
      }
    } else {
      const hInt = parseInt(this.horizon, 10);
      const rItem = rollingLatest[hInt] || rollingLatest[String(hInt)];
      if (rItem) {
        if (rItem.ref_price > 0) allPrices.push(rItem.ref_price);
        if (rItem.pred_low > 0) allPrices.push(rItem.pred_low);
        if (rItem.pred_high > 0) allPrices.push(rItem.pred_high);
      }
      for (const r of rollingHist) {
        if (Number(r.horizon_min) === hInt) {
          if (r.pred_low > 0) allPrices.push(r.pred_low);
          if (r.pred_high > 0) allPrices.push(r.pred_high);
          if (r.actual_price > 0) allPrices.push(r.actual_price);
        }
      }
    }

    if (!allPrices.length) {
      this._drawEmpty(isShort ? `暂无 ${this.horizon} 分钟滚动预测数据（开盘获取真实已完成1m K线后自动生成）` : "暂无今日推演版本，请点击上方「生成 V0/V1/V2」");
      return;
    }

    let minP = Math.min(...allPrices);
    let maxP = Math.max(...allPrices);
    const span = Math.max(0.06, maxP - minP);
    minP -= span * 0.12;
    maxP += span * 0.12;
    const yOf = (p) => padT + ((maxP - p) / (maxP - minP)) * plotH;
    const xOfFrac = (f) => padL + Math.max(0, Math.min(1, f)) * plotW;

    // Grid & Y labels
    ctx.strokeStyle = "#f1f5f9";
    ctx.lineWidth = 1;
    ctx.font = "11px Consolas, monospace";
    ctx.fillStyle = "#64748b";
    ctx.textAlign = "right";
    for (let i = 0; i <= 4; i++) {
      const y = padT + (plotH * i) / 4;
      const pv = maxP - ((maxP - minP) * i) / 4;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(padL + plotW, y);
      ctx.stroke();
      ctx.fillText(pv.toFixed(2), padL - 6, y + 4);
    }

    // X time axis ticks
    const ticks = ["09:30", "10:30", "11:30", "14:00", "15:00"];
    ctx.textAlign = "center";
    for (const tk of ticks) {
      const x = xOfFrac(this._timeToFrac(tk));
      ctx.beginPath();
      ctx.strokeStyle = "#f1f5f9";
      ctx.moveTo(x, padT);
      ctx.lineTo(x, padT + plotH);
      ctx.stroke();
      ctx.fillStyle = "#64748b";
      ctx.fillText(tk, x, this.h - 8);
    }

    // Support & Resistance horizontal guides
    const struct = primaryV && primaryV.structure;
    if (struct) {
      const drawGuide = (val, label, color) => {
        if (!val || val < minP || val > maxP) return;
        const y = yOf(val);
        ctx.save();
        ctx.strokeStyle = color;
        ctx.setLineDash([3, 3]);
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(padL, y);
        ctx.lineTo(padL + plotW, y);
        ctx.stroke();
        ctx.fillStyle = color;
        ctx.font = "600 10px sans-serif";
        ctx.textAlign = "left";
        ctx.fillText(`${label} ${val.toFixed(2)}`, padL + 4, y - 3);
        ctx.restore();
      };
      if (struct.resistance_band) drawGuide(struct.resistance_band.high, "压力上沿", "#dc2626");
      if (struct.support_band) drawGuide(struct.support_band.low, "支撑下沿", "#16a34a");
    }

    // 1) Reference band & dashed curves for daily V0 / V1 / V2
    const verStyles = {
      V0: { color: "#6366f1", dash: [6, 4], label: "V0盘前" },
      V1: { color: "#0d9488", dash: [4, 3], label: "V1竞价" },
      V2: { color: "#d97706", dash: [2, 2], label: "V2午盘" },
    };

    if (!isShort) {
      // Shaded reference corridor for primary version
      const pTraj = (primaryV && primaryV.trajectory) || [];
      if (pTraj.length >= 2) {
        ctx.save();
        ctx.fillStyle = "rgba(59, 130, 246, 0.13)";
        ctx.beginPath();
        pTraj.forEach((pt, idx) => {
          const x = xOfFrac(this._timeToFrac(pt.time));
          const y = yOf(pt.high);
          if (idx === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        for (let i = pTraj.length - 1; i >= 0; i--) {
          const pt = pTraj[i];
          ctx.lineTo(xOfFrac(this._timeToFrac(pt.time)), yOf(pt.low));
        }
        ctx.closePath();
        ctx.fill();
        ctx.restore();
      }
      // Draw each version's immutable dashed curve (never overwriting V0 with V1!)
      for (const k of verKeysToShow) {
        const traj = (versions[k] && versions[k].trajectory) || [];
        if (traj.length < 2) continue;
        const st = verStyles[k] || verStyles.V0;
        ctx.save();
        ctx.strokeStyle = st.color;
        ctx.lineWidth = k === this.activeVer ? 2.1 : 1.3;
        ctx.setLineDash(st.dash);
        ctx.beginPath();
        traj.forEach((pt, idx) => {
          const x = xOfFrac(this._timeToFrac(pt.time));
          const y = yOf(pt.pred);
          if (idx === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.stroke();
        ctx.restore();
      }
    } else {
      // Short-horizon rolling 1/3/5/15/30m forecast corridor & dashed segments
      const hInt = parseInt(this.horizon, 10);
      const rList = rollingHist.filter((r) => Number(r.horizon_min) === hInt && !r.is_cross_session).reverse();
      if (rList.length) {
        // Band polygon
        ctx.save();
        ctx.fillStyle = "rgba(219, 39, 119, 0.13)";
        ctx.beginPath();
        rList.forEach((r, idx) => {
          const x = xOfFrac(this._timeToFrac(r.target_time));
          const y = yOf(r.pred_high);
          if (idx === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        for (let i = rList.length - 1; i >= 0; i--) {
          const r = rList[i];
          ctx.lineTo(xOfFrac(this._timeToFrac(r.target_time)), yOf(r.pred_low));
        }
        ctx.closePath();
        ctx.fill();
        ctx.restore();

        // Dashed prediction line
        ctx.save();
        ctx.strokeStyle = "#db2777";
        ctx.lineWidth = 2;
        ctx.setLineDash([5, 3]);
        ctx.beginPath();
        rList.forEach((r, idx) => {
          const x = xOfFrac(this._timeToFrac(r.target_time));
          const y = yOf(r.pred_price);
          if (idx === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.stroke();
        ctx.restore();

        // Latest forecast vector from cutoff -> target
        const latestR = rList[rList.length - 1];
        if (latestR && latestR.data_cutoff_time && latestR.target_time) {
          const x0 = xOfFrac(this._timeToFrac(latestR.data_cutoff_time));
          const y0 = yOf(latestR.ref_price);
          const x1 = xOfFrac(this._timeToFrac(latestR.target_time));
          const y1 = yOf(latestR.pred_price);
          ctx.save();
          ctx.strokeStyle = "#be185d";
          ctx.lineWidth = 2.2;
          ctx.setLineDash([3, 2]);
          ctx.beginPath();
          ctx.moveTo(x0, y0);
          ctx.lineTo(x1, y1);
          ctx.stroke();
          ctx.fillStyle = "#be185d";
          ctx.beginPath();
          ctx.arc(x1, y1, 4, 0, Math.PI * 2);
          ctx.fill();
          ctx.restore();
        }
      }
    }

    // 2) Real completed 1m price SOLID line (#2563eb)
    if (realM1.length >= 1) {
      ctx.save();
      ctx.strokeStyle = "#2563eb";
      ctx.lineWidth = 2.1;
      ctx.beginPath();
      realM1.forEach((b, idx) => {
        const x = xOfFrac(this._timeToFrac(b.time));
        const y = yOf(b.close);
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
      // Current time vertical divider (NOW)
      const lastReal = realM1[realM1.length - 1];
      const nowX = xOfFrac(this._timeToFrac(lastReal.time));
      ctx.strokeStyle = "#0f172a";
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 3]);
      ctx.beginPath();
      ctx.moveTo(nowX, padT);
      ctx.lineTo(nowX, padT + plotH);
      ctx.stroke();
      ctx.fillStyle = "#0f172a";
      ctx.font = "600 10px sans-serif";
      ctx.textAlign = "left";
      ctx.fillText(`最新 ${lastReal.time}`, Math.min(padL + plotW - 64, nowX + 4), padT + 11);
      ctx.restore();
    }

    // 3) Verified node hit/miss markers
    const markers = !isShort
      ? checks.filter((c) => c.version === this.activeVer && c.status === "verified" && !c.excluded_known && c.actual_price > 0)
      : rollingHist.filter((r) => Number(r.horizon_min) === parseInt(this.horizon, 10) && r.status === "verified" && r.actual_price > 0);
    for (const mk of markers) {
      const tStr = mk.node_time || mk.target_time;
      const x = xOfFrac(this._timeToFrac(tStr));
      const y = yOf(mk.actual_price);
      const isHit = !isShort ? !!mk.in_interval : !!mk.in_band;
      ctx.save();
      ctx.fillStyle = isHit ? "#16a34a" : "#dc2626";
      ctx.beginPath();
      ctx.arc(x, y, 4, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 1.2;
      ctx.stroke();
      ctx.restore();
    }

    // Legend strip at top
    ctx.save();
    ctx.font = "600 11px sans-serif";
    ctx.textAlign = "left";
    let lx = padL;
    const legendItems = [
      { label: "— 真实走势(实线)", color: "#2563eb" },
      ...(isShort
        ? [{ label: `┄ ${this.horizon}分钟滚动预测(虚线)`, color: "#db2777" }]
        : verKeysToShow.map((k) => ({ label: `┄ ${verStyles[k].label}`, color: verStyles[k].color }))),
      { label: "■ 参考波动区间", color: "#60a5fa" },
      { label: "● 命中 / 偏离", color: "#16a34a" },
    ];
    for (const it of legendItems) {
      ctx.fillStyle = it.color;
      ctx.fillText(it.label, lx, 15);
      lx += ctx.measureText(it.label).width + 14;
    }
    ctx.restore();

    // Hover crosshair & precise error HUD
    if (this.mouseX >= padL && this.mouseX <= padL + plotW && this.mouseY >= padT && this.mouseY <= padT + plotH) {
      const frac = (this.mouseX - padL) / plotW;
      ctx.save();
      ctx.strokeStyle = "#94a3b8";
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(this.mouseX, padT);
      ctx.lineTo(this.mouseX, padT + plotH);
      ctx.stroke();
      ctx.restore();

      // Find nearest time node
      let hoverInfo = "";
      if (!isShort && primaryV && primaryV.trajectory && primaryV.trajectory.length) {
        const pt = primaryV.trajectory.reduce((best, cur) =>
          Math.abs(this._timeToFrac(cur.time) - frac) < Math.abs(this._timeToFrac(best.time) - frac) ? cur : best
        );
        const check = checks.find(c => c.version === primaryV.version && c.node_time === pt.time);
        const point = realM1.find(b => b.time === pt.time);
        const actual = check?.actual_price ?? point?.close;
        let errTxt = "｜实际 待发生/待核验";
        if (Number.isFinite(actual) && actual > 0) {
          errTxt = `｜实际 <b>${formatForecastNumber(actual)}</b>`;
          if (check?.status === "verified" && !check.excluded_known && Number.isFinite(check.error)) {
            const relative = Number.isFinite(check.rel_error_pct) ? ` (${formatForecastNumber(check.rel_error_pct)}%)` : "";
            errTxt += `｜误差 <b>${formatForecastNumber(check.error)}</b>${relative}`;
          } else {
            errTxt += check?.excluded_known || check?.status === "excluded" ? "｜不参与评分" : "｜误差待核";
          }
        }
        hoverInfo = `<b>${pt.time}</b> (${this.activeVer} · ${primaryV.config_version || "v1.9.4"})｜预测中位 <b>${formatForecastNumber(pt.pred)}</b>（参考区间 ${formatForecastNumber(pt.low)}~${formatForecastNumber(pt.high)}）${errTxt}`;
      } else if (isShort) {
        const hInt = parseInt(this.horizon, 10);
        const rList = rollingHist.filter((r) => Number(r.horizon_min) === hInt && !r.is_cross_session);
        if (rList.length) {
          const r = rList.reduce((best, cur) =>
            Math.abs(this._timeToFrac(cur.target_time) - frac) < Math.abs(this._timeToFrac(best.target_time) - frac) ? cur : best
          );
          const actTxt = r.status === "verified" && Number.isFinite(r.abs_error) && r.actual_price > 0
            ? `｜实际 <b>${formatForecastNumber(r.actual_price)}</b>｜误差 ${formatForecastNumber(r.abs_error)}${Number.isFinite(r.rel_error) ? ` (${formatForecastNumber(r.rel_error * 100)}%)` : ""} · ${r.in_band ? "✅落入区间" : "⚠️超出区间"}`
            : "｜状态 待核验";
          hoverInfo = `发出 <b>${r.data_cutoff_time}</b> → 目标 <b>${r.target_time}</b> (${hInt}分 · ${r.credibility_status})｜预测 <b>${Number(r.pred_price).toFixed(2)}</b>（${Number(r.pred_low).toFixed(2)}~${Number(r.pred_high).toFixed(2)}）${actTxt}`;
        }
      }
      if (this.hudEl && hoverInfo) this.hudEl.innerHTML = hoverInfo;
    } else if (this.hudEl) {
      const mVer = (primaryV && primaryV.config_version) || "v1.9.4";
      this.hudEl.innerHTML = `移动鼠标查看任意节点预测价、实际价与误差｜当前视图：<b>${isShort ? this.horizon + "分钟滚动预测" : "全天 " + this.activeVer}</b>（模型版本 ${mVer} · 研究参考模式）`;
    }
  }

  _drawEmpty(msg) {
    const ctx = this.ctx;
    ctx.fillStyle = "#64748b";
    ctx.font = "13px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(msg, this.w / 2, this.h / 2);
  }
}

window.ForecastCanvasChart = ForecastCanvasChart;
