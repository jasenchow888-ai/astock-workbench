const quantResearch = (() => {
  const TARGETS = {
    open_1d: "下一交易日开盘",
    close_1d: "下一交易日收盘",
    close_3d: "第三个交易日收盘",
    high_1d: "下一交易日最高",
    low_1d: "下一交易日最低",
  };
  const MODELS = {
    persistence: "沿用收盘价（基准）",
    momentum: "短期动量",
    mean_reversion: "均值回归",
    ridge: "岭回归",
    knn: "近邻模型",
    median_trees: "分位数树",
  };
  const GROUPS = {
    near_low_rising_ma_low_volume: "近五日低点＋均线上升＋缩量",
    near_low_rising_ma_other_volume: "近五日低点＋均线上升＋其余量能",
    near_low_no_rising_ma: "近五日低点＋均线未上升",
    outside_near_low: "其他位置",
  };
  const FILES = {
    development: "development.json",
    final: "final.json",
    receipt: "final-opened.json",
  };
  const IDENTITY = ["protocol", "cohort", "archive_sha256", "manifest_sha256", "code_sha256"];
  const MAX_FILE_BYTES = 12 * 1024 * 1024;
  const byId = (id) => document.getElementById(id);
  const number = new Intl.NumberFormat("zh-CN");
  const count = (n) => Number.isSafeInteger(n) && n >= 0 ? number.format(n) : "—";
  const decimal = (n, precision = 4) => Number.isFinite(n) ? n.toFixed(precision) : "—";
  const percent = (n) => Number.isFinite(n) ? (100 * n).toFixed(2) + "%" : "—";
  const points = (n) => Number.isFinite(n) ? (100 * n).toFixed(2) : "—";
  const validDate = (d) => typeof d === "string" && /^\d{4}-\d{2}-\d{2}$/.test(d);
  const range = (dates) => Array.isArray(dates) && dates.length === 2 && dates.every(validDate)
    ? dates.join(" 至 ") : "—";

  let result;
  let request = 0;
  let loading = false;

  function cell(parent, tag, content) {
    const node = document.createElement(tag);
    node.textContent = content;
    parent.append(node);
    return node;
  }

  function table(id, headings, rows) {
    const data = byId(id);
    data.replaceChildren();
    const head = data.createTHead().insertRow();
    headings.forEach((value) => { cell(head, "th", value).scope = "col"; });
    const body = data.createTBody();
    for (const [label, ...values] of rows) {
      const row = body.insertRow();
      cell(row, "th", label).scope = "row";
      values.forEach((value) => cell(row, "td", value));
    }
  }

  async function checkResults(raw) {
    const { development, final, receipt } = raw;
    const dev = JSON.parse(development);
    const coverage = dev?.coverage;
    const targets = Object.keys(TARGETS).filter((key) => dev?.targets?.[key]?.development?.persistence);
    if (dev?.protocol !== "v110-daily-pilot-1" || dev.research_only !== true || !targets.length ||
        !Array.isArray(coverage?.eligible_codes) || !coverage.coverage_by_symbol ||
        !validDate(coverage.calendar_first) || !validDate(coverage.calendar_last) ||
        !Array.isArray(dev.development_folds) || !dev.development_folds.length) {
      throw new Error("开发期结果格式无效，请选择量化研究工具生成的 development.json。");
    }
    if (final === undefined && receipt === undefined) return { dev, targets };
    if (typeof final !== "string" || typeof receipt !== "string") {
      throw new Error("查看独立终测时，请同时选择 development.json、final.json 和 final-opened.json。");
    }
    const test = JSON.parse(final);
    const seal = JSON.parse(receipt);
    if (!test?.research_only || !test.targets || !Array.isArray(test.event_study?.holdout) ||
        !Array.isArray(test.event_study?.holdout_same_day_comparison) ||
        range(test.fold?.test) === "—" ||
        IDENTITY.some((key) => typeof dev[key] !== "string" || test[key] !== dev[key] || seal?.[key] !== dev[key])) {
      throw new Error("终测、收据和开发结果的研究标识不一致。");
    }
    const bytes = new TextEncoder().encode(development);
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    const hash = [...digest].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    if (hash !== seal.development_sha256) {
      throw new Error("开发结果与终测收据的校验值不一致，请使用同一批原始结果文件。");
    }
    return { dev, test, targets };
  }

  function renderFacts(coverage) {
    const cards = byId("researchFacts");
    cards.replaceChildren();
    const symbols = coverage.eligible_codes;
    const tradingDays = coverage.calendar_sessions;
    const availableBars = symbols.reduce((sum, code) => {
      const n = coverage.coverage_by_symbol[code]?.positive_volume;
      return sum + (Number.isSafeInteger(n) && n >= 0 ? n : 0);
    }, 0);
    const expectedBars = tradingDays * symbols.length;
    const facts = [
      ["日线日期", range([coverage.calendar_first, coverage.calendar_last])],
      ["纳入股票 / 登记编号", count(symbols.length) + " / " + count(coverage.registered_codes)],
      ["有效股票日线 / 样本覆盖", count(availableBars) + " / " + percent(expectedBars > 0 ? availableBars / expectedBars : null)],
      ["归档日线（含指数与预热期）", count(coverage.archive_bars)],
    ];
    for (const [label, value] of facts) {
      const card = document.createElement("div");
      cell(card, "dt", label);
      cell(card, "dd", value);
      cards.append(card);
    }
  }

  function renderModels() {
    const { dev, test } = result;
    const target = byId("researchTarget").value;
    const threshold = byId("researchThreshold").value;
    const stage = byId("researchStage");
    const final = test?.targets?.[target]?.metrics;
    stage.options[0].disabled = !final;
    if (!final) stage.value = "development";
    const independent = stage.value === "final";
    const research = dev.targets[target];
    const baseline = (independent ? final : research.development)?.persistence;
    const metrics = independent ? final : research.development;
    const selected = research.selected_pre_holdout;
    const intervals = dev.development_folds;
    const trials = independent ? test.targets[target].trials : research.trials;
    byId("researchRange").textContent = independent
      ? "独立终测 " + range(test.fold.test) + " · 比较基准与开发期选定模型"
      : "开发期 " + range([intervals[0]?.test?.[0], intervals.at(-1)?.test?.[1]]) +
        " · " + count(intervals.length) + " 个前推窗口";
    const rank = Object.keys(MODELS).filter((key) => metrics?.[key]?.predictions > 0);
    rank.sort((a, b) => metrics[a].mae_yuan - metrics[b].mae_yuan);
    const rows = rank.map((model) => {
      const m = metrics[model];
      return [
        MODELS[model] + (model === selected && model !== "persistence" ? "（开发期选定）" : ""),
        count(m.predictions), count(m.valid_days), percent(m.predictable_fraction),
        decimal(m.mae_yuan), decimal(m.rmse_yuan), percent(m.skill),
        percent(m.hit_yuan?.[threshold]), percent(m.interval_coverage), decimal(m.mean_width_yuan),
        percent(m.direction_accuracy), decimal(m.brier_three_class),
      ];
    });
    table("researchModels",
      ["模型", "样本", "交易日", "可评估覆盖", "MAE（元）", "RMSE（元）", "较基准改善",
        "≤ " + threshold + " 元", "区间覆盖", "均宽（元）", "方向准确率", "Brier"], rows);
    const comparison = byId("researchComparison");
    const chosen = metrics?.[selected];
    if (!rank.length) {
      comparison.textContent = "该评估阶段没有可评分样本。";
    } else if (selected === "persistence" && baseline) {
      comparison.textContent = "开发期选择保留收盘价不变基准。此阶段基准平均误差 " +
        decimal(baseline.mae_yuan) + " 元。";
    } else if (chosen && baseline && Object.hasOwn(MODELS, selected)) {
      comparison.textContent = MODELS[selected] + "平均误差 " + decimal(chosen.mae_yuan) + " 元，基准为 " +
        decimal(baseline.mae_yuan) + " 元。误差在 " + threshold + " 元内的比例为 " +
        percent(chosen.hit_yuan?.[threshold]) + "，基准为 " + percent(baseline.hit_yuan?.[threshold]) + "。";
      if (Number.isFinite(chosen.hit_yuan?.[threshold]) && Number.isFinite(baseline.hit_yuan?.[threshold]) && chosen.hit_yuan[threshold] < baseline.hit_yuan[threshold]) {
        comparison.textContent += " 在所选误差门槛下模型命中率低于基准；平均误差改善不代表每笔更准。";
      }
      comparison.textContent += " 预测精度、区间覆盖与实际扣费交易收益分别评价。";
    } else {
      comparison.textContent = "";
    }
    const notable = new Set(["persistence", selected]);
    const windows = Array.isArray(trials) ? trials.filter((row) =>
      notable.has(row?.model) && Object.hasOwn(MODELS, row?.model)) : [];
    table("researchWindows", ["模型 / 测试窗口", "样本", "MAE（元）", "区间均宽（元）", "方向准确率"],
      windows.map((row) => [MODELS[row.model] + " · " + range(row.dates?.test), count(row.test),
        decimal(row.metrics?.mae_yuan), decimal(row.metrics?.mean_width_yuan), percent(row.metrics?.direction_accuracy)]));
    byId("researchWindowDetails").hidden = !windows.length;
    byId("researchWindowDetails").open = false;

    const regime = rank.flatMap((model) => {
      const grouped = metrics[model].market_context || {};
      return ["other_market_volatility", "high_market_volatility"].map((key) => {
        const part = grouped[key];
        const description = key === "high_market_volatility" ? "高波动" : "其他波动";
        return [MODELS[model] + " · " + description, count(part?.predictions ?? 0),
          decimal(part?.mae_yuan), percent(part?.interval_coverage), decimal(part?.mean_width_yuan)];
      });
    });
    table("researchRegime", ["模型 / 市场环境", "样本", "MAE（元）", "区间覆盖", "均宽（元）"], regime);
    byId("researchRegimeDetails").hidden = !regime.length;
    byId("researchRegimeDetails").open = false;
  }

  function renderEvents() {
    const horizon = Number(byId("researchHorizon").value);
    const events = result.test?.event_study;
    byId("researchHorizon").disabled = !events;
    const note = byId("researchEventsNote");
    const rows = events?.holdout.filter((event) => event?.days_ahead === horizon && Object.hasOwn(GROUPS, event.group)) || [];
    const pair = events?.holdout_same_day_comparison.find((event) => event?.days_ahead === horizon);
    if (!events) {
      note.textContent = "打开独立终测结果后可看触价研究。";
    } else if (!pair?.matched_signal_days) {
      note.textContent = "该期限没有足够的同日对照样本。";
    } else {
      const confidence = pair.block_ci_95;
      const limits = Array.isArray(confidence) && confidence.length === 2 && confidence.every(Number.isFinite);
      note.textContent = "缩量组与其他量能组在 " + count(pair.matched_signal_days) + " 个同日比较。" +
        "+1% 触价率差为 " + points(pair.mean_same_day_difference) + " 个百分点。" +
        (limits ? "95% 区间为 " + points(confidence[0]) + " 至 " + points(confidence[1]) + " 个百分点。" : "") +
        (limits && confidence[0] <= 0 && confidence[1] >= 0 ? "现有证据无法确定缩量提高触价率。" : "");
    }
    table("researchEvents", ["股票分组", "有效样本", "信号日", "触及 +1%", "触及 +2%", "下行波动 P10"],
      rows.map((row) => [GROUPS[row.group], count(row.valid), count(row.independent_dates),
        percent(row.touch_plus_1pct), percent(row.touch_plus_2pct), percent(row.p10_adverse_excursion)]));
  }

  function render(source) {
    const target = byId("researchTarget");
    target.replaceChildren(...result.targets.map((key) => new Option(TARGETS[key], key)));
    byId("researchStage").value = result.test ? "final" : "development";
    byId("researchSource").textContent = source;
    byId("researchResults").hidden = false;
    renderFacts(result.dev.coverage);
    renderModels();
    renderEvents();
  }

  async function load(read, source) {
    const run = ++request;
    loading = true;
    byId("researchStatus").textContent = "正在读取和核对研究结果…";
    try {
      const next = await checkResults(await read());
      if (run !== request) return;
      result = next;
      render(source);
      byId("researchStatus").textContent = "";
    } catch (error) {
      if (run !== request) return;
      byId("researchStatus").textContent = error instanceof SyntaxError
        ? "JSON 文件有误，请选用完整的原始研究结果。" : (error?.message || "读取研究结果失败。");
      if (!result) byId("researchSource").textContent = "研究结果未载入";
    } finally {
      if (run === request) {
        loading = false;
        byId("researchReset").hidden = source === "内置日线样本" && !byId("researchStatus").textContent;
      }
    }
  }

  function loadBuiltIn() {
    return load(async () => Object.fromEntries(await Promise.all(
      Object.keys(FILES).map(async (key) => {
        const response = await fetch("/api/quant-research/" + key);
        if (!response.ok) throw new Error("内置结果读取失败。请恢复内置结果重试，或打开本地结果。");
        return [key, await response.text()];
      })
    )), "内置日线样本");
  }

  const input = byId("researchImport");
  input.title = "可单选 development.json，也可同时选开发结果、终测和终测收据";
  input.addEventListener("change", () => {
    const chosen = Array.from(input.files);
    input.value = "";
    if (!chosen.length) return;
    load(async () => {
      const find = (name) => chosen.find((file) => file.name === name);
      if (!(chosen.length === 1 && find(FILES.development)) &&
          !(chosen.length === 3 && Object.values(FILES).every(find))) {
        throw new Error("请选择 development.json，或同时选择它、final.json 和 final-opened.json。");
      }
      const entries = [];
      for (const [key, name] of Object.entries(FILES)) {
        const file = find(name);
        if (!file) continue;
        if (file.size > MAX_FILE_BYTES) throw new Error("文件超过 12 MB，请打开研究工具导出的汇总结果。");
        entries.push([key, await file.text()]);
      }
      return Object.fromEntries(entries);
    }, "本地研究结果");
  });

  ["researchTarget", "researchStage", "researchThreshold"].forEach((id) =>
    byId(id).addEventListener("change", renderModels));
  byId("researchHorizon").addEventListener("change", renderEvents);
  byId("researchReset").addEventListener("click", loadBuiltIn);

  let minuteImportRequest=0;
  byId("minuteStudyImport").addEventListener("change", async (event) => {
    const file=event.target.files?.[0];
    event.target.value="";
    if (!file) return;
    const run=++minuteImportRequest;
    const status=byId("minuteStudyStatus");
    byId("minuteStudyTable").replaceChildren();
    try {
      if(file.size>MAX_FILE_BYTES) throw new Error("文件超过12 MB");
      const d=JSON.parse(await file.text());
      if(run!==minuteImportRequest) return;
      if(d?.protocol!=="minute-date-holdout-v1" || d.research_only!==true ||
         !["data_insufficient","retrospective_holdout"].includes(d.status) ||
         !d.horizons || typeof d.horizons!=="object") throw new Error("不是分钟研究工具的有效结果");
      const names={persistence:"现价不变（基准）",ewma_log_return:"EWMA",momentum_reversion:"动量回归",kalman_local_trend:"卡尔曼局部趋势",ridge:"岭回归"};
      const rows=[];
      for(const h of ["1","3","5","15","30","60"]){
        const metrics=d.horizons[h]?.results;
        if(!Array.isArray(metrics)) continue;
        for(const m of metrics.slice(0,10)){
          if(!m || !Object.hasOwn(names,m.model) || ![.8,.9].includes(m.target_coverage)) continue;
          rows.push([h+"分 · "+names[m.model],percent(m.target_coverage),count(m.samples),count(m.days),decimal(m.mae),decimal(m.rmse),percent(m.skill),percent(m.hit_yuan?.["0.01"]),percent(m.hit_yuan?.["0.03"]),percent(m.direction_accuracy),percent(m.coverage),decimal(m.width),decimal(m.interval_score)]);
        }
      }
      const modeTag=d.streaming_partitioned?`流式分批(${count(d.batches)}批) · `:"";
      status.textContent=`本地导入 · ${modeTag}未独立验证；${count(d.symbols)} 只股，${count(d.dates)} 个交易日，完整股票日 ${count(d.accepted_stock_days)}，不完整 ${count(d.rejected_stock_days)}。日期 ${range(d.date_range)}。`+(rows.length ? " 历史留出对照，非独立终测。" : " 数据不足，尚无可评估结果（至少30训练、10校准、10测试交易日）。");
      if(rows.length) table("minuteStudyTable",["周期 / 模型","校准目标","样本","交易日","MAE 元","RMSE 元","Skill","≤0.01元","≤0.03元","方向","区间覆盖","均宽 元","区间评分"],rows);
    } catch(e) { if(run===minuteImportRequest)status.textContent="导入失败："+e.message; }
  });
  let _lbCohort = "forward_2027";
  let _lbFeatureMode = "";
  let _lbHorizon = "";
  let _lbWindowDays = "";

  function _fmtSignedPct(val) {
    if (!Number.isFinite(val)) return "—";
    const pct = val * 100;
    return `${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%`;
  }

  function _fmtSignedPts(val) {
    if (!Number.isFinite(val)) return "—";
    const pts = val * 100;
    return `${pts >= 0 ? "+" : ""}${pts.toFixed(2)} 个百分点`;
  }

  function _fmtPermP(p) {
    if (!Number.isFinite(p)) return "—";
    if (p <= 0 || p < 0.001) return "p < 0.001（有限次置换检验四舍五入，非数学绝对为 0）";
    return `p = ${p.toFixed(4)}`;
  }

  function _renderMilestoneMini(ms) {
    const pct = Math.max(0, Math.min(100, Number(ms.pct || 0)));
    return `<div style="margin-bottom:5px">
      <div style="display:flex;justify-content:space-between;font-size:11.5px;gap:6px">
        <span><b>${ms.title}</b></span>
        <span class="num"><b>${ms.current}/${ms.target}</b> ${ms.unit} (${pct.toFixed(1)}%) ${ms.reached ? "✅" : ""}</span>
      </div>
      <div style="height:5px;background:#e2e8f0;border-radius:999px;overflow:hidden;margin-top:2px">
        <div style="width:${pct}%;height:100%;background:${ms.reached ? "#16a34a" : "#2563eb"}"></div>
      </div>
    </div>`;
  }

  const _mkTbl = (head, rows) => {
    const ths = head.map((h) => `<th>${h}</th>`).join("");
    const trs = rows.map((r) => `<tr>${r.map((v, i) => (i === 0 ? `<th>${v}</th>` : `<td>${v}</td>`)).join("")}</tr>`).join("");
    return `<div class="table-wrap"><table><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table></div>`;
  };

  async function loadForward2027Section() {
    const box = byId("quantForward2027Card");
    if (!box) return;
    try {
      const qs = new URLSearchParams({ cohort: _lbCohort });
      if (_lbFeatureMode) qs.set("feature_mode", _lbFeatureMode);
      if (_lbHorizon) qs.set("horizon", _lbHorizon);
      if (_lbWindowDays) qs.set("window_days", _lbWindowDays);
      const [lbRes, fdRes] = await Promise.all([
        fetch("/api/models/leaderboard?" + qs.toString()).then((r) => (r.ok ? r.json() : null)),
        fetch("/api/operations/forecast-dashboard").then((r) => (r.ok ? r.json() : null)),
      ]);
      if (!lbRes) {
        box.innerHTML = "<p class='muted'>无法读取 2027 前向模型排行榜。</p>";
        return;
      }

      const bundle = lbRes.bundle || {};
      const dep = lbRes.dependency_check || {};
      const excl = lbRes.excluded_counts || {};
      const cov = lbRes.coverage_summary || {};
      const coh = lbRes.cohorts_summary || {};
      const c27 = coh.forward_2027 || {};
      const c26 = coh.historical_2026 || {};
      const fw = fdRes?.forward_2027 || {};
      const mp = fdRes?.minute_archive_progress || {};
      const rt = fdRes?.runtime_env || {};

      const exclItems = Object.entries(excl).filter(([, v]) => Number(v) > 0);
      const exclTxt = exclItems.length
        ? exclItems.map(([k, v]) => `${k}=${v}`).join(" / ")
        : "0（无排除异常）";

      const lcMap = {
        baseline: "永久基准",
        insufficient_days: "数据不足(<20日)",
        preliminary_watch: "初步观察(20~29日)",
        candidate_watch: "候选观察(≥30日)",
        candidate_verified: "候选达标(仅研究)",
        demoted: "表现退化/降级",
      };

      const liveRows = (lbRes.rows || []).map((r) => {
        const ci = Array.isArray(r.skill_95ci_day_block) && r.skill_95ci_day_block.length === 2
          ? `[${_fmtSignedPct(r.skill_95ci_day_block[0])}, ${_fmtSignedPct(r.skill_95ci_day_block[1])}]`
          : "样本日不足";
        const hitsAbs = r.hit_1c != null
          ? `${percent(r.hit_1c)} / ${percent(r.hit_3c)} / ${percent(r.hit_5c)} / ${percent(r.hit_10c)}`
          : "—";
        const hitsRel = r.rel_hit_050 != null
          ? `≤0.5% ${percent(r.rel_hit_050)} · ≤1% ${percent(r.rel_hit_100)}`
          : "—";
        const bandTxt = r.cov80 != null
          ? `80%: ${percent(r.cov80)} (宽${decimal(r.mean_width80, 2)} · 固${r.fixed_cov80 != null ? percent(r.fixed_cov80) : "—"})<br>90%: ${percent(r.cov90)}`
          : "—";
        return [
          `<b>${r.horizon} · ${r.model_name}</b><div class="muted" style="font-size:11px">${r.feature_mode || "--"} · ${r.bundle_version || ""}</div>`,
          `${r.prediction_coverage_pct != null ? decimal(r.prediction_coverage_pct, 1) + "%" : "—"}<div class="muted" style="font-size:11px">冻${count(r.total_frozen)} / 待核${count(r.missing_retry_n)}</div>`,
          `${count(r.paired_days)} 天<div class="muted" style="font-size:11px">核验 ${count(r.verified_n)} 条</div>`,
          r.mae != null ? `${decimal(r.mae, 4)}<div class="muted" style="font-size:11px">RMSE ${decimal(r.rmse, 4)}</div>` : "待到期",
          r.skill != null ? `<b>${_fmtSignedPct(r.skill)}</b><div class="muted" style="font-size:11px">95% CI ${ci}</div>` : "待核",
          `<div style="font-size:11px">${hitsAbs}</div><div class="muted" style="font-size:10.5px">${hitsRel}</div>`,
          `<div style="font-size:11px">${bandTxt}</div>`,
          r.interval_score_80 != null ? decimal(r.interval_score_80, 4) : "—",
          `<span class="badge ${r.lifecycle === "candidate_verified" ? "badge-green" : r.lifecycle === "demoted" ? "badge-red" : "badge-gray"}">${lcMap[r.lifecycle] || r.lifecycle || "观察中"}</span>`,
        ];
      });

      const modelChips = Object.values(rt.models || {}).map((m) =>
        `<span class="badge ${m.active ? "badge-green" : "badge-red"}">${m.short_name || m.model_name}: ${m.active ? "已激活" : "未激活"}</span>`
      ).join(" ");

      box.innerHTML = `
        <div class="card-head research-toolbar" style="margin-bottom:8px">
          <div>
            <h2 class="card-title">A. 2027 真实前向模型成绩（正式前向协议：${lbRes.protocol_version || "2027-forward-protocol-v1"}）</h2>
            <p class="muted" style="font-size:12px">默认优先展示 2027 正式前向队列（与 2026 历史复核严格隔离）；不同周期、17f/18f 特征模式与模型版本分列评分，绝不混评。</p>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
            <span class="badge ${rt.all_4_models_active ? "badge-green" : "badge-yellow"}">Py ${rt.python_version || "--"} · ${rt.quant_env_status || "待检"}</span>
            ${modelChips}
          </div>
        </div>

        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:10px;margin-bottom:10px">
          <div style="border:1px solid #e2e8f0;border-radius:8px;padding:9px 10px;background:#fafcff">
            <div style="font-weight:700;font-size:12.5px;margin-bottom:5px">2027 前向交易日积累进度（绝不以条数冒充天数）</div>
            ${(fw.milestones || []).map(_renderMilestoneMini).join("")}
          </div>
          <div style="border:1px solid #e2e8f0;border-radius:8px;padding:9px 10px;background:#fafcff">
            <div style="font-weight:700;font-size:12.5px;margin-bottom:5px">真实分钟库积累进度 &amp; 分组概览</div>
            ${(mp.milestones || []).map(_renderMilestoneMini).join("")}
            <div class="muted" style="font-size:11px;margin-top:4px">
              2027前向：冻 ${count(c27.frozen_n)} / 核 ${count(c27.verified_n)}（${count(c27.distinct_days)}交易日）｜
              2026复核：冻 ${count(c26.frozen_n)} / 核 ${count(c26.verified_n)}（${count(c26.distinct_days)}交易日）
            </div>
          </div>
        </div>

        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px;padding:8px 10px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;font-size:12px">
          <label>队列
            <select id="qrCohortSel" onchange="quantResearch.setLeaderboardFilter('cohort', this.value)">
              <option value="forward_2027" ${_lbCohort === "forward_2027" ? "selected" : ""}>2027 正式前向 (forward_2027)</option>
              <option value="historical_2026" ${_lbCohort === "historical_2026" ? "selected" : ""}>2026 历史复核 (historical_2026)</option>
              <option value="all" ${_lbCohort === "all" ? "selected" : ""}>全部合并对照 (all)</option>
            </select>
          </label>
          <label>特征模式
            <select id="qrFeatureSel" onchange="quantResearch.setLeaderboardFilter('feature_mode', this.value)">
              <option value="" ${!_lbFeatureMode ? "selected" : ""}>全部特征模式</option>
              <option value="full_18f" ${_lbFeatureMode === "full_18f" ? "selected" : ""}>完整 18 特征 (full_18f)</option>
              <option value="degraded_17f_nobreadth" ${_lbFeatureMode === "degraded_17f_nobreadth" ? "selected" : ""}>降级 17 特征 (degraded_17f_nobreadth)</option>
            </select>
          </label>
          <label>预测目标
            <select id="qrHorizonSel" onchange="quantResearch.setLeaderboardFilter('horizon', this.value)">
              <option value="" ${!_lbHorizon ? "selected" : ""}>全部 4 目标</option>
              <option value="T+1_open" ${_lbHorizon === "T+1_open" ? "selected" : ""}>T+1 开盘价</option>
              <option value="T+1_close" ${_lbHorizon === "T+1_close" ? "selected" : ""}>T+1 收盘价</option>
              <option value="T+2_close" ${_lbHorizon === "T+2_close" ? "selected" : ""}>T+2 收盘价</option>
              <option value="T+3_close" ${_lbHorizon === "T+3_close" ? "selected" : ""}>T+3 收盘价</option>
            </select>
          </label>
          <label>时间窗口
            <select id="qrWindowSel" onchange="quantResearch.setLeaderboardFilter('window_days', this.value)">
              <option value="" ${!_lbWindowDays ? "selected" : ""}>全部历史</option>
              <option value="5" ${_lbWindowDays === "5" ? "selected" : ""}>近 5 个交易日</option>
              <option value="10" ${_lbWindowDays === "10" ? "selected" : ""}>近 10 个交易日</option>
              <option value="20" ${_lbWindowDays === "20" ? "selected" : ""}>近 20 个交易日</option>
              <option value="30" ${_lbWindowDays === "30" ? "selected" : ""}>近 30 个交易日</option>
              <option value="60" ${_lbWindowDays === "60" ? "selected" : ""}>近 60 个交易日</option>
            </select>
          </label>
          <button type="button" class="btn btn-sm" onclick="quantResearch.reloadForward()">↻ 刷新前向成绩</button>
        </div>

        <div class="muted" style="font-size:12px;margin-bottom:8px">
          <b>同窗覆盖明细（分子分母严格同窗口）</b>：应生成事件 <b>${count(cov.expected_events)}</b> · 成功冻结 <b>${count(cov.frozen_events)}</b>（实际覆盖 ${cov.actual_forecast_coverage_pct != null ? decimal(cov.actual_forecast_coverage_pct, 1) + "%" : "—"}）·
          已到期可核验 <b>${count(cov.matured_verifiable)}</b> · 成功核验 <b>${count(cov.verified_success)}</b> · 停牌/除权/暂缺 ${count(cov.suspended_count)}/${count(cov.corporate_action_count)}/${count(cov.missing_data_retry_count)} · 排除原因：${exclTxt}
        </div>
        ${(dep.warnings || []).length ? `<p style="font-size:12px;color:#b45309">环境自检提示：${dep.warnings.join("；")}</p>` : ""}

        ${liveRows.length
          ? _mkTbl(["周期 / 模型 / 特征", "预测覆盖率", "配对交易日 / 核验数", "MAE / RMSE", "较基准 Skill (95% CI)", "≤0.01/0.03/0.05/0.10元 & 相对误差", "80%/90% 区间覆盖与均宽", "IS80", "生命周期状态"], liveRows)
          : `<div style="padding:12px;border:1px dashed #cbd5e1;border-radius:8px;background:#fafcff;font-size:12.5px;color:#475569">当前筛选队列（<b>${_lbCohort}</b>）尚无已冻结正式前向日线预测记录。2027 真实交易日开启后，后台调度器会在 15:05～次日09:25 冻结窗口内自动冻结并到期核验（迟到、未确认收盘及补算已自动排除）。</div>`
        }

        <div style="margin-top:10px;padding:9px 11px;border-radius:8px;background:#eff6ff;border:1px solid #bfdbfe;font-size:12px;color:#1e3a8a;line-height:1.6">
          <b>大白话解读（请务必记住）</b>：<br>
          1. <b>预测精度改善 ≠ 交易收益改善</b>：即便某模型比“沿用收盘价”误差略小，扣掉佣金、印花税、滑点和 T+1 限制后，也未必能转化为正收益。<br>
          2. <b>统计显著 ≠ 经济意义显著</b>：大样本下很微小的误差改进（例如几厘钱）可能统计显著，但实盘交易中完全覆盖不了交易摩擦成本。<br>
          3. <b>本地运行不消耗 AI Token</b>：这 4 个日线模型与 3 个分钟模型均在本地离线运算，日常无需手动训练或导入；任何排行榜结果都<b>绝不会</b>自动修改正式策略或放宽持仓硬止损。
        </div>
      `;
    } catch (e) {
      box.innerHTML = `<p class="muted">加载 A. 2027 真实前向成绩失败：${e.message}</p>`;
    }
  }

  async function loadV1104Extended() {
    const box = byId("v1104ResearchCard");
    const minBox = byId("quantMinuteProgressBox");
    if (!box) return;
    try {
      const [sumRes, mpRes] = await Promise.all([
        fetch("/api/quant-research/v1104-summary").then((r) => (r.ok ? r.json() : null)),
        fetch("/api/quant-research/minute-protocol").then((r) => (r.ok ? r.json() : null)),
      ]);
      if (minBox && mpRes) {
        minBox.innerHTML = `
          <div style="padding:9px 11px;border-radius:8px;background:#f8fafc;border:1px solid #e2e8f0;font-size:12px;line-height:1.6">
            <b>分钟级个人打法 8 项预注册检验协议（${mpRes.protocol_version || ""}）</b><br>
            当前状态：<b>${mpRes.readiness_label || "--"}</b>（已归档完整分钟交易日 <b>${count(mpRes.observed_archive?.distinct_complete_trading_days)}</b> 天 · 完整股票日 <b>${count(mpRes.observed_archive?.complete_stock_days)}</b> 个）。${mpRes.note || ""}
          </div>
        `;
      }
      if (!sumRes || (!sumRes.v11041 && !sumRes.v1104)) {
        box.innerHTML = "<p class='muted'>尚未生成 251/471 股历史无泄漏扩展复核报告。</p>";
        return;
      }
      const d41 = sumRes.v11041;
      const d4 = sumRes.v1104;
      const pm = (d41 || d4).panel_meta || {};
      const histRows = (sumRes.history_comparison || []).map((h) => [
        h.version, h.label, count(h.symbols), count(h.rows), h.test_window, h.leak_free ? "是（Purge+Embargo）" : "历史旧口径（已归档）",
      ]);

      const calRows = d41 ? ["T+1_open", "T+1_close", "T+2_close", "T+3_close"].map((h) => {
        const c = d41.models_and_calibration?.calibration_comparison_2026?.[h] || {};
        const g = c.global_split_conformal || {};
        const v = c.vol_normalized_conformal || {};
        const r = c.rolling_conformal_causal || {};
        return [
          h,
          `${percent(g.cov80)} / ${decimal(g.is80, 4)}`,
          `${percent(v.cov80)} / ${decimal(v.is80, 4)}`,
          `${percent(r.cov80)} / ${decimal(r.is80, 4)}`,
          `${decimal(v.width80_pct, 2)}%`,
        ];
      }) : [];

      const ms = d41?.executable_v1_study?.matched_same_day_significance;
      const execRows = (d41?.executable_v1_study?.exit_rules_by_sizing?.["100_shares"] || d4?.v1_5d_low_ablation_and_rebound?.executable_exit_rules_2026 || []).map((x) => [
        x.rule, count(x.filled_trades ?? x.trades), `${decimal(x.mean_net_pct, 2)}%`, percent(x.win_rate),
        decimal(x.payoff_ratio, 2), `${decimal(x.p10_net_pct, 2)}% ~ ${decimal(x.p90_net_pct, 2)}%`,
        x.same_bar_unknown != null ? `${count(x.same_bar_unknown)} / 锁仓${count(x.limit_down_carry_events)}` : "—",
      ]);

      // §9 Honest statistical interpretation of negative significant diff and finite permutation p-value!
      let msBanner = "";
      if (ms) {
        const diffVal = Number(ms.paired_day_diff);
        const ciLo = Number(ms.paired_day_diff_95ci?.[0]);
        const ciHi = Number(ms.paired_day_diff_95ci?.[1]);
        let honestVerdict = ms.conclusion || "";
        if (Number.isFinite(ciHi) && ciHi < 0) {
          honestVerdict = "统计显著低于同日全市场对照（95% 置信区间整体位于 0 以下，属于显著负向差异，而非仅“未达显著优势”）";
        } else if (Number.isFinite(ciLo) && ciLo > 0) {
          honestVerdict = "统计显著高于同日全市场对照（仍须结合费后净收益与实盘滑点验证）";
        }
        msBanner = `<p style="font-size:12px;padding:7px 10px;border-radius:7px;background:#fef2f2;border:1px solid #fecaca;color:#7f1d1d">
          <b>同日配对显著性检验（T+1开盘买、100股精确费用，历史存档原数）</b>：五日低点组合日均保本触及率 <b>${percent(ms.v1_day_mean_rate)}</b> vs 同日全市场 <b>${percent(ms.all_market_day_mean_rate)}</b>，
          配对差值 <b>${_fmtSignedPts(diffVal)}</b>（95% CI [${_fmtSignedPts(ciLo)}, ${_fmtSignedPts(ciHi)}]，${_fmtPermP(Number(ms.two_sided_perm_p_value))}）— <b>${honestVerdict}</b>。
        </p>`;
      }

      box.innerHTML = `
        <div class="card" style="margin-bottom:10px">
          <h3 class="card-title" style="margin-bottom:4px">251 / 471 股历史无泄漏扩展复核存档（${count(pm.panel_symbols)} 只主板股 · ${count(pm.panel_rows ?? pm.panel_rows_with_features)} 条日线）</h3>
          <p class="muted" style="font-size:12px;margin-bottom:8px">严格 Purge+Embargo 隔离、上证交易日历对齐、原始未复权口径隔离；2026 为历史复核，完整保留原存档报告，未篡改旧成绩。</p>
          <h4 style="margin:8px 0 6px;font-size:13px">1. 历史研究版本演进对照（59 / 251 / 471 股）</h4>
          ${_mkTbl(["版本", "口径说明", "股票数", "样本行", "评估窗口", "无泄漏隔离"], histRows)}
          ${calRows.length ? `<h4 style="margin:12px 0 6px;font-size:13px">2. 80% 预测区间校准对照（2026 历史复核 · 覆盖率 / Interval Score）</h4>${_mkTbl(["周期", "全局分裂共形 (覆盖/IS)", "波动率标准化共形 (覆盖/IS)", "因果滚动共形 (覆盖/IS)", "标准化80%均宽"], calRows)}` : ""}
          <h4 style="margin:12px 0 6px;font-size:13px">3. 五日低点组合可执行退出规则（T+1开盘买、T+2~T+4合法卖、100股精确费用与跌停延续）</h4>
          ${msBanner}
          ${_mkTbl(["退出规则", "成交笔数", "费后均值", "胜率", "盈亏比", "P10 ~ P90", "同日未知/跌停顺延"], execRows)}
        </div>
      `;
    } catch (e) {
      box.innerHTML = `<p class="muted">加载历史扩展复核报告失败：${e.message}</p>`;
    }
  }

  // ==================== v1.10.4.7 A2. 简明预测成绩表（Part II §10） ====================
  const _accFilter = {
    model_type: "daily",
    cohort: "review_2026",
    horizon: "T+1_close",
    price_tier: "focus_5_45",
    market_state: "all",
    ab_type: "all",
    window_days: "0",
  };
  let _abSizing = "200_shares";
  let _study47Cache = null;

  function _esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
  }
  function _fmtN(v, d = 2, suffix = "") {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "--";
    return Number(v).toFixed(d) + suffix;
  }

  async function loadAccuracyTable() {
    const box = document.getElementById("v11047AccuracyTableCard");
    if (!box) return;
    try {
      const p = new URLSearchParams(_accFilter);
      const res = await fetch("/api/research/accuracy-summary?" + p.toString()).then((r) => r.json());
      const rows = res.rows || [];
      const isMin = _accFilter.model_type === "minute";
      const is27 = _accFilter.cohort === "forward_2027";
      const horizonOpts = isMin
        ? [["1", "未来1分钟"], ["3", "未来3分钟"], ["5", "未来5分钟"], ["15", "未来15分钟"], ["30", "未来30分钟"], ["60", "未来60分钟"]]
        : [["T+1_open", "T+1 开盘价"], ["T+1_close", "T+1 收盘价"], ["T+2_close", "T+2 收盘价"], ["T+3_close", "T+3 收盘价"]];
      const optHtml = (list, cur) => list.map(([v, lbl]) => `<option value="${_esc(v)}" ${String(cur) === String(v) ? "selected" : ""}>${_esc(lbl)}</option>`).join("");

      const fs = res.filter_support || {};
      const intervalColHead = isMin ? "未校准参考带" : "80%/90%区间";

      const tblBody = rows.length
        ? rows.map((r) => {
            const beatsBadge = r.beats_baseline === true
              ? `<span class="badge badge-green">优于基准</span>`
              : r.beats_baseline === false
                ? `<span class="badge ${r.evidence_status === "statistically_worse_than_baseline" ? "badge-red" : "badge-gray"}">${_esc(r.evidence_label || "未显著优于基准")}</span>`
                : `<span class="badge badge-blue">永久基准</span>`;
            const hitTxt = (r.hit_001 != null)
              ? `${_fmtN(r.hit_001, 1)}% / ${_fmtN(r.hit_003, 1)}% / ${_fmtN(r.hit_005, 1)}% / ${_fmtN(r.hit_010, 1)}%`
              : "--";
            const skTxt = r.skill_pct != null ? `${r.skill_pct >= 0 ? "+" : ""}${Number(r.skill_pct).toFixed(2)}%` : "--";
            const ciTxt = Array.isArray(r.skill_ci95_pct) ? ` [${Number(r.skill_ci95_pct[0]).toFixed(2)}, ${Number(r.skill_ci95_pct[1]).toFixed(2)}]` : "";
            const intervalCell = r.is_uncalibrated_ref_band
              ? `命中 ${_fmtN(r.ref_band_hit_pct, 1, "%")}<div class="muted" style="font-size:10.5px">均宽 ${_fmtN(r.ref_band_width_pct, 2, "%")} · IS ${_fmtN(r.interval_score_80, 3)}（未校准）</div>`
              : `${_fmtN(r.cov80_pct, 1, "%")} / ${_fmtN(r.cov90_pct, 1, "%")}<div class="muted" style="font-size:10.5px">宽 ${_fmtN(r.width80_yuan, 3, "元")} · IS ${_fmtN(r.interval_score_80, 3)}</div>`;
            const dirMain = r.three_class_overall_acc_pct != null ? r.three_class_overall_acc_pct : r.direction_acc_pct;
            const dirSubParts = [];
            if (r.balanced_acc_pct != null) dirSubParts.push(`均衡 ${_fmtN(r.balanced_acc_pct, 1, "%")}`);
            if (r.sign_direction_acc_pct != null) dirSubParts.push(`非平盘 ${_fmtN(r.sign_direction_acc_pct, 1, "%")}`);
            const dirSub = dirSubParts.length ? `<div class="muted" style="font-size:10.5px">${dirSubParts.join(" · ")}</div>` : "";
            return `<tr>
              <td><b>${_esc(r.display_name || r.model_name)}</b></td>
              <td class="num"><b>${_fmtN(r.mae_yuan, 4, "元")}</b><div class="muted" style="font-size:10.5px">中位 ${_fmtN(r.medae_yuan, 3, "元")} · P90 ${_fmtN(r.p90_err_yuan, 3, "元")}</div></td>
              <td class="num"><b>${_fmtN(r.mean_rel_err_pct, 2, "%")}</b></td>
              <td class="num" style="font-size:11.5px">${hitTxt}</td>
              <td class="num">${_fmtN(dirMain, 1, "%")}${dirSub}</td>
              <td class="num">${intervalCell}</td>
              <td class="num">${beatsBadge}<div class="muted" style="font-size:10.5px">Skill ${skTxt}${ciTxt}</div></td>
              <td class="num">${count(r.distinct_days)} 日<div class="muted" style="font-size:10.5px">${count(r.n)} 样本 · ${_esc(r.evidence_label || "")}</div></td>
            </tr>`;
          }).join("")
        : `<tr><td colspan="8" class="muted" style="text-align:center">当前筛选条件下暂无已核验样本（2027 正式前向与分钟样本需随真实交易日持续积累，绝不虚构成绩）。</td></tr>`;

      // Collapsible 3-class direction breakdown & confusion matrix (Part II §4)
      const tcRows = rows.filter((r) => r.three_class && r.three_class.per_class).map((r) => {
        const pc = r.three_class.per_class;
        const fmtC = (k) => pc[k] ? `P ${_fmtN(pc[k].precision_pct, 1)}% / R ${_fmtN(pc[k].recall_pct, 1)}% / F1 ${_fmtN(pc[k].f1_pct, 1)}%` : "--";
        return `<tr>
          <td><b>${_esc(r.display_name)}</b></td>
          <td class="num">${_fmtN(r.three_class.overall_accuracy_pct, 2, "%")}</td>
          <td class="num">${_fmtN(r.three_class.balanced_accuracy_pct, 2, "%")}</td>
          <td class="num" style="font-size:11px">${fmtC("up")}</td>
          <td class="num" style="font-size:11px">${fmtC("flat")}</td>
          <td class="num" style="font-size:11px">${fmtC("down")}</td>
        </tr>`;
      }).join("");
      const cb = res.causal_direction_baselines || {};
      const majSrc = cb.historical_majority_class?.trained_on ? `(${cb.historical_majority_class.trained_on})` : "";
      const cbTxt = Object.keys(cb).length
        ? `因果方向基准对照：全平基准总准 ${_fmtN(cb.naive_persistence_all_flat?.overall_accuracy_pct, 1, "%")} / 均衡 ${_fmtN(cb.naive_persistence_all_flat?.balanced_accuracy_pct, 1, "%")} · 事前多数类${majSrc} 总准 ${_fmtN(cb.historical_majority_class?.overall_accuracy_pct, 1, "%")} / 均衡 ${_fmtN(cb.historical_majority_class?.balanced_accuracy_pct, 1, "%")} · 5日趋势延续 总准 ${_fmtN(cb.simple_trend_continuation_ret5d?.overall_accuracy_pct, 1, "%")} / 均衡 ${_fmtN(cb.simple_trend_continuation_ret5d?.balanced_accuracy_pct, 1, "%")}`
        : "";

      const disabledReasons = Object.entries(fs)
        .filter(([, v]) => v && v.supported === false && v.reason)
        .map(([, v]) => v.reason);

      box.innerHTML = `
        <div class="card-head" style="flex-wrap:wrap;margin-bottom:8px">
          <div>
            <h2 class="card-title">A2. 模型预测精度简明成绩表 <span class="badge badge-blue">${_esc(res.cohort_label || "")}</span></h2>
            <div class="muted" style="font-size:12px">当前切片：<b>${_esc(res.slice_label || "--")}</b>（一屏看懂每个模型平均偏多少元/百分比、1/3/5/10分命中率、统一口径三分类总准/均衡准度、区间与是否经95%CI显著优于基准）</div>
          </div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:8px;font-size:12px">
          <label>模型类型 <select onchange="quantResearch.setAccFilter('model_type', this.value)">${optHtml([["daily", "日线四模型"], ["minute", "分钟三模型"]], _accFilter.model_type)}</select></label>
          <label>数据口径 <select onchange="quantResearch.setAccFilter('cohort', this.value)">${optHtml(
            isMin ? [["forward_2027", "2027 正式前向"], ["all", "全部历史分钟"]] : [["review_2026", "2026 严格日历复核"], ["forward_2027", "2027 正式前向"]],
            _accFilter.cohort
          )}</select></label>
          <label>预测周期 <select onchange="quantResearch.setAccFilter('horizon', this.value)">${optHtml(horizonOpts, _accFilter.horizon)}</select></label>
          ${!isMin && !is27 ? `
            <label>股价范围 <select onchange="quantResearch.setAccFilter('price_tier', this.value)">${optHtml([
              ["focus_5_45", "重点 5~45元"], ["all", "全部价位"], ["<5元", "5元以下"], ["5~10元", "5~10元"], ["10~15元", "10~15元"], ["15~20元", "15~20元"], ["20~30元", "20~30元"], ["30~45元", "30~45元"], [">=45元", "45元以上"],
            ], _accFilter.price_tier)}</select></label>
            <label>市场环境 <select onchange="quantResearch.setAccFilter('market_state', this.value)">${optHtml([
              ["all", "全部环境"], ["green", "大盘绿灯"], ["yellow", "大盘黄灯"], ["red", "大盘红灯"],
              ["uptrend", "上涨市场"], ["sideways", "震荡市场"], ["downtrend", "下跌市场"],
              ["low_vol", "低波动"], ["mid_vol", "中波动"], ["high_vol", "高波动"],
              ["strong_rs", "相对强"], ["neutral_rs", "相对中性"], ["weak_rs", "相对弱"],
              ["high_open", "高开(事后归因)"], ["flat_open", "平开(事后归因)"], ["low_open", "低开(事后归因)"],
            ], _accFilter.market_state)}</select></label>
            <label>A/B研究类型 <select onchange="quantResearch.setAccFilter('ab_type', this.value)">${optHtml([
              ["all", "全部股票"], ["official_v1_candidate", "官方V1候选"], ["type_a_uptrend_pullback", "A型·上涨趋势回踩"],
              ["type_b_post_correction_repair", "B型·调整后企稳修复"], ["type_a_plus_daily_proxy", "A型+日线企稳代理"],
              ["type_b_plus_daily_proxy", "B型+日线企稳代理"], ["near_l5_no_stabilize", "近L5未企稳"], ["same_day_control_stocks", "同日普通对照股"],
            ], _accFilter.ab_type)}</select></label>
          ` : isMin ? `
            <label>统计窗口 <select onchange="quantResearch.setAccFilter('window_days', this.value)">${optHtml([
              ["0", "全部交易日"], ["5", "近5日"], ["10", "近10日"], ["20", "近20日"], ["30", "近30日"], ["60", "近60日"],
            ], _accFilter.window_days)}</select></label>
            <label>时段/波动 <select onchange="quantResearch.setAccFilter('market_state', this.value)">${optHtml([
              ["all", "全部时段/波动"], ["opening", "开盘时段"], ["morning", "上午时段"], ["afternoon", "午后时段"], ["tail", "尾盘时段"], ["low_vol", "低波动"], ["high_vol", "高波动"],
            ], _accFilter.market_state)}</select></label>
            <label>事前A/B类型 <select onchange="quantResearch.setAccFilter('ab_type', this.value)">${optHtml([
              ["all", "全部"], ["type_a_uptrend_pullback", "A型·上涨回踩"], ["type_b_post_correction_repair", "B型·调整修复"], ["mixed_pattern", "混合形态"], ["pending_audit_unproved_cutoff_ab", "待审计(缺秒级证明)"], ["unclassified_or_legacy_no_cutoff_ab", "未分类/无事前快照"],
            ], _accFilter.ab_type)}</select></label>
            <label title="${_esc(fs.price_tier?.reason || '')}">股价范围 <select disabled><option>暂不支持（已禁用）</option></select></label>
          ` : `
            <label>统计窗口 <select onchange="quantResearch.setAccFilter('window_days', this.value)">${optHtml([
              ["0", "全部交易日"], ["5", "近5日"], ["10", "近10日"], ["20", "近20日"], ["30", "近30日"], ["60", "近60日"],
            ], _accFilter.window_days)}</select></label>
            <label title="${_esc(fs.price_tier?.reason || '')}">股价/环境/A-B <select disabled><option>2027前向积累后启用</option></select></label>
          `}
        </div>
        ${disabledReasons.length ? `<div class="muted" style="font-size:11px;margin-bottom:6px">ℹ️ 筛选说明：${_esc(disabledReasons.join("；"))}</div>` : ""}
        <div class="table-wrap">
          <table style="font-size:12px">
            <thead>
              <tr>
                <th style="padding:6px 6px">模型</th>
                <th style="padding:6px 6px">均偏(元)</th>
                <th style="padding:6px 6px">均偏(%)</th>
                <th style="padding:6px 6px">1/3/5/10分命中</th>
                <th style="padding:6px 6px">三分类总准 / 均衡</th>
                <th style="padding:6px 6px">${intervalColHead}</th>
                <th style="padding:6px 6px">对比基准</th>
                <th style="padding:6px 6px">独立交易日</th>
              </tr>
            </thead>
            <tbody>${tblBody}</tbody>
          </table>
        </div>
        ${tcRows ? `
          <details style="margin-top:8px;font-size:12px">
            <summary style="cursor:pointer;font-weight:600">展开查看三分类（真实与预测统一±0.3%平盘阈值）总准 / 均衡准 / 各类别 Precision·Recall·F1</summary>
            <div class="table-wrap" style="margin-top:6px">
              <table>
                <thead><tr><th>模型</th><th>综合准确率</th><th>均衡准确率</th><th>上涨 (P / R / F1)</th><th>横盘 (P / R / F1)</th><th>下跌 (P / R / F1)</th></tr></thead>
                <tbody>${tcRows}</tbody>
              </table>
            </div>
            ${cbTxt ? `<div class="muted" style="font-size:11px;margin-top:4px">${_esc(cbTxt)} · 三分类随机基准并非50%，且方向命中率不等同于扣费交易胜率。</div>` : ""}
          </details>
        ` : ""}
        <p class="muted" style="font-size:11.5px;margin:8px 0 0">${_esc(res.note || "")}</p>
      `;
    } catch (e) {
      box.innerHTML = `<p class="muted">加载模型预测成绩表失败：${_esc(e.message)}</p>`;
    }
  }

  // ==================== v1.10.4.8 A3. 五日低点 A/B 严格日历实证 & 三分钟模型竞争 ====================
  async function loadAbAndMinuteSection() {
    const box = document.getElementById("v11047AbAndMinuteCard");
    if (!box) return;
    try {
      const [sDoc, minLb] = await Promise.all([
        _study47Cache
          ? Promise.resolve(_study47Cache)
          : fetch("/api/research/v11048-study")
              .then((r) => (r.ok ? r.json() : fetch("/api/research/v11047-study").then((r2) => (r2.ok ? r2.json() : null))))
              .catch(() => null),
        fetch("/api/v19/leaderboard?window_days=0&cohort=forward_2027").then((r) => (r.ok ? r.json() : null)).catch(() => null),
      ]);
      _study47Cache = sDoc;
      const groups = sDoc?.ab_dual_type_study?.groups || {};
      const pairedTests = sDoc?.ab_dual_type_study?.paired_group_tests || {};
      const dm = sDoc?.dataset_meta || {};
      const stkCnt = dm.stock_count || 473;
      const studyVer = sDoc?.version || "v1.10.4.8";
      const abLabels = {
        raw_v1_5d_low: "原始宽松五日低点 (ma_up=any)",
        type_a_uptrend_pullback: "A型 · 上涨趋势完整五日低点回踩",
        type_b_post_correction_repair: "B型 · 调整后五日低点企稳修复",
        type_a_plus_daily_proxy: "A型 + 日线企稳代理（待分钟验证）",
        type_b_plus_daily_proxy: "B型 + 日线企稳代理（待分钟验证）",
        near_l5_no_stabilize: "近五日低点但无企稳确认",
        market_control_same_day: "同日可交易普通股票对照组",
      };
      const sizingBtns = [["100_shares", "100股"], ["200_shares", "200股"], ["300_shares", "300股"], ["equal_capital_10k", "等资金1万"], ["equal_risk_150", "研究口径150元(非封顶)"]]
        .map(([k, lbl]) => `<button type="button" class="btn btn-sm ${_abSizing === k ? "btn-primary" : ""}" onclick="quantResearch.setAbSizing('${k}')">${lbl}</button>`)
        .join(" ");

      const abRows = Object.entries(abLabels).map(([gk, lbl]) => {
        const g = groups[gk]?.[_abSizing];
        if (!g) return "";
        const ci = Array.isArray(g.t3_net_ci95_pct) ? `[${Number(g.t3_net_ci95_pct[0]).toFixed(2)}%, ${Number(g.t3_net_ci95_pct[1]).toFixed(2)}%]` : "--";
        const untrad = g.untradable_budget_n ? ` · 预算拒${count(g.untradable_budget_n)}` : "";
        const unset = g.unsettled_exit_count ? ` · 未结${count(g.unsettled_exit_count)}` : "";
        return `<tr>
          <td><b>${_esc(lbl)}</b></td>
          <td class="num">${count(g.filled_trades)}（${count(g.distinct_days)}日）<div class="muted" style="font-size:10px">单笔统计${untrad}</div></td>
          <td class="num ${_fmtSignedCls(g.t3_mean_net_pct)}"><b>${_fmtN(g.t3_mean_net_pct, 3, "%")}</b><div class="muted" style="font-size:10.5px">95%CI ${ci}</div></td>
          <td class="num">${_fmtN(g.breakeven_touch_rate_pct, 2, "%")}</td>
          <td class="num">${_fmtN(g.mfe_mean_pct, 2, "%")} / ${_fmtN(g.mae_mean_pct, 2, "%")}</td>
          <td class="num">${_fmtN(g.fee_drag_pct, 2, "%")}</td>
          <td class="num">${count(g.same_bar_unknown)} / 顺延${count(g.limit_down_carry_events)}${unset}</td>
        </tr>`;
      }).filter(Boolean).join("");

      const abPairCur = pairedTests?.[_abSizing]?.type_a_vs_type_b;
      const abPairHtml = abPairCur
        ? `<div class="muted" style="font-size:11.5px;margin-bottom:8px"><b>A型 vs B型同日配对差异检验（${_esc(_abSizing)}）</b>：匹配交易日 ${count(abPairCur.matched_days)} 天 · T+3 净收益差(A−B) <b>${_fmtN(abPairCur.mean_diff_pct, 3, "%")}</b> · 按日分块95%CI [${_fmtN(abPairCur.ci95_pct?.[0], 3, "%")}, ${_fmtN(abPairCur.ci95_pct?.[1], 3, "%")}] · 置换检验 p=${_fmtN(abPairCur.perm_p_value, 4)}（${abPairCur.significant_95ci ? "95%CI显著" : "95%CI跨零，未达统计显著"}）</div>`
        : "";

      const mEntries = minLb?.horizons || [];
      const minRows = mEntries.map((e) => {
        const cov = e.coverage || {};
        const d3 = e.three_class || {};
        const ciM = Array.isArray(e.skill_ci95_pct) ? ` [${Number(e.skill_ci95_pct[0]).toFixed(1)}, ${Number(e.skill_ci95_pct[1]).toFixed(1)}]` : "";
        return `<tr>
          <td><b>${_esc(e.label)}</b></td>
          <td><span class="badge ${e.status === "candidate" ? "badge-green" : "badge-gray"}">${_esc(e.status_label || e.status)}</span></td>
          <td class="num">${count(e.verified_samples)}（${count(e.distinct_days)}日）</td>
          <td class="num">${_fmtN(e.mae, 4)} / ${_fmtN(e.baseline_mae, 4)}</td>
          <td class="num">${e.skill != null ? (Number(e.skill) * 100).toFixed(2) + "%" : "--"}${ciM}</td>
          <td class="num">${_fmtN(e.direction_hit_rate_pct, 1, "%")} / 均衡 ${_fmtN(d3.balanced_accuracy_pct, 1, "%")}</td>
          <td class="num">${_fmtN(e.band_hit_rate_pct, 1, "%")}（宽 ${_fmtN(e.avg_band_width_pct, 2, "%")}，未校准）</td>
          <td class="num" style="font-size:11px">总${count(cov.generated_total)} · 核${count(cov.verified_n)} · 排${count(cov.excluded_total)}</td>
        </tr>`;
      }).join("");

      const gA = groups.type_a_uptrend_pullback?.[_abSizing];
      const gB = groups.type_b_post_correction_repair?.[_abSizing];
      const honestSummary = sDoc?.honest_conclusion || (
        gA && gB
          ? `在 ${studyVer} 严格交易日历映射复核（${stkCnt} 股，真实跌停顺延+预算不足100股拒单，单笔交易统计而非组合资金曲线）中，当前仓位口径下 A型 T+3 净收益 ${_fmtN(gA.t3_mean_net_pct, 3, "%")}（3日保本触及率 ${_fmtN(gA.breakeven_touch_rate_pct, 2, "%")}），B型 T+3 净收益 ${_fmtN(gB.t3_mean_net_pct, 3, "%")}（保本触及率 ${_fmtN(gB.breakeven_touch_rate_pct, 2, "%")}）；严禁将单笔统计曲线冒充组合最大回撤，亦不得放宽正式策略或硬止损。`
          : "所有未调优日线研究组仅供参考，盘中真实1分钟企稳须待分钟库满30/50个协议有效交易日后独立检验。"
      );

      box.innerHTML = `
        <div class="card-head" style="flex-wrap:wrap;margin-bottom:8px">
          <div>
            <h2 class="card-title">A3. 五日低点 A/B 严格交易日历实证对照（${_esc(studyVer)} · 2026 历史复核 · ${count(stkCnt)}股）</h2>
            <div class="muted" style="font-size:12px">严格交易所日历映射（缺日不跨日）· T+1 开盘买入 → T+3 到期跌停顺延（不可观察标未结算）· 预算不足100股拒单 · 研究口径150元不改变用户正式100元单笔风险预算，且隔夜跳空/跌停可致实际亏损超150元 · 单笔交易统计（非组合资金曲线）</div>
          </div>
          <div style="display:flex;gap:5px;flex-wrap:wrap">${sizingBtns}</div>
        </div>
        <div class="table-wrap" style="margin-bottom:8px">
          <table>
            <thead><tr><th>研究分组（严格隔离官方V1）</th><th>成交笔数(交易日)</th><th>T+3费后净收益 & 95%CI</th><th>3日内触及保本率</th><th>均值 MFE / MAE</th><th>费用磨损</th><th>同K未知 / 跌停顺延</th></tr></thead>
            <tbody>${abRows || '<tr><td colspan="7" class="muted">暂无实证数据</td></tr>'}</tbody>
          </table>
        </div>
        ${abPairHtml}
        <div style="padding:7px 10px;border-radius:7px;background:#fef3c7;border:1px solid #f59e0b;color:#92400e;font-size:11.5px;margin-bottom:14px">
          <b>如实科学结论（绝不美化）</b>：${_esc(honestSummary)}
        </div>

        <h3 class="card-title" style="margin:6px 0">三分钟模型六周期（1/3/5/15/30/60 分钟）2027 长期竞争排行榜</h3>
        <div class="muted" style="font-size:11.5px;margin-bottom:6px">严格隔离 2027 前向队列（绝不混入2026）与(周期,模型族,版本,配置指纹)四元组分子分母；三模型横向对齐同一(股票,交易日,截止时刻,目标时刻)；区间为未校准研究带；须经按日分块95%CI显著检验方可宣称优于基准。</div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>周期 · 模型</th><th>状态</th><th>核验样本(日)</th><th>MAE / 基准</th><th>Skill & 95%CI</th><th>方向 / 均衡准度</th><th>未校准参考带(均宽%)</th><th>生成/核验/剔除</th></tr></thead>
            <tbody>${minRows || '<tr><td colspan="8" class="muted">暂无2027分钟滚动核验记录（等待真实交易日分钟数据积累）</td></tr>'}</tbody>
          </table>
        </div>
      `;
    } catch (e) {
      box.innerHTML = `<p class="muted">加载 A/B 实证与分钟榜失败：${_esc(e.message)}</p>`;
    }
  }

  function _fmtSignedCls(v) {
    if (v == null || Number.isNaN(Number(v))) return "";
    return Number(v) > 0 ? "up" : (Number(v) < 0 ? "down" : "");
  }

  // ==================== v1.10.4.7 A4. 模型长期成长档案（Part II §9） ====================
  async function loadGrowthArchivesSection() {
    const box = document.getElementById("v11047GrowthArchivesCard");
    if (!box) return;
    try {
      const arch = await fetch("/api/models/growth-archives").then((r) => r.json());
      const dRows = (arch.daily_models || []).map((m) => {
        const h1 = m.initial_historical_review_2026?.["T+1_close"] || {};
        const h3 = m.initial_historical_review_2026?.["T+3_close"] || {};
        const fwKeys = Object.keys(m.forward_2027_live || {});
        const fwSummary = fwKeys.length
          ? fwKeys.slice(0, 2).map((k) => {
              const f = m.forward_2027_live[k];
              return `${f.horizon}(${f.feature_mode}): ${f.paired_days}日 MAE ${_fmtN(f.mae, 3)}`;
            }).join("；")
          : "2027 前向待积累（0日）";
        return `<tr>
          <td><b>${_esc(m.display_name)}</b><div class="muted" style="font-size:10.5px">${_esc(m.model_version)} · ${m.active ? "已激活" : "未激活:" + _esc(m.inactive_reason)}</div></td>
          <td style="font-size:11px">${_esc(m.features_and_basis?.feature_version_full || "")}<div class="muted">${_esc(m.features_and_basis?.price_basis || "")}</div></td>
          <td class="num" style="font-size:10.5px">data:${_esc((m.artifact_hashes?.data_sha256 || "").slice(0, 10))}<br>json:${_esc((m.artifact_hashes?.json_sha256 || "").slice(0, 10))}<br>pkl:${_esc((m.artifact_hashes?.pkl_sha256 || "").slice(0, 10))}</td>
          <td class="num" style="font-size:11px">T+1收: ${_fmtN(h1.focus_5_45_mae, 4, "元")} (Skill ${_fmtN(h1.focus_5_45_skill_pct, 2, "%")})<br>T+3收: ${_fmtN(h3.focus_5_45_mae, 4, "元")} (Skill ${_fmtN(h3.focus_5_45_skill_pct, 2, "%")})</td>
          <td style="font-size:11px">${_esc(fwSummary)}</td>
        </tr>`;
      }).join("");

      const mRows = (arch.minute_models || []).map((m) => {
        const f5 = m.forward_by_horizon?.["5m"] || {};
        const f30 = m.forward_by_horizon?.["30m"] || {};
        return `<tr>
          <td><b>${_esc(m.display_name)}</b><div class="muted" style="font-size:10.5px">${_esc(m.model_version)}</div></td>
          <td style="font-size:11px">${_esc(m.training_window || "")}</td>
          <td class="num" style="font-size:11px">5m: ${count(f5.verified_samples)}样本(${count(f5.distinct_days)}日) · 30m: ${count(f30.verified_samples)}样本(${count(f30.distinct_days)}日)</td>
          <td style="font-size:11px">${_esc(m.governance?.candidate_promotion_rule || "")}</td>
        </tr>`;
      }).join("");

      box.innerHTML = `
        <div class="card-head" style="flex-wrap:wrap;margin-bottom:6px">
          <h2 class="card-title">A4. 模型长期成长档案（4 个日线模型 + 3 个分钟模型 · 冻结长期基线）</h2>
          <span class="badge badge-gray">${_esc(arch.protocol_version || "2027-forward-protocol-v1")}</span>
        </div>
        <p class="muted" style="font-size:11.5px;margin:0 0 8px">${_esc(arch.governance_note || "")}</p>
        <div class="table-wrap" style="margin-bottom:10px">
          <table>
            <thead><tr><th>日线模型 & 版本</th><th>特征与价格口径</th><th>包校验值 (SHA-256)</th><th>初始2026历史复核 (5~45元)</th><th>2027 真实前向成绩</th></tr></thead>
            <tbody>${dRows}</tbody>
          </table>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>分钟模型 & 版本</th><th>训练与数据口径</th><th>真实前向核验进度</th><th>治理与晋升规则</th></tr></thead>
            <tbody>${mRows}</tbody>
          </table>
        </div>
      `;
    } catch (e) {
      box.innerHTML = `<p class="muted">加载模型成长档案失败：${_esc(e.message)}</p>`;
    }
  }

  return {
    open: () => {
      loadForward2027Section();
      loadAccuracyTable();
      loadAbAndMinuteSection();
      loadGrowthArchivesSection();
      if (!result && !loading) loadBuiltIn();
      loadV1104Extended();
    },
    reloadForward: () => {
      loadForward2027Section();
      loadAccuracyTable();
      loadAbAndMinuteSection();
      loadGrowthArchivesSection();
    },
    setLeaderboardFilter: (field, val) => {
      if (field === "cohort") _lbCohort = val || "forward_2027";
      if (field === "feature_mode") _lbFeatureMode = val || "";
      if (field === "horizon") _lbHorizon = val || "";
      if (field === "window_days") _lbWindowDays = val || "";
      loadForward2027Section();
    },
    setAccFilter: (field, val) => {
      _accFilter[field] = val;
      if (field === "model_type") {
        _accFilter.horizon = val === "minute" ? "5" : "T+1_close";
        _accFilter.cohort = val === "minute" ? "forward_2027" : "review_2026";
        _accFilter.market_state = "all";
        _accFilter.ab_type = "all";
      }
      if (field === "market_state" && val !== "all") {
        _accFilter.ab_type = "all";
      }
      if (field === "ab_type" && val !== "all") {
        _accFilter.market_state = "all";
      }
      loadAccuracyTable();
    },
    setAbSizing: (sz) => {
      _abSizing = sz;
      loadAbAndMinuteSection();
    },
  };
})();
