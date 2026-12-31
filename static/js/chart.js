/**
 * 零依赖高清 Canvas 证券行情图表引擎
 * 支持：
 * 1. 日线 K 线（A股红涨绿跌）+ MA5/10/20/60 + 成交量柱 + 滚轮缩放 + 拖拽平移 + 十字星 HUD
 * 2. 盘中分时图（价格蓝线 + 分时均价黄线 VWAP + 0%昨收虚线 + 分钟量柱）
 * 3. 与右侧计算器实时联动的水平价格线（买价 / 软止损 / 硬止损 / 目标止盈 / 支撑 / 压力）
 */
class AStockChart {
  constructor(canvas, hudEl) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.hudEl = hudEl;
    this.mode = "kline"; // 'kline' | 'intraday'
    this.subMode = "vol"; // 'vol' | 'macd'
    this.bars = [];
    this.ma = { ma5: [], ma10: [], ma20: [], ma30: [], ma60: [], vma5: [], vma10: [] };
    this.macd = { dif: [], dea: [], hist: [] };
    this.intraday = { prev_close: 0, points: [] };
    this.priceLines = []; // [{ label, price, color, dashed }]
    this.prediction = null; // [{ time, pred, low, high, frac }]

    // Viewport for K-line
    this.visibleCount = 72;
    this.offsetRight = 0; // 0 = aligned to latest bar
    this.hoverIdx = -1;
    this.mouseX = -1;
    this.mouseY = -1;
    this.dragging = false;
    this.dragStartX = 0;
    this.dragStartOffset = 0;

    this._bindEvents();
    this._resize();
    window.addEventListener("resize", () => this._resize());
  }

  _bindEvents() {
    this.canvas.addEventListener("mousemove", (e) => {
      const rect = this.canvas.getBoundingClientRect();
      this.mouseX = e.clientX - rect.left;
      this.mouseY = e.clientY - rect.top;
      if (this.dragging && this.mode === "kline") {
        const dx = this.mouseX - this.dragStartX;
        const chartW = Math.max(100, rect.width - 78);
        const step = chartW / Math.max(10, this.visibleCount);
        const deltaBars = Math.round(dx / Math.max(4, step));
        const maxOffset = Math.max(0, this.bars.length - this.visibleCount);
        this.offsetRight = Math.max(0, Math.min(maxOffset, this.dragStartOffset + deltaBars));
      }
      this.render();
    });

    this.canvas.addEventListener("mouseleave", () => {
      this.mouseX = -1;
      this.mouseY = -1;
      this.dragging = false;
      this.render();
    });

    this.canvas.addEventListener("mousedown", (e) => {
      if (this.mode !== "kline") return;
      this.dragging = true;
      const rect = this.canvas.getBoundingClientRect();
      this.dragStartX = e.clientX - rect.left;
      this.dragStartOffset = this.offsetRight;
    });

    window.addEventListener("mouseup", () => {
      this.dragging = false;
    });

    this.canvas.addEventListener(
      "wheel",
      (e) => {
        if (this.mode !== "kline" || !this.bars.length) return;
        e.preventDefault();
        const delta = e.deltaY > 0 ? 8 : -8;
        this.visibleCount = Math.max(24, Math.min(this.bars.length, this.visibleCount + delta));
        const maxOffset = Math.max(0, this.bars.length - this.visibleCount);
        this.offsetRight = Math.min(this.offsetRight, maxOffset);
        this.render();
      },
      { passive: false }
    );
  }

  _resize() {
    const parent = this.canvas.parentElement;
    if (!parent) return;
    const dpr = window.devicePixelRatio || 1;
    const w = parent.clientWidth;
    const h = parent.clientHeight - 34; // minus HUD height
    if (w <= 0 || h <= 0) return;
    this.w = w;
    this.h = Math.max(260, h);
    this.canvas.style.width = this.w + "px";
    this.canvas.style.height = this.h + "px";
    this.canvas.width = Math.floor(this.w * dpr);
    this.canvas.height = Math.floor(this.h * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.render();
  }

  setMode(mode) {
    this.mode = mode;
    this.render();
  }

  setSubMode(subMode) {
    this.subMode = subMode || "vol";
    this.render();
  }

  setKlineData(bars, ma, macd, preserveViewport = false) {
    this.bars = bars || [];
    this.ma = ma || { ma5: [], ma10: [], ma20: [], ma30: [], ma60: [], vma5: [], vma10: [] };
    this.macd = macd || { dif: [], dea: [], hist: [] };
    if (!preserveViewport || !this.visibleCount) {
      this.visibleCount = Math.min(Math.max(this.bars.length, 24), 76);
      this.offsetRight = 0;
    } else {
      this.visibleCount = Math.max(24, Math.min(Math.max(this.bars.length, 24), this.visibleCount));
      const maxOffset = Math.max(0, this.bars.length - this.visibleCount);
      this.offsetRight = Math.max(0, Math.min(maxOffset, this.offsetRight));
    }
    this._resize();
  }

  setPrediction(traj) {
    this.prediction = Array.isArray(traj) && traj.length ? traj : null;
    this.render();
  }

  setIntradayData(intraday) {
    this.intraday = intraday || { prev_close: 0, points: [] };
    this._resize();
  }

  setPriceLines(lines) {
    this.priceLines = (lines || []).filter((l) => l && l.price > 0);
    this.render();
  }

  render() {
    if (!this.w || !this.h) return;
    const ctx = this.ctx;
    ctx.clearRect(0, 0, this.w, this.h);
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, this.w, this.h);

    if (this.mode === "intraday") {
      this._renderIntraday(ctx);
    } else {
      this._renderKline(ctx);
    }
  }

  _renderKline(ctx) {
    if (!this.bars.length) {
      this._drawEmpty(ctx, "暂无日线 K 线数据");
      return;
    }

    const padL = 12, padR = 68, padT = 16, padB = 22;
    const plotW = this.w - padL - padR;
    const priceH = Math.floor((this.h - padT - padB) * 0.72);
    const volTop = padT + priceH + 14;
    const volH = this.h - volTop - padB;

    const endIdx = Math.max(1, this.bars.length - this.offsetRight);
    const startIdx = Math.max(0, endIdx - this.visibleCount);
    const slice = this.bars.slice(startIdx, endIdx);
    const count = slice.length;
    if (!count) return;

    let minP = Infinity, maxP = -Infinity, maxV = 1;
    for (let i = 0; i < count; i++) {
      const b = slice[i];
      if (b.low < minP) minP = b.low;
      if (b.high > maxP) maxP = b.high;
      if (b.volume > maxV) maxV = b.volume;
    }
    // Include active price lines if within reasonable range
    for (const pl of this.priceLines) {
      if (pl.price >= minP * 0.85 && pl.price <= maxP * 1.15) {
        if (pl.price < minP) minP = pl.price;
        if (pl.price > maxP) maxP = pl.price;
      }
    }
    const span = Math.max(0.05, maxP - minP);
    minP -= span * 0.06;
    maxP += span * 0.06;

    const yOf = (p) => padT + ((maxP - p) / (maxP - minP)) * priceH;
    const step = plotW / count;
    const candleW = Math.max(2, Math.min(12, step * 0.68));

    // Horizontal Grid + Right Price Axis
    ctx.strokeStyle = "#f1f5f9";
    ctx.lineWidth = 1;
    ctx.font = "11px Consolas, monospace";
    ctx.fillStyle = "#64748b";
    ctx.textAlign = "left";
    for (let g = 0; g <= 4; g++) {
      const y = padT + (priceH * g) / 4;
      const pv = maxP - ((maxP - minP) * g) / 4;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(padL + plotW, y);
      ctx.stroke();
      ctx.fillText(pv.toFixed(2), padL + plotW + 6, y + 4);
    }

    // Separator above volume
    ctx.strokeStyle = "#e2e8f0";
    ctx.beginPath();
    ctx.moveTo(padL, volTop - 6);
    ctx.lineTo(padL + plotW, volTop - 6);
    ctx.stroke();

    // Candles
    for (let i = 0; i < count; i++) {
      const b = slice[i];
      const cx = padL + i * step + step / 2;
      const isUp = b.close >= b.open;
      const color = isUp ? "#dc2626" : "#16a34a";

      // Wick
      ctx.strokeStyle = color;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(cx, yOf(b.high));
      ctx.lineTo(cx, yOf(b.low));
      ctx.stroke();

      // Body
      const yO = yOf(b.open);
      const yC = yOf(b.close);
      const bodyTop = Math.min(yO, yC);
      const bodyH = Math.max(1.5, Math.abs(yC - yO));
      if (isUp) {
        ctx.fillStyle = "#ffffff";
        ctx.fillRect(cx - candleW / 2, bodyTop, candleW, bodyH);
        ctx.strokeStyle = color;
        ctx.strokeRect(cx - candleW / 2, bodyTop, candleW, bodyH);
      } else {
        ctx.fillStyle = color;
        ctx.fillRect(cx - candleW / 2, bodyTop, candleW, bodyH);
      }
    }

    // Sub-chart: Volume + VOL MA5/10 OR MACD (12, 26, 9)
    if (this.subMode === "macd") {
      const difArr = this.macd?.dif || [];
      const deaArr = this.macd?.dea || [];
      const histArr = this.macd?.hist || [];
      let maxAbs = 0.05;
      for (let i = 0; i < count; i++) {
        const gi = startIdx + i;
        maxAbs = Math.max(maxAbs, Math.abs(difArr[gi] || 0), Math.abs(deaArr[gi] || 0), Math.abs(histArr[gi] || 0));
      }
      const midY = volTop + volH / 2;
      const yMacd = (v) => midY - (v / (maxAbs * 1.15)) * (volH / 2);

      // Zero axis
      ctx.save();
      ctx.strokeStyle = "#cbd5e1";
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(padL, midY);
      ctx.lineTo(padL + plotW, midY);
      ctx.stroke();
      ctx.restore();

      // Histogram bars
      for (let i = 0; i < count; i++) {
        const hv = histArr[startIdx + i] || 0;
        const cx = padL + i * step + step / 2;
        const yh = yMacd(hv);
        ctx.fillStyle = hv >= 0 ? "rgba(220, 38, 38, 0.55)" : "rgba(22, 163, 74, 0.55)";
        ctx.fillRect(cx - candleW / 2, Math.min(midY, yh), candleW, Math.max(1, Math.abs(yh - midY)));
      }

      // DIF (orange) & DEA (blue) curves — Chapter 3.1 A-share default
      for (const [arr, col] of [[difArr, "#f97316"], [deaArr, "#2563eb"]]) {
        ctx.strokeStyle = col;
        ctx.lineWidth = 1.25;
        ctx.beginPath();
        let started = false;
        for (let i = 0; i < count; i++) {
          const v = arr[startIdx + i];
          if (v == null) continue;
          const cx = padL + i * step + step / 2;
          if (!started) { ctx.moveTo(cx, yMacd(v)); started = true; }
          else ctx.lineTo(cx, yMacd(v));
        }
        ctx.stroke();
      }
      ctx.font = "600 10px Consolas, monospace";
      ctx.fillStyle = "#64748b";
      ctx.textAlign = "left";
      ctx.fillText("MACD(12,26,9)", padL + 2, volTop + 10);
    } else {
      for (let i = 0; i < count; i++) {
        const b = slice[i];
        const cx = padL + i * step + step / 2;
        const isUp = b.close >= b.open;
        const vh = Math.max(1, (b.volume / maxV) * volH);
        ctx.fillStyle = isUp ? "rgba(220, 38, 38, 0.42)" : "rgba(22, 163, 74, 0.42)";
        ctx.fillRect(cx - candleW / 2, volTop + volH - vh, candleW, vh);
      }
      // VOL MA5 (amber) & VOL MA10 (blue)
      for (const [key, col] of [["vma5", "#f59e0b"], ["vma10", "#2563eb"]]) {
        const arr = this.ma?.[key] || [];
        ctx.strokeStyle = col;
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        let started = false;
        for (let i = 0; i < count; i++) {
          const val = arr[startIdx + i];
          if (val == null) continue;
          const cx = padL + i * step + step / 2;
          const cy = volTop + volH - Math.min(volH, (val / maxV) * volH);
          if (!started) { ctx.moveTo(cx, cy); started = true; }
          else ctx.lineTo(cx, cy);
        }
        ctx.stroke();
      }
      ctx.font = "600 10px Consolas, monospace";
      ctx.fillStyle = "#64748b";
      ctx.textAlign = "left";
      ctx.fillText("VOL (黄MA5 / 蓝MA10)", padL + 2, volTop + 10);
    }

    // MA Lines (Chapter 3.1: MA5灰/MA10紫/MA20黄/MA30深蓝/MA60浅蓝)
    const maCfg = [
      { key: "ma5", color: "#6b7280" },
      { key: "ma10", color: "#9333ea" },
      { key: "ma20", color: "#eab308" },
      { key: "ma30", color: "#1d4ed8" },
      { key: "ma60", color: "#38bdf8" },
    ];
    for (const mc of maCfg) {
      const arr = this.ma[mc.key] || [];
      ctx.strokeStyle = mc.color;
      ctx.lineWidth = 1.3;
      ctx.beginPath();
      let started = false;
      for (let i = 0; i < count; i++) {
        const val = arr[startIdx + i];
        if (val == null) continue;
        const cx = padL + i * step + step / 2;
        const cy = yOf(val);
        if (!started) {
          ctx.moveTo(cx, cy);
          started = true;
        } else {
          ctx.lineTo(cx, cy);
        }
      }
      ctx.stroke();
    }

    // Dynamic Horizontal Price Lines (Calculator & Support/Resistance) with bidirectional anti-overlap
    // True price line position pl.y NEVER changes; only tagY shifts cleanly with a leader tick!
    const minTagY = padT + 10;
    const maxTagY = padT + priceH - 10;
    const tagGap = 19;
    const drawableLines = this.priceLines
      .filter((pl) => pl.price >= minP && pl.price <= maxP)
      .map((pl) => ({ ...pl, y: yOf(pl.price), tagY: Math.max(minTagY, Math.min(maxTagY, yOf(pl.price))) }))
      .sort((a, b) => a.y - b.y);

    // Forward pass (push down)
    for (let i = 1; i < drawableLines.length; i++) {
      if (drawableLines[i].tagY - drawableLines[i - 1].tagY < tagGap) {
        drawableLines[i].tagY = drawableLines[i - 1].tagY + tagGap;
      }
    }
    // Backward pass (clamp bottom & push up so bottom tags don't collide!)
    if (drawableLines.length) {
      const last = drawableLines[drawableLines.length - 1];
      if (last.tagY > maxTagY) last.tagY = maxTagY;
      for (let i = drawableLines.length - 2; i >= 0; i--) {
        if (drawableLines[i + 1].tagY - drawableLines[i].tagY < tagGap) {
          drawableLines[i].tagY = Math.max(minTagY, drawableLines[i + 1].tagY - tagGap);
        }
      }
    }

    for (const pl of drawableLines) {
      ctx.save();
      ctx.strokeStyle = pl.color;
      ctx.lineWidth = pl.bold ? 1.5 : 1.1;
      if (pl.dashed !== false) ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(padL, pl.y);
      ctx.lineTo(padL + plotW, pl.y);
      ctx.stroke();
      ctx.restore();

      const tagText = `${pl.label} ${pl.price.toFixed(2)}`;
      ctx.font = "600 10.5px sans-serif";
      const tw = ctx.measureText(tagText).width + 10;
      const tx = padL + plotW - tw - 4;
      const ty = Math.min(maxTagY, Math.max(minTagY, pl.tagY));
      // Leader connector from displaced label back to exact true price line y
      if (Math.abs(ty - pl.y) > 2) {
        ctx.save();
        ctx.strokeStyle = pl.color;
        ctx.lineWidth = 0.9;
        ctx.beginPath();
        ctx.moveTo(tx - 6, pl.y);
        ctx.lineTo(tx, ty);
        ctx.stroke();
        ctx.restore();
      }
      ctx.fillStyle = pl.color;
      ctx.beginPath();
      ctx.roundRect(tx, ty - 9, tw, 17, 4);
      ctx.fill();
      ctx.fillStyle = "#ffffff";
      ctx.fillText(tagText, tx + 5, ty + 3);
    }

    // Date ticks along bottom
    ctx.fillStyle = "#64748b";
    ctx.font = "11px Consolas, monospace";
    const tickStep = Math.max(1, Math.floor(count / 5));
    for (let i = 0; i < count; i += tickStep) {
      const cx = padL + i * step + step / 2;
      ctx.fillText(slice[i].date.slice(5), cx - 16, this.h - 6);
    }

    // Hover crosshair & HUD
    let displayIdx = count - 1;
    if (this.mouseX >= padL && this.mouseX <= padL + plotW && this.mouseY >= padT && this.mouseY <= this.h - padB) {
      const idx = Math.max(0, Math.min(count - 1, Math.floor((this.mouseX - padL) / step)));
      displayIdx = idx;
      const cx = padL + idx * step + step / 2;
      ctx.save();
      ctx.strokeStyle = "#94a3b8";
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(cx, padT);
      ctx.lineTo(cx, this.h - padB);
      if (this.mouseY <= padT + priceH) {
        ctx.moveTo(padL, this.mouseY);
        ctx.lineTo(padL + plotW, this.mouseY);
      }
      ctx.stroke();
      ctx.restore();
    }

    const gIdx = startIdx + displayIdx;
    const b = this.bars[gIdx];
    const prevB = gIdx > 0 ? this.bars[gIdx - 1] : b;
    const chg = prevB.close > 0 ? ((b.close / prevB.close - 1) * 100).toFixed(2) : "0.00";
    const chgCls = b.close >= prevB.close ? "up" : "down";
    const ma5 = this.ma.ma5?.[gIdx] ?? "-";
    const ma10 = this.ma.ma10?.[gIdx] ?? "-";
    const ma20 = this.ma.ma20?.[gIdx] ?? "-";
    const ma30 = this.ma.ma30?.[gIdx] ?? "-";
    const ma60 = this.ma.ma60?.[gIdx] ?? "-";
    const biasTxt = (mv) => {
      if (mv == null || mv === "-" || Number(mv) <= 0) return "";
      const p = ((b.close / Number(mv) - 1) * 100).toFixed(1);
      return `(${Number(p) >= 0 ? "+" : ""}${p}%)`;
    };
    if (this.hudEl) {
      this.hudEl.innerHTML = `
        <span><b>${b.date}</b></span>
        <span>开 <b class="num">${b.open.toFixed(2)}</b></span>
        <span>高 <b class="num up">${b.high.toFixed(2)}</b></span>
        <span>低 <b class="num down">${b.low.toFixed(2)}</b></span>
        <span>收 <b class="num ${chgCls}">${b.close.toFixed(2)} (${Number(chg) >= 0 ? "+" : ""}${chg}%)</b></span>
        <span style="color:#6b7280">MA5:${ma5}</span>
        <span style="color:#9333ea">MA10:${ma10}</span>
        <span style="color:#ca8a04">MA20:${ma20}${biasTxt(ma20)}</span>
        <span style="color:#1d4ed8">MA30:${ma30}</span>
        <span style="color:#0284c7">MA60:${ma60}${biasTxt(ma60)}</span>
      `;
    }
  }

  _renderIntraday(ctx) {
    const pts = this.intraday.points || [];
    const prevClose = this.intraday.prev_close || (pts[0] ? pts[0].price : 0);
    if (!pts.length || prevClose <= 0) {
      this._drawEmpty(ctx, "暂无分时数据");
      return;
    }

    const padL = 56, padR = 56, padT = 16, padB = 22;
    const plotW = this.w - padL - padR;
    const priceH = Math.floor((this.h - padT - padB) * 0.72);
    const volTop = padT + priceH + 14;
    const volH = this.h - volTop - padB;

    let maxDev = prevClose * 0.015;
    let maxV = 1;
    for (const p of pts) {
      maxDev = Math.max(maxDev, Math.abs(p.price - prevClose), Math.abs(p.vwap - prevClose));
      if (p.volume > maxV) maxV = p.volume;
    }
    // Include nearby buy/stop lines on intraday chart if within ±8% of prevClose
    for (const pl of this.priceLines) {
      const dev = Math.abs(pl.price - prevClose);
      if (dev <= prevClose * 0.06 && (pl.label === "计划买价" || pl.label === "尾盘软止损")) {
        maxDev = Math.max(maxDev, dev);
      }
    }
    const maxP = prevClose + maxDev * 1.12;
    const minP = prevClose - maxDev * 1.12;
    const yOf = (p) => padT + ((maxP - p) / (maxP - minP)) * priceH;

    const isFiveDay = Array.isArray(this.intraday.day_breaks) && this.intraday.day_breaks.length > 1;
    const totalSlots = isFiveDay ? Math.max(pts.length, 2) : Math.max(242, pts.length);
    const xOf = (i) => padL + (i / Math.max(1, totalSlots - 1)) * plotW;

    // Grid & Symmetric % Axis
    ctx.strokeStyle = "#f1f5f9";
    ctx.lineWidth = 1;
    ctx.font = "11px Consolas, monospace";
    for (let g = 0; g <= 4; g++) {
      const y = padT + (priceH * g) / 4;
      const pv = maxP - ((maxP - minP) * g) / 4;
      const pct = ((pv / prevClose - 1) * 100).toFixed(2);
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(padL + plotW, y);
      ctx.stroke();

      const col = pv > prevClose + 0.001 ? "#dc2626" : pv < prevClose - 0.001 ? "#16a34a" : "#64748b";
      ctx.fillStyle = col;
      ctx.textAlign = "right";
      ctx.fillText(pv.toFixed(2), padL - 6, y + 4);
      ctx.textAlign = "left";
      ctx.fillText(`${Number(pct) >= 0 ? "+" : ""}${pct}%`, padL + plotW + 6, y + 4);
    }

    // 5-day vertical day separators
    if (isFiveDay) {
      ctx.save();
      ctx.strokeStyle = "#cbd5e1";
      ctx.setLineDash([3, 3]);
      for (let d = 1; d < this.intraday.day_breaks.length; d++) {
        const bx = xOf(this.intraday.day_breaks[d].index);
        ctx.beginPath();
        ctx.moveTo(bx, padT);
        ctx.lineTo(bx, volTop + volH);
        ctx.stroke();
      }
      ctx.restore();
    }

    // 0% Prev Close Dashed Line
    const yZero = yOf(prevClose);
    ctx.save();
    ctx.strokeStyle = "#94a3b8";
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(padL, yZero);
    ctx.lineTo(padL + plotW, yZero);
    ctx.stroke();
    ctx.restore();

    // Area fill under price
    ctx.beginPath();
    for (let i = 0; i < pts.length; i++) {
      const x = xOf(i), y = yOf(pts[i].price);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.lineTo(xOf(pts.length - 1), padT + priceH);
    ctx.lineTo(xOf(0), padT + priceH);
    ctx.closePath();
    const grad = ctx.createLinearGradient(0, padT, 0, padT + priceH);
    grad.addColorStop(0, "rgba(37, 99, 235, 0.14)");
    grad.addColorStop(1, "rgba(37, 99, 235, 0.01)");
    ctx.fillStyle = grad;
    ctx.fill();

    // v1.9.0 Predicted Band (translucent light blue) & Dashed Curve (blue-purple) — strictly dashed!
    if (!isFiveDay && Array.isArray(this.prediction) && this.prediction.length >= 2) {
      const slotOf = (hhmm) => {
        const h = parseInt(hhmm.slice(0, 2), 10) || 9;
        const m = parseInt(hhmm.slice(3, 5), 10) || 30;
        const mins = h * 60 + m;
        if (mins <= 570) return 0;
        if (mins <= 690) return mins - 570;
        if (mins < 780) return 120;
        return Math.min(240, 120 + (mins - 780));
      };
      ctx.save();
      ctx.beginPath();
      this.prediction.forEach((pt, idx) => {
        const px = xOf(slotOf(pt.time));
        const py = yOf(pt.high);
        if (idx === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      });
      for (let i = this.prediction.length - 1; i >= 0; i--) {
        const pt = this.prediction[i];
        ctx.lineTo(xOf(slotOf(pt.time)), yOf(pt.low));
      }
      ctx.closePath();
      ctx.fillStyle = "rgba(59, 130, 246, 0.14)";
      ctx.fill();

      ctx.strokeStyle = "#6366f1";
      ctx.lineWidth = 1.8;
      ctx.setLineDash([6, 4]);
      ctx.beginPath();
      this.prediction.forEach((pt, idx) => {
        const px = xOf(slotOf(pt.time));
        const py = yOf(pt.pred);
        if (idx === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      });
      ctx.stroke();
      ctx.restore();
    }

    // VWAP Yellow Line (分时均价黄线)
    ctx.strokeStyle = "#f59e0b";
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    for (let i = 0; i < pts.length; i++) {
      const x = xOf(i), y = yOf(pts[i].vwap);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.stroke();

    // Price Blue Line
    ctx.strokeStyle = "#2563eb";
    ctx.lineWidth = 1.8;
    ctx.beginPath();
    for (let i = 0; i < pts.length; i++) {
      const x = xOf(i), y = yOf(pts[i].price);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.stroke();

    // Overlay calculator reference lines on intraday/5-day chart when in visible price band
    const intraLines = this.priceLines
      .filter((pl) => pl.price >= minP && pl.price <= maxP)
      .map((pl) => ({ ...pl, y: yOf(pl.price), tagY: yOf(pl.price) }))
      .sort((a, b) => a.y - b.y);
    for (let i = 1; i < intraLines.length; i++) {
      if (intraLines[i].tagY - intraLines[i - 1].tagY < 18) {
        intraLines[i].tagY = intraLines[i - 1].tagY + 18;
      }
    }
    for (const pl of intraLines) {
      ctx.save();
      ctx.strokeStyle = pl.color;
      ctx.lineWidth = pl.bold ? 1.3 : 1.0;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(padL, pl.y);
      ctx.lineTo(padL + plotW, pl.y);
      ctx.stroke();
      ctx.restore();

      const tagText = `${pl.label} ${pl.price.toFixed(2)}`;
      ctx.font = "600 10px sans-serif";
      const tw = ctx.measureText(tagText).width + 8;
      const tx = padL + plotW - tw - 4;
      const ty = Math.min(padT + priceH - 9, Math.max(padT + 9, pl.tagY));
      ctx.fillStyle = pl.color;
      ctx.beginPath();
      ctx.roundRect(tx, ty - 8, tw, 16, 4);
      ctx.fill();
      ctx.fillStyle = "#ffffff";
      ctx.textAlign = "left";
      ctx.fillText(tagText, tx + 4, ty + 3);
    }

    // Minute Volume Bars
    const vw = Math.max(1.0, plotW / totalSlots - (isFiveDay ? 0.1 : 0.5));
    for (let i = 0; i < pts.length; i++) {
      const prevP = i > 0 ? pts[i - 1].price : prevClose;
      const isUp = pts[i].price >= prevP;
      const vh = Math.max(1, (pts[i].volume / maxV) * volH);
      ctx.fillStyle = isUp ? "rgba(220, 38, 38, 0.5)" : "rgba(22, 163, 74, 0.5)";
      ctx.fillRect(xOf(i) - vw / 2, volTop + volH - vh, vw, vh);
    }

    // Time / Date Labels
    ctx.fillStyle = "#64748b";
    ctx.textAlign = "center";
    if (isFiveDay) {
      const breaks = this.intraday.day_breaks;
      for (let d = 0; d < breaks.length; d++) {
        const startI = breaks[d].index;
        const endI = d + 1 < breaks.length ? breaks[d + 1].index : totalSlots - 1;
        const midI = Math.floor((startI + endI) / 2);
        ctx.fillText(breaks[d].date, xOf(midI), this.h - 6);
      }
    } else {
      const labels = [
        [0, "09:30"],
        [Math.floor(totalSlots * 0.25), "10:30"],
        [Math.floor(totalSlots * 0.5), "11:30/13:00"],
        [Math.floor(totalSlots * 0.75), "14:00"],
        [totalSlots - 1, "15:00"],
      ];
      for (const [idx, txt] of labels) {
        ctx.fillText(txt, xOf(idx), this.h - 6);
      }
    }

    // Hover point
    let showIdx = pts.length - 1;
    if (this.mouseX >= padL && this.mouseX <= padL + plotW) {
      const ratio = (this.mouseX - padL) / plotW;
      showIdx = Math.max(0, Math.min(pts.length - 1, Math.round(ratio * (totalSlots - 1))));
      const cx = xOf(showIdx);
      ctx.save();
      ctx.strokeStyle = "#94a3b8";
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(cx, padT);
      ctx.lineTo(cx, this.h - padB);
      ctx.stroke();
      ctx.restore();
    }

    const pt = pts[showIdx];
    const chg = ((pt.price / prevClose - 1) * 100).toFixed(2);
    const above = pt.price >= pt.vwap;
    if (this.hudEl) {
      this.hudEl.innerHTML = `
        <span>时间 <b>${pt.time}</b></span>
        <span>现价 <b class="num ${pt.price >= prevClose ? "up" : "down"}">${pt.price.toFixed(2)} (${Number(chg) >= 0 ? "+" : ""}${chg}%)</b></span>
        <span style="color:#d97706">均价黄线 <b class="num">${pt.vwap.toFixed(2)}</b></span>
        <span class="badge ${above ? "badge-green" : "badge-gray"}">${above ? "站稳黄线上方" : "位于黄线下方"}</span>
        <span class="muted">${isFiveDay ? "近5日分时" : (this.intraday.is_live ? "实时分时" : "演示分时")}</span>
      `;
    }
  }

  _drawEmpty(ctx, text) {
    ctx.fillStyle = "#64748b";
    ctx.font = "14px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(text, this.w / 2, this.h / 2);
  }
}

window.AStockChart = AStockChart;
